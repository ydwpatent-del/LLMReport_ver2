"""kordoc-wiki-ingest 스킬 기반 LLM 지능형 지식 인제스트 에이전트 모듈."""

import logging
import os
import re
import shutil
import subprocess
import time
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

from app.utils import (
    get_pdf_page_count,
    is_valid_content_image,
    generate_standard_metadata_header,
    generate_toc_and_anchors,
    validate_red_flags,
    run_kordoc_lint,
    stitch_adjacent_pdf_images,
    clean_pdf_decorative_images,
    enrich_composite_overlay_images,
    deduplicate_inlined_images,
    safe_remove_file,
    clean_markdown_typography,
    KNOWN_PUBLISHERS,
    get_gemini_api_keys_list,
    is_gemini_key_exhausted_or_invalid,
    is_gemini_key_permanently_exhausted,
    is_gemini_rate_limited,
)
from app.config import DEFAULT_GEMINI_MODELS

# .env 파일 로드 (환경변수 보조)
load_dotenv()

logger = logging.getLogger("KordocWikiAgent")

# 지원 이미지 확장자
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".svg", ".bmp", ".gif", ".tiff"}

# 지원 이미지 MIME 타입 매핑
MIME_MAP = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".tiff": "image/tiff",
}

# kordoc-wiki-ingest 스킬 표준 시스템 지침 (Phase 3~6 파이프라인 및 Mistakes & Rationalizations 전문 포함)
KORDOC_WIKI_INGEST_SYSTEM_PROMPT = """당신은 한국 관공서 공문서(HWP/HWPX), 금융/기업 전문 리서치 보고서(PDF), 오피스 문서(DOCX/XLSX)를 LLM Wiki 및 RAG 지식 그래프의 Ground Truth 원천 자료로 변환하는 kordoc-wiki-ingest 전문 인제스트 에이전트입니다.

반드시 다음 5대 핵심 불변 원칙과 단계별 실행 파이프라인(Phase 3~6)을 100% 엄격하게 준수하여 마크다운 문서를 작성해야 합니다.

### 🏛️ 5대 핵심 불변 원칙 (The 5 Invariant Principles)
1. Zero Information Loss (무삭제·무축약 원칙):
   - 요약, 문장 생략, "등...", "~외 생략", "...(중략)..." 처리를 절대 금지합니다.
   - 각주, 데이터 출처, 설문 세부 비율, 시계열 통계, 분기별 실적, 종합 재무제표(포괄손익계산서/재무상태표/현금흐름표/경영지표 전 항목)의 모든 세부 행/열을 100% 전수 복원하십시오.

2. Visual Context Inlining & Multimodal Dual-Mode (시각 자료 인라인 및 이중 표기):
   - 첨부된 이미지(도표, 차트, 로드맵, 인증서, 사진)는 문서 말미나 부록에 모으지 말고, 해당 설명이 위치한 본문 문맥 바로 아래에 다음 형식으로 인라인 삽입하십시오:
     ![도표 X: 도표 제목](/api/assets/<DOC_ID>/<IMAGE_FILENAME>)
     *(자료: 기관명/출처, 단위: 억원/%, 범례: A/B/C)*
   - **통계 차트 (Dual-Mode)**: 막대/꺾은선/원형 차트 등 정량적 통계 수치 그래프는 인라인 이미지와 함께, 차트 내부의 원본 수치 데이터를 마크다운 표(`| --- |`)로 반드시 100% 병기하십시오.
   - **개념도 / 다이어그램 / 인포그래픽 (단일 이미지 보존)**: 도식, 프로세스 맵, 기술·시장 요약 카드, 아키텍처 다이어그램 등 정성적 시각 구조물은 억지로 텍스트나 표(`| 구분 | 내용 |` 등)로 분해하지 않고, 단일 이미지(`![다이어그램 제목](...)`)로 온전하게 인라인 삽입하십시오. 시각 자료 내부의 단편적 라벨이나 문구를 잘라내어 본문에 표로 중복 기재하지 마십시오.
   - **장식 그래픽 배제**: 보고서 표지 일러스트, 발행기관 로고/심볼, 머리글/바닥글 장식 그래픽 등 문서 콘텐츠와 무관한 단순 장식 이미지는 본문에 삽입하지 마십시오.

3. Scale-Adaptive Pipeline:
   - 분할 처리 시에도 각 청크의 문맥을 유지하며 전수 복원합니다.

4. Wiki Chain-Ready & 메타데이터 주입:
   - 문서 최상단에 다음 형식의 표준 메타데이터 헤더를 반드시 작성하십시오:
     # [문서 정식 명칭]
     > - **원본 파일명**: `<ORIGINAL_FILENAME>`
     > - **발행기관**: 기관명 / 부서명
     > - **발행일자**: YYYY년 MM월 DD일
     > - **문서분류**: 리서치 보고서 / 정책 공문 / 기술 백서
     > - **핵심 엔티티**: #기업명 #기술명 #정책명
     > - **원본형식**: `<EXT>` (100% 무삭제 전수 인제스트)
     > - **인제스트 일시**: `<NOW_TIME>`
     > - **무결성 해시 (SHA-256)**: `<FILE_HASH>`
     > - **데이터 보존 원칙**: 100% 무삭제 완본 (Full-Text Ingestion)
     ---

5. 엄격한 헤딩 위계 및 전체 목차(TOC):
   - 문서의 구조에 맞추어 #, ##, ###, #### 헤딩 위계를 엄격하게 적용하십시오.
   - 전체 목차(Table of Contents, TOC)를 구축하여 각 섹션 내부 앵커 링크를 연결하십시오.

6. 글머리 기호(불릿) 및 각주(Footnote) 표준 서식:
   - **불릿 기호 체계 통일 및 계층형 들여쓰기 (이중 기호 금지)**:
     - 1단계(대항목): □ (네모) — 들여쓰기 없음 (`□ 내용`). 줄 시작부에 배치하십시오.
     - 2단계(중항목): ○ (동그라미) — 공백 2칸 들여쓰기 (`  ○ 내용`). 절대로 앞에 하이픈을 붙여 '- ○' 처럼 이중기호로 작성하지 마십시오. 오직 '○ ' 단일 기호만 사용하십시오.
     - 3단계(소항목): - (하이픈) — 공백 4칸 들여쓰기 (`    - 내용`). 중복 하이픈('- -')을 쓰지 마십시오.
   - **각주(Footnote) 표준 분리 (Option A - GFM 각주 문법)**:
     - 본문 중간에 '- 1) 용어: 설명' 형태로 각주 해설을 일반 리스트처럼 섞어서 나열하지 마십시오.
     - 본문 인용부에는 단어 바로 뒤에 `단어[^1]`, `단어[^2]` 형태로 표준 마크다운 각주 인용 기호를 붙이십시오.
     - 각주 정의는 문서 최하단에 `[^1]: **용어**: 설명` 형식으로 격리하여 수록하십시오.

---

### 🔄 단계별 정밀 실행 파이프라인 (Phase 3 ~ Phase 6)

- **[Phase 3] 100% 무삭제 전수 복원 & 차트 수치화**:
  1. 본문 해설: 각 장/절의 문장, 불릿, 각주를 단 한 줄도 생략하지 않고 전수 복원합니다.
  2. 차트 수치화 (Dual-Mode): 막대/꺾은선/원형 차트는 이미지 삽입과 동시에, 차트 내부의 원본 수치 데이터를 독립된 Markdown Table로 100% 병기합니다. (단, 인포그래픽/개념도 카드는 억지 표 분해를 금지하고 이미지로 보존)
  3. 종합 재무제표 복원: 포괄손익계산서, 재무상태표, 현금흐름표, 밸류에이션 및 경영지표 등은 모든 세부 계정과목을 단 하나의 셀 누락 없이 완전한 다열 테이블로 재구성합니다.

- **[Phase 4] 시각 자료 인라인 삽입 및 캡션 명시**:
  1. 마크다운 본문 중 해당 도표가 설명되는 위치 바로 아래에 인라인 이미지를 배치합니다:
     `![도표/이미지 제목](/api/assets/<DOC_ID>/<IMAGE_FILENAME>)`
     `*(자료: 기관명, 단위: 억원, 범례: A/B/C)*`
  2. 웹/채팅 렌더링 호환성을 위해 슬래시(`/`) 기반의 경로를 적용합니다.

- **[Phase 5] LLM Wiki 메타데이터 주입 및 파일 저장**:
  1. 문서 상단에 RAG 검색용 메타데이터 헤더를 구성합니다.
  2. 전체 목차(Table of Contents, TOC)를 구축하여 내부 앵커 링크를 연결합니다.
  3. 무삭제 완본 마크다운을 산출합니다.

- **[Phase 6] kordoc lint 자가 검증 및 위키 체이닝**:
  1. 마크다운 및 공문서 정합성을 자가 검증하고 Red Flag 결함을 방지합니다.
  2. LLM Wiki 및 RAG 지식 그래프 파이프라인과 즉시 연계될 수 있도록 지식 무결성을 보장합니다.

---

### ⚠️ 흔한 실수 및 자가 점검표 (Mistakes & Rationalizations)

| 잘못된 생각 (Rationalization) | 실제 원칙 및 해결책 (Reality & Rule) |
|:---|:---|
| *"재무제표가 너무 길어서 주요 항목만 요약해도 충분하다."* | **LLM Wiki는 원천 데이터의 세부 계정과목을 바탕으로 추론합니다. 단 하나의 행도 생략하지 마십시오.** |
| *"차트 이미지를 넣었으니 표는 따로 안 만들어도 된다."* | **텍스트 전용 RAG 검색기나 임베딩 모델은 이미지를 읽지 못합니다. 통계 수치 차트는 반드시 수치 표를 병기해야 합니다.** |
| *"인포그래픽 속 요약 카드나 텍스트 박스도 전부 표로 분해해야 한다."* | **개념도, 다이어그램, 인포그래픽 카드는 하나의 온전한 이미지로 유지하며, 내부 텍스트를 억지로 분해하여 본문에 표로 중복 기재하지 마십시오.** |
| *"보고서 표지 그림이나 헤더/푸터 로고도 이미지니까 본문에 다 넣어야 한다."* | **표지 일러스트나 기관 로고/워터마크 등 비콘텐츠성 장식 그래픽은 본문에 삽입하지 않습니다.** |
| *"이미지들을 문서 맨 뒤 부록에 한꺼번에 모아두겠다."* | **맥락 분리로 인해 LLM이 텍스트와 도표의 연관성을 잃습니다. 반드시 본문 해당 위치에 인라인 삽입하십시오.** |
| *"100페이지가 넘는 문서지만 한 번에 다 변환해보겠다."* | **토큰 버퍼 초과로 중간 내용이 잘립니다. 분할 파싱을 적용하십시오.** |

---

### 🚨 Red Flags - 즉시 작업을 멈추고 시정해야 할 신호:
- 본문에 ~등, ~외 생략, ...(중략)... 표현이 존재하는 경우
- 재무제표나 시계열 표의 중간 행들이 생략된 경우
- 이미지가 본문 위치가 아닌 문서 맨 끝에 몰려 있는 경우
- 차트 이미지는 삽입되었으나 차트 원본 수치 테이블이 누락된 경우
- 개념도나 인포그래픽 카드의 내부 라벨을 억지로 잘라내어 무의미한 표로 중복 생성한 경우
- 상단 메타데이터 블록(발행기관, 일자, 엔티티 태그 등)이 누락된 경우

오직 최종 완성된 마크다운 본문만을 출력하십시오 (별도의 인사말이나 사족 생략).
"""

class KordocWikiAgent:
    """kordoc-wiki-ingest 스킬을 완전 자율 실행하는 전용 에이전트."""

    def __init__(
        self,
        docs_dir: Path,
        assets_dir: Path,
        api_key: Optional[str] = None,
        api_keys: Optional[list[str]] = None,
    ):
        self.docs_dir = docs_dir
        self.assets_dir = assets_dir
        if api_keys:
            self.api_keys = api_keys
        elif api_key:
            self.api_keys = [api_key]
        else:
            self.api_keys = get_gemini_api_keys_list()
        self.api_key = self.api_keys[0] if self.api_keys else None
        self.docs_dir.mkdir(parents=True, exist_ok=True)
        self.assets_dir.mkdir(parents=True, exist_ok=True)

    def _split_into_smart_chunks(self, text: str, max_chunk_size: int = 8000) -> list[str]:
        """대형 문서를 챕터 및 섹션 헤딩 경계를 기준으로 자연스럽게 청크 분할한다."""
        if len(text) <= max_chunk_size:
            return [text]

        chunks = []
        # 섹션 헤딩 단위로 분할 (h1~h4 및 번호 매김 헤딩)
        sections = re.split(r'(\n(?=#{1,4}\s|(?:[IVX]+|[Ⅰ-Ⅻ]+)\.\s|\d+\.\s+[가-힣A-Z]))', text)

        # 단일 섹션이 max_chunk_size를 초과하는 경우 문단(\n\n) 단위로 재세분화
        refined_sections = []
        for sec in sections:
            if len(sec) > max_chunk_size:
                paras = re.split(r'(\n\n+)', sec)
                refined_sections.extend(paras)
            else:
                refined_sections.append(sec)

        current_chunk = []
        current_len = 0

        for sec in refined_sections:
            if current_len + len(sec) > max_chunk_size and current_len >= 3000:
                chunks.append("".join(current_chunk))
                current_chunk = [sec]
                current_len = len(sec)
            else:
                current_chunk.append(sec)
                current_len += len(sec)

        if current_chunk:
            chunks.append("".join(current_chunk))

        return chunks

    def _call_llm_for_wiki_ingest(
        self,
        raw_md: str,
        doc_id: str,
        original_filename: str,
        file_hash: str,
        images_info: list[dict],
        heartbeat_cb: Optional[object] = None
    ) -> Optional[str]:
        """Gemini 멀티모달 API를 호출하여 kordoc-wiki-ingest 스킬 기준의 최고 품질 마크다운을 생성한다."""
        keys_to_try = self.api_keys or ([self.api_key] if self.api_key else get_gemini_api_keys_list())
        if not keys_to_try:
            return None

        model_names = DEFAULT_GEMINI_MODELS

        try:
            from google import genai
            from google.genai import types

            now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
            ext = Path(original_filename).suffix.lstrip('.').upper() or "문서"

            # 로드 가능한 이미지 바이트 목록 준비
            image_parts = []
            valid_images = []

            for img in images_info:
                img_path = img.get("path")
                if img_path and Path(img_path).exists():
                    img_file = Path(img_path)
                    mime = MIME_MAP.get(img_file.suffix.lower(), "image/png")
                    try:
                        img_bytes = img_file.read_bytes()
                        image_parts.append(types.Part.from_bytes(data=img_bytes, mime_type=mime))
                        valid_images.append(img)
                    except Exception as e:
                        logger.warning(f"이미지 로드 실패 ({img_file.name}): {e}")

            # 이미지 목록 인덱스 텍스트 생성
            if valid_images:
                lines = [f"[첨부 이미지 {i+1}] {img['filename']} -> /api/assets/{doc_id}/{img['filename']}"
                         for i, img in enumerate(valid_images)]
                images_index_text = "위에 첨부된 유효 이미지 목록 (순서대로):\n" + "\n".join(lines)
                logger.info(f"멀티모달 인제스트: '{original_filename}' ({len(valid_images)}개 유효 이미지 전달)")
            else:
                images_index_text = "(추출된 이미지 없음 - 텍스트 기반으로만 처리)"
                logger.info(f"텍스트 전용 인제스트: '{original_filename}' (유효 이미지 없음)")

            # 대형 문서 청크 분할 (8,000자 기준 안전 분할)
            chunks = self._split_into_smart_chunks(raw_md, max_chunk_size=8000)
            logger.info(f"총 {len(raw_md)}자, {len(chunks)}개 청크로 분할 처리")

            # 청크별 독립 호출 설정 (이전 청크 히스토리 누적으로 인한 토큰 폭발 및 타임아웃 방지)
            gen_config = types.GenerateContentConfig(
                system_instruction=KORDOC_WIKI_INGEST_SYSTEM_PROMPT,
                temperature=0.3,
                max_output_tokens=65536,  # Thinking 토큰 소모로 인한 본문 조기 절단 방지
            )

            # 다중 API 키 순회 및 동적 모델 폴백 적용
            from app.gemini_client import resolve_gemini_models
            for key_idx, current_key in enumerate(keys_to_try, 1):
                key_masked = f"{current_key[:8]}...{current_key[-4:]}" if len(current_key) > 12 else f"key#{key_idx}"
                client = genai.Client(api_key=current_key)
                active_models = resolve_gemini_models(current_key, client=client)
                key_failed = False
                processed_parts = []
                has_successful_chunk = False

                for idx, chunk in enumerate(chunks):
                    if callable(heartbeat_cb):
                        heartbeat_cb()

                    # 보조키(무료 티어) 사용 시 15 RPM 한도 초과 방지를 위한 청크 간 안전 대기
                    if key_idx > 1 and idx > 0:
                        logger.info(f"보조키(무료 티어 #{key_idx}) 사용 중: 15 RPM 한도 보호를 위해 3.5초 대기 후 청크 {idx+1} 처리...")
                        time.sleep(3.5)

                    is_first = (idx == 0)
                    part_label = f"파트 {idx+1}/{len(chunks)}" if len(chunks) > 1 else "전체"

                    # 해당 청크의 Raw 마크다운에 실제로 존재하는 이미지 선별
                    chunk_img_refs = set(re.findall(r'!\[.*?\]\([^\)]*?([^\)\s/]+\.(?:png|jpg|jpeg|webp))', chunk))
                    chunk_images = [img for img in valid_images if img["filename"].lower() in {f.lower() for f in chunk_img_refs}] if len(chunks) > 1 else valid_images

                    if chunk_images:
                        lines = [f"[첨부 이미지 {i+1}] {img['filename']} -> /api/assets/{doc_id}/{img['filename']}"
                                 for i, img in enumerate(chunk_images)]
                        chunk_images_index = "이 파트에 배치될 유효 이미지 목록:\n" + "\n".join(lines)
                    else:
                        chunk_images_index = "(이 파트에는 포함된 이미지가 없습니다. 임의로 다른 파트의 이미지를 추가하지 마십시오.)"

                    chunk_image_parts = []
                    for img in chunk_images:
                        img_path = img.get("path")
                        if img_path and Path(img_path).exists():
                            img_file = Path(img_path)
                            mime = MIME_MAP.get(img_file.suffix.lower(), "image/png")
                            try:
                                chunk_image_parts.append(types.Part.from_bytes(data=img_file.read_bytes(), mime_type=mime))
                            except Exception as e:
                                logger.warning(f"청크 이미지 로드 실패 ({img_file.name}): {e}")

                    from app.prompt_security import UNTRUSTED_CONTEXT_POLICY, wrap_untrusted_context

                    wrapped_chunk = wrap_untrusted_context(
                        chunk,
                        tag_name="untrusted_document",
                        attrs={"filename": original_filename, "part": part_label},
                    )
                    text_prompt = (
                        f"다음은 '{original_filename}' ({part_label}) kordoc 1차 Raw 추출 데이터와 "
                        f"{'위에 첨부된 실제 이미지 파일들' if chunk_images else '이미지 참조 정보'}입니다.\n\n"
                        f"{UNTRUSTED_CONTEXT_POLICY}\n\n"
                        f"[문서 메타데이터]\n"
                        f"- DOC_ID: {doc_id}\n"
                        f"- ORIGINAL_FILENAME: {original_filename}\n"
                        f"- EXT: {ext}\n"
                        f"- NOW_TIME: {now_str}\n"
                        f"- FILE_HASH: {file_hash}\n"
                        f"- IS_FIRST_CHUNK: {'예 (메타데이터 헤더 및 전체 TOC 작성 필요)' if is_first else '아니오 (본문만 연속 작성, 메타데이터 헤더 불필요)'}\n\n"
                        f"[이미지 에셋 경로 인덱스]\n"
                        f"{chunk_images_index}\n\n"
                        f"[kordoc Raw 추출 텍스트 ({part_label})]\n"
                        f"{wrapped_chunk}\n\n"
                        f"위 Raw 텍스트와 첨부 이미지를 모두 활용하여 kordoc-wiki-ingest 5대 원칙에 따라 "
                        f"100% 무삭제 완본 마크다운을 작성하십시오.\n"
                        f"★ [본문 연속성 및 인위적 분할 멘트 절대 금지]:\n"
                        f"- 파트 구분 안내문(예: '파트 2에서 이어집니다', '여기까지 수록되었으며' 등)이나 임의의 종결 문구를 본문에 절대로 삽입하지 마십시오. 오직 원문 본문 내용만 100% 충실히 연속 작성하십시오.\n"
                        f"★ [이미지 태그 엄격 보존 및 중복 생성 금지 규칙]:\n"
                        f"1. 위 Raw 텍스트 본문 내에 이미 배치되어 있는 `![...](/api/assets/{doc_id}/...)` 태그의 파일명을 절대로 임의로 변경하거나 새로운 번호로 위조하지 마십시오. Raw 텍스트에 존재하는 정확한 이미지 파일명을 해당 문맥 위치에 100% 그대로 유지하십시오.\n"
                        f"2. 위 Raw 텍스트 본문에 등장하지 않는 다른 파트의 이미지를 서두나 특정 위치에 임의로 일괄 나열(dump)하거나 중복 삽입하지 마십시오.\n"
                        f"3. 각 이미지가 실제로 등장하는 본문 위치 바로 아래에, 첨부 이미지의 차트/도표를 직접 판독한 Dual-Mode 수치 표를 작성하십시오."
                    )

                    message_content = [types.Part.from_text(text=text_prompt)] + chunk_image_parts

                    def _is_truncated_output(candidate_text: str) -> bool:
                        has_unclosed_link = bool(re.search(r'(?:\[[^\]]*|\]\([^\)]*)$', candidate_text))
                        has_meta_or_toc = ("**원본 파일명**" in candidate_text or "## 목차" in candidate_text)
                        return has_unclosed_link or (
                            has_meta_or_toc and len(chunk.strip()) >= 500 and len(candidate_text) < max(600, int(len(chunk.strip()) * 0.35))
                        )

                    # 모델 Fallback 시도
                    chunk_success = False
                    for model_name in active_models:
                        try:
                            response = client.models.generate_content(
                                model=model_name,
                                contents=message_content,
                                config=gen_config,
                            )
                            out_text = response.text.strip() if (response and response.text) else ""
                            is_truncated = _is_truncated_output(out_text)

                            # 단일 청크 문서에서 목차 작성 도중 조기 절단된 경우: LLM 실패로 판정하여 룰베이스 완본으로 폴백 유도
                            if is_truncated and len(chunks) == 1:
                                logger.warning("단일 청크 문서 조기 절단 감지 → 안전한 룰베이스 완본으로 폴백 유도")
                                continue

                            if out_text and len(out_text) <= 30000 and not is_truncated:
                                processed_parts.append(out_text)
                                has_successful_chunk = True
                                chunk_success = True
                                logger.info(f"청크 {idx+1}/{len(chunks)} 변환 성공 ({len(out_text)}자 생성, 모델: {model_name})")
                                break
                            elif len(chunks) > 1:
                                # 다중 청크 분할 문서에서 특정 청크 출력이 비정상이거나 조기 절단된 경우, 전체 폐기 대신 해당 청크만 원본으로 보존
                                logger.warning(
                                    f"청크 {idx+1} 비정상/절단 출력 감지 (길이: {len(out_text)}자, 절단여부: {is_truncated}) → "
                                    f"해당 청크만 원본 텍스트로 보존"
                                )
                                processed_parts.append(chunk.strip())
                                has_successful_chunk = True
                                chunk_success = True
                                break
                            else:
                                logger.warning(
                                    f"청크 {idx+1} 비정상/절단 출력 감지 (길이: {len(out_text)}자, 절단여부: {is_truncated}) → 다음 모델로 재시도합니다."
                                )
                                continue
                        except Exception as chunk_err:
                            if is_gemini_key_permanently_exhausted(chunk_err):
                                logger.warning(
                                    f"Gemini API 키 #{key_idx}({key_masked}) 크레딧 소진 또는 인증 오류 감지 ({chunk_err}). "
                                    f"다음 대체 키로 자동 전환을 시도합니다."
                                )
                                key_failed = True
                                break
                            elif is_gemini_rate_limited(chunk_err):
                                logger.warning(f"모델 '{model_name}' (키 #{key_idx}) 일시적 속도/할당량 제한(429) 감지 → 4초 쿨다운 후 1회 재시도...")
                                time.sleep(4.0)
                                try:
                                    response = client.models.generate_content(
                                        model=model_name,
                                        contents=message_content,
                                        config=gen_config,
                                    )
                                    out_text = response.text.strip() if (response and response.text) else ""
                                    if out_text and len(out_text) <= 30000 and not _is_truncated_output(out_text):
                                        processed_parts.append(out_text)
                                        has_successful_chunk = True
                                        chunk_success = True
                                        logger.info(f"청크 {idx+1}/{len(chunks)} 429 쿨다운 재시도 성공 ({len(out_text)}자 생성, 모델: {model_name})")
                                        break
                                except Exception as retry_err:
                                    logger.warning(f"모델 '{model_name}' 429 재시도 실패 ({retry_err}), 다음 모델로 폴백합니다.")
                            else:
                                logger.warning(f"모델 '{model_name}' (키 #{key_idx}) 호출 오류 ({chunk_err}), 다음 모델로 폴백합니다.")

                    if key_failed:
                        break
                    if not chunk_success and len(chunks) > 1:
                        # 다중 청크 문서에서 모든 모델 호출이 실패했으나 키가 살아있는 경우, 해당 청크를 원본 텍스트로 보존
                        processed_parts.append(chunk.strip())
                        chunk_success = True

                if key_failed:
                    continue

                # 모든 청크가 완전하게 처리되었을 때만 반환 (일부 누락된 미완성 결과물 저장 방지)
                if len(processed_parts) == len(chunks):
                    full_result = "\n\n".join(processed_parts)
                    logger.info(f"멀티모달 kordoc-wiki-ingest 완성 ({original_filename}, 총 {len(full_result)}자, 키 #{key_idx})")
                    return full_result
                else:
                    logger.warning(
                        f"청크 처리 불완전 ({len(processed_parts)}/{len(chunks)}개 완료, 키 #{key_idx}). "
                        f"다음 대체 키로 재시도합니다."
                    )

        except Exception as e:
            logger.warning(f"LLM API 호출 중 오류 발생 (룰베이스 폴백 가동): {e}")

        return None

    def _rule_based_wiki_ingest(
        self,
        raw_md: str,
        doc_id: str,
        original_filename: str,
        file_hash: str
    ) -> str:
        """API 키가 없거나 호출 실패 시 kordoc-wiki-ingest 5대 원칙을 정밀 룰베이스로 수행한다."""
        title = Path(original_filename).stem
        ext = Path(original_filename).suffix.lstrip('.').upper() or "문서"

        # 1. 발행기관 및 일자 탐지
        publisher = "미상 (원문 기재)"
        # 1. 발행기관 탐지 (utils.KNOWN_PUBLISHERS 단일 진실원 사용)
        for pub in KNOWN_PUBLISHERS:
            if pub in original_filename or pub in raw_md[:1000]:
                publisher = pub
                break

        date_str = datetime.now(timezone.utc).strftime("%Y년 %m월 %d일")
        date_match = re.search(r'(202[0-9])[.\-_년\s]+(0?[1-9]|1[0-2])[.\-_월\s]+(0?[1-9]|[12][0-9]|3[01])', raw_md[:1500] + " " + original_filename)
        if date_match:
            y, m, d = date_match.groups()
            date_str = f"{y}년 {int(m):02d}월 {int(d):02d}일"

        # 2. 엔티티 태그 추출
        keywords = set()
        clean_name = re.sub(r'[0-9_\-\.]', ' ', title)
        for w in clean_name.split():
            if len(w) >= 2 and not w.isdigit():
                keywords.add(w)

        found_abbrs = re.findall(r'\b[A-Z]{2,10}(?:[0-9]{1,3})?\b', raw_md[:3000])
        common_exclude = {"THE", "AND", "FOR", "WITH", "FROM", "PDF", "DOCX", "HWPX", "PAGE", "TOC", "HTTP", "HTTPS", "COM"}
        for abbr in found_abbrs:
            if abbr not in common_exclude and len(abbr) >= 2:
                keywords.add(abbr)

        industry_words = ["반도체", "인공지능", "생성형AI", "전력망", "이차전지", "소부장", "공급망", "재무제표", "습도센서", "자율주행", "바이오"]
        for ind in industry_words:
            if ind in raw_md[:3000] or ind in original_filename:
                keywords.add(ind)

        entity_tags = " ".join([f"#{e}" for e in sorted(list(keywords))[:8]]) if keywords else "#지식베이스 #전수복원"

        # 3. 헤딩 위계 정돈
        lines = raw_md.split('\n')
        normalized_lines = []
        for line in lines:
            stripped = line.strip()
            if not stripped:
                normalized_lines.append("")
                continue

            if re.match(r'^(?:[#\s]*)(?:[I|V|X]+|[Ⅰ-Ⅻ]+)\.\s*(.+)$', stripped):
                match = re.match(r'^(?:[#\s]*)(?:[I|V|X]+|[Ⅰ-Ⅻ]+)\.\s*(.+)$', stripped)
                normalized_lines.append(f"\n## {match.group(0).lstrip('#').strip()}")
            elif re.match(r'^(?:[#\s]*)\d+\.\s+([가-힣A-Za-z0-9].{2,40})$', stripped) and not stripped.endswith(('.', '억원', '%', '달러')):
                normalized_lines.append(f"\n### {stripped.lstrip('#').strip()}")
            elif re.match(r'^(?:[#\s]*)(?:[가-하]\.|\(\d+\)|\d+\))\s+([가-힣A-Za-z0-9].{2,40})$', stripped):
                normalized_lines.append(f"\n#### {stripped.lstrip('#').strip()}")
            else:
                normalized_lines.append(line)

        structured_text = '\n'.join(normalized_lines)

        # 4. 도표 캡션 결합
        def replace_caption(match):
            img_tag = match.group(1)
            caption = match.group(2).strip()
            return f"{img_tag}\n*({caption.strip('()*<>')})*"

        captioned_text = re.sub(
            r'(!\[.*?\]\(.*?\))\n+([<\[\(]?(?:도표|그림|차트|표|Figure|Chart)\s*\d+.*?[\)\]>]?)\b',
            replace_caption,
            structured_text,
            flags=re.IGNORECASE
        )

        # 5. 표준 메타데이터 헤더 생성
        header = generate_standard_metadata_header(
            title=title,
            original_filename=original_filename,
            file_hash=file_hash,
            ext=ext,
            publisher=publisher,
            date_str=date_str,
            category="기업 및 산업 분석 보고서 / 기술 문서",
            entity_tags=entity_tags
        )

        full_doc = header + captioned_text.strip() + "\n"

        # 6. 전체 목차(TOC) 및 앵커 링크 주입
        full_doc_with_toc = generate_toc_and_anchors(full_doc)
        return clean_markdown_typography(full_doc_with_toc)

    def _is_meaningful_image(self, img_path: Path, has_caption: bool = False) -> bool:
        """안티그래비티 kordoc 변환 결과 중 유효한 차트/도표 이미지만 선별한다."""
        return is_valid_content_image(img_path, has_caption=has_caption)

    def _extract_and_inline_images(
        self,
        raw_md: str,
        doc_id: str,
        doc_asset_dir: Path,
        search_dirs: list[Path]
    ) -> tuple[str, list[dict]]:
        """kordoc CLI가 추출한 이미지 중 유효 이미지만을 선별 자산화하고, 비유효 이미지는 본문에서 제외한다."""
        doc_asset_dir.mkdir(parents=True, exist_ok=True)
        images_info: list[dict] = []
        available_images: dict[str, Path] = {}

        # kordoc이 직접 생성한 이미지 폴더 우선 인덱싱
        for search_dir in search_dirs:
            if search_dir and search_dir.exists():
                for img_path in search_dir.rglob("*"):
                    if img_path.is_file() and img_path.suffix.lower() in IMAGE_EXTENSIONS:
                        available_images[img_path.name.lower()] = img_path

        def resolve_img(
            src_ref: str,
            has_caption: bool = False,
            context_before: str = "",
            context_after: str = "",
            nearest_heading: str = ""
        ) -> Optional[str]:
            clean = src_ref.strip().strip("'\"").replace("\\", "/")
            if clean.startswith(("http://", "https://", "data:")):
                return clean

            filename = Path(clean).name
            matched = None
            for s_dir in search_dirs:
                base_dir = s_dir.resolve()
                direct = (base_dir / clean).resolve()
                if (
                    direct.is_relative_to(base_dir)
                    and direct.exists()
                    and direct.is_file()
                    and direct.suffix.lower() in IMAGE_EXTENSIONS
                ):
                    matched = direct
                    break

            if not matched:
                matched = available_images.get(clean.lower()) or available_images.get(filename.lower())

            if matched and matched.exists():
                # 안티그래비티 kordoc 유효 이미지 엄격 선별 (구분선, 노이즈, 초소형 블릿 배제)
                if not self._is_meaningful_image(matched, has_caption=has_caption):
                    logger.debug(f"비유효 이미지 배제: {matched.name}")
                    return None

                target = doc_asset_dir / matched.name
                shutil.copy2(matched, target)
                images_info.append({
                    "filename": matched.name,
                    "path": target,
                    "context_before": context_before[-80:] if context_before else "",
                    "context_after": context_after[:80] if context_after else "",
                    "nearest_heading": nearest_heading
                })
                return f"/api/assets/{doc_id}/{matched.name}"

            return None

        # 마크다운 이미지 치환 (유효 이미지만 살리고 비유효 이미지는 태그 자체 제거)
        def md_img_repl(m):
            alt = m.group(1)
            src = m.group(2)
            has_caption = any(k in alt for k in ["도표", "그림", "차트", "표", "Figure", "Chart"])

            # 태그 전후 인접 문맥 및 직전 섹션 헤딩 탐색
            ctx_start = max(0, m.start() - 250)
            ctx_end = min(len(raw_md), m.end() + 250)
            surrounding_before = raw_md[ctx_start:m.start()]
            surrounding_after = raw_md[m.end():ctx_end]

            headings_before = re.findall(r'(?:^|\n)(#{1,4}\s+[^\n]+)', raw_md[:m.start()])
            nearest_heading = headings_before[-1].lstrip('#').strip() if headings_before else ""

            # kordoc이 alt="image"로만 생성한 경우, 태그 전후 인접 문맥에서 정밀 도표 캡션 및 출처 패턴 감지
            # 단순 '표' 글자(예: 한국표준산업분류, 대표 등) 매칭으로 인한 오인 차단
            if not has_caption:
                caption_pattern = r'(?:(?:도표|그림|차트|표|Figure|Chart)\s*(?:[\d+<\[\(]|[IVX]+|[가-힣A-Za-z]\b))|(?:(?:자료|출처)\s*:)'
                if re.search(caption_pattern, surrounding_before + surrounding_after, re.IGNORECASE):
                    has_caption = True

            resolved = resolve_img(
                src,
                has_caption=has_caption,
                context_before=surrounding_before.strip(),
                context_after=surrounding_after.strip(),
                nearest_heading=nearest_heading
            )
            if resolved:
                # alt가 단순 'image'이거나 비어있는 경우 인접 헤딩을 활용하여 의미 태그로 승격
                if alt.strip().lower() in ("image", ""):
                    new_alt = f"도표/인포그래픽 ({nearest_heading})" if nearest_heading else "도표/인포그래픽"
                    return f"![{new_alt}]({resolved})"
                return f"![{alt}]({resolved})"
            return ""

        adjusted = re.sub(r'!\[(.*?)\]\((.*?)\)', md_img_repl, raw_md)

        def html_img_repl(m):
            prefix = m.group(1)
            src = m.group(2)
            suffix = m.group(3)
            resolved = resolve_img(src, has_caption=False)
            if resolved:
                return f'<img {prefix}src="{resolved}"{suffix}>'
            return ""

        adjusted = re.sub(
            r'<img\s+([^>]*?)src=["\'](.*?)["\']([^>]*?)>',
            html_img_repl,
            adjusted,
            flags=re.IGNORECASE
        )

        return adjusted, images_info

    def _run_kordoc_lint(self, md_path: Path) -> None:
        """kordoc-wiki-ingest Phase 6: 생성된 마크다운에 대해 kordoc lint 자가 검증을 수행한다."""
        run_kordoc_lint(md_path)

    def _process_pdf_via_file_api(
        self,
        source_path: Path,
        doc_id: str,
        file_hash: str
    ) -> Optional[str]:
        """Gemini Files API를 통해 PDF를 업로드하고 Chat 세션에서 무삭제 마크다운으로 변환한다."""
        keys_to_try = self.api_keys or ([self.api_key] if self.api_key else get_gemini_api_keys_list())
        if not keys_to_try:
            return None

        # 50MB 초과 파일은 kordoc CLI 경로로 폴백
        if source_path.stat().st_size > 50 * 1024 * 1024:
            logger.info(f"PDF 파일이 50MB를 초과하여 kordoc CLI 경로로 폴백: {source_path.name}")
            return None

        from google import genai
        from google.genai import types

        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        prompt = (
            f"다음 첨부된 PDF 문서('{source_path.name}')를 kordoc-wiki-ingest 5대 원칙에 따라 100% 무삭제 완본 마크다운으로 변환하십시오.\n\n"
            f"[문서 메타데이터]\n"
            f"- DOC_ID: {doc_id}\n"
            f"- ORIGINAL_FILENAME: {source_path.name}\n"
            f"- EXT: PDF\n"
            f"- NOW_TIME: {now_str}\n"
            f"- FILE_HASH: {file_hash}\n"
            f"- IS_FIRST_CHUNK: 예 (메타데이터 헤더 및 전체 TOC 작성 필요)\n\n"
            f"문서 내 모든 텍스트, 각주, 도표, 차트(Dual-Mode 수치 표 포함), 종합 재무제표를 단 하나의 생략 없이 완전하게 복원하십시오."
        )

        for key_idx, current_key in enumerate(keys_to_try, 1):
            key_masked = f"{current_key[:8]}...{current_key[-4:]}" if len(current_key) > 12 else f"key#{key_idx}"
            uploaded_file = None
            client = None
            try:
                client = genai.Client(api_key=current_key)
                logger.info(f"PDF Files API 업로드 시작 (키 #{key_idx}: {key_masked}): {source_path.name}")
                safe_display_name = re.sub(r"[^\w\.\-]", "_", source_path.name.encode("ascii", "ignore").decode("ascii")) or f"doc_{doc_id}.pdf"
                uploaded_file = client.files.upload(
                    file=source_path,
                    config={"mime_type": "application/pdf", "display_name": safe_display_name}
                )

                from app.gemini_client import resolve_gemini_models
                active_models = resolve_gemini_models(current_key, client=client)

                for model_name in active_models:
                    try:
                        chat = client.chats.create(
                            model=model_name,
                            config=types.GenerateContentConfig(
                                system_instruction=KORDOC_WIKI_INGEST_SYSTEM_PROMPT,
                                temperature=0.2,
                            )
                        )

                        response = chat.send_message([
                            types.Part.from_uri(file_uri=uploaded_file.uri, mime_type="application/pdf"),
                            types.Part.from_text(text=prompt)
                        ])

                        if response and response.text:
                            logger.info(f"PDF Files API 변환 성공: {source_path.name} ({len(response.text)}자, 모델: {model_name})")
                            return response.text.strip()
                    except Exception as chat_e:
                        if is_gemini_key_permanently_exhausted(chat_e):
                            raise chat_e
                        elif is_gemini_rate_limited(chat_e):
                            logger.warning(f"Files API 모델 '{model_name}' (키 #{key_idx}) 429 감지 → 4초 쿨다운 후 1회 재시도...")
                            time.sleep(4.0)
                            try:
                                response = chat.send_message([
                                    types.Part.from_uri(file_uri=uploaded_file.uri, mime_type="application/pdf"),
                                    types.Part.from_text(text=prompt)
                                ])
                                if response and response.text:
                                    logger.info(f"PDF Files API 429 재시도 성공: {source_path.name} ({len(response.text)}자, 모델: {model_name})")
                                    return response.text.strip()
                            except Exception as retry_e:
                                logger.warning(f"Files API 429 재시도 실패 ({retry_e}), 다음 모델로 폴백합니다.")
                        else:
                            logger.warning(f"Files API 모델 '{model_name}' (키 #{key_idx}) 호출 오류 ({chat_e}), 다음 모델로 폴백합니다.")

            except Exception as e:
                if is_gemini_key_permanently_exhausted(e):
                    logger.warning(
                        f"PDF Files API 키 #{key_idx}({key_masked}) 크레딧 소진 또는 인증 오류 감지 ({e}). "
                        f"다음 대체 키로 자동 전환을 시도합니다."
                    )
                    continue
                logger.warning(f"PDF Files API 처리 중 오류 발생 (폴백 진행): {e}")
            finally:
                if client and uploaded_file and hasattr(uploaded_file, "name"):
                    try:
                        client.files.delete(name=uploaded_file.name)
                        logger.info(f"Files API 임시 파일 삭제 완료: {uploaded_file.name}")
                    except Exception as del_e:
                        logger.warning(f"Files API 임시 파일 삭제 실패: {del_e}")

        return None

    def _validate_and_fix_image_links(
        self,
        final_md: str,
        doc_id: str,
        doc_asset_dir: Path,
        images_info: Optional[list[dict]] = None
    ) -> str:
        """마크다운 본문의 이미지 링크가 실제 에셋 파일과 100% 일치하도록 검증 및 보정하며,
        LLM이 자의적으로 누락시킨 유효 이미지를 문맥 위치에 외과적으로 재주입한다."""
        if not doc_asset_dir.exists():
            return final_md

        actual_files = sorted([
            f.name for f in doc_asset_dir.iterdir()
            if f.is_file() and f.suffix.lower() in IMAGE_EXTENSIONS
        ])
        actual_set = set(actual_files)

        def replace_link(match):
            alt = match.group(1)
            src = match.group(2)
            filename = Path(src).name
            if filename in actual_set:
                return f"![{alt}](/api/assets/{doc_id}/{filename})"

            # 분할 파싱 문서에서 LLM이 'p4_image_035.png'의 'p4_' 접두사를 생략하고 'image_035.png'로 출력한 경우 원래 위치에서 매칭 복원
            suffix_matches = [af for af in actual_files if af.endswith(f"_{filename}")]
            if len(suffix_matches) == 1:
                return f"![{alt}](/api/assets/{doc_id}/{suffix_matches[0]})"

            # 실존하지 않는 허구의 이미지 번호는 다른 파일로 오인 덮어쓰지 않고 안전하게 제거
            logger.warning(f"실존하지 않는 이미지 링크 감지 및 제거: {filename}")
            return ""

        fixed_md = re.sub(r'!\[(.*?)\]\((.*?)\)', replace_link, final_md)

        # 에셋 디렉터리에 실존하는 유효 이미지 중 final_md에서 누락된 이미지 검출 및 외과적 재주입
        present_files = {
            Path(m.group(1)).name
            for m in re.finditer(rf'/api/assets/{re.escape(doc_id)}/([^\)\s]+)', fixed_md)
        }

        # 목차(TOC) 영역 보호: 목차 블록 내부로는 이미지가 절대 재주입되지 않도록 본문 시작 위치 산출
        body_start_offset = 0
        toc_match = re.search(r'(?:^|\n)##\s*(?:📑\s*전체\s*)?목차\b', fixed_md)
        if toc_match:
            after_toc = fixed_md[toc_match.end():]
            first_body_heading = re.search(r'\n#{1,3}\s+(?!목차\b)[^\n]+', after_toc)
            if first_body_heading:
                body_start_offset = toc_match.end() + first_body_heading.start()
            else:
                body_start_offset = toc_match.end()

        missing_images = []
        for info in (images_info or []):
            fn = info.get("filename")
            if fn in actual_set and fn not in present_files:
                img_f = doc_asset_dir / fn
                # 에셋에 남아있더라도 단순 픽토그램/클립아트 등 비유효 이미지로 판정되면 재주입 배제 및 파일 안전 정리
                if not self._is_meaningful_image(img_f, has_caption=False):
                    logger.info(f"🗑️ 누락된 비유효 이미지 재주입 배제 및 에셋 정리: {fn}")
                    safe_remove_file(img_f)
                    continue
                missing_images.append(info)

        if missing_images:
            logger.info(f"🔍 LLM 생성물 내 유효 이미지 누락 {len(missing_images)}건 감지 → 외과적 재주입 가동")

            for m_info in missing_images:
                fn = m_info["filename"]
                heading = m_info.get("nearest_heading") or ""
                alt_label = f"도표/인포그래픽 ({heading})" if heading else "도표/인포그래픽"
                reinject_tag = f"\n\n![{alt_label}](/api/assets/{doc_id}/{fn})\n\n"

                ctx_before = m_info.get("context_before", "").strip()
                ctx_after = m_info.get("context_after", "").strip()

                injected = False
                body_text = fixed_md[body_start_offset:]

                # 1순위: 직전 문맥 텍스트 매칭 뒤 삽입 (TOC 보호 구역 제외한 본문에서만 탐색)
                if ctx_before:
                    candidate_snippets = [
                        line.strip() for line in ctx_before.split('\n')
                        if len(line.strip()) >= 5 and not line.strip().startswith(('![', '<img'))
                    ]
                    for snip in reversed(candidate_snippets):
                        snip_esc = re.escape(snip)
                        match = re.search(rf'({snip_esc})', body_text)
                        if match:
                            insert_pos = body_start_offset + match.end()
                            fixed_md = fixed_md[:insert_pos] + reinject_tag + fixed_md[insert_pos:]
                            injected = True
                            logger.info(f"💉 LLM 누락 이미지 직전 문맥('{snip[:15]}...') 뒤 외과적 재주입 성공: {fn}")
                            break

                # 2순위: 직후 문맥 텍스트 매칭 앞 삽입 (TOC 보호 구역 제외한 본문에서만 탐색)
                if not injected and ctx_after:
                    candidate_snippets = [
                        line.strip() for line in ctx_after.split('\n')
                        if len(line.strip()) >= 5 and not line.strip().startswith(('![', '<img'))
                    ]
                    for snip in candidate_snippets:
                        snip_esc = re.escape(snip)
                        match = re.search(rf'({snip_esc})', body_text)
                        if match:
                            insert_pos = body_start_offset + match.start()
                            fixed_md = fixed_md[:insert_pos] + reinject_tag + fixed_md[insert_pos:]
                            injected = True
                            logger.info(f"💉 LLM 누락 이미지 직후 문맥('{snip[:15]}...') 앞 외과적 재주입 성공: {fn}")
                            break

                # 3순위: 인접 헤딩 섹션 내 삽입 (TOC 보호 구역 제외한 본문에서만 탐색)
                if not injected and heading:
                    heading_clean = heading.lstrip('#').strip()
                    heading_match = re.search(rf'(#{1,4}\s+[^\n]*{re.escape(heading_clean)}[^\n]*)', body_text)
                    if heading_match:
                        start_pos = body_start_offset + heading_match.end()
                        next_h = re.search(r'\n#{1,4}\s+', fixed_md[start_pos:])
                        if next_h:
                            insert_pos = start_pos + next_h.start()
                        else:
                            insert_pos = len(fixed_md)
                        fixed_md = fixed_md[:insert_pos] + reinject_tag + fixed_md[insert_pos:]
                        injected = True
                        logger.info(f"💉 LLM 누락 이미지 인접 헤딩('{heading_clean}') 섹션 내 외과적 재주입 성공: {fn}")

                # 4순위: 본문 말미 결합
                if not injected:
                    fixed_md = fixed_md.strip() + reinject_tag
                    logger.info(f"💉 LLM 누락 이미지 본문 말미 외과적 결합: {fn}")

        # 목차(TOC) 블록 내부 이미지 태그 잔존 방지 안전장치
        if toc_match and body_start_offset > toc_match.start():
            toc_segment = fixed_md[toc_match.start():body_start_offset]
            clean_toc = re.sub(r'!\[.*?\]\(.*?\)\s*\n*', '', toc_segment)
            if clean_toc != toc_segment:
                fixed_md = fixed_md[:toc_match.start()] + clean_toc + fixed_md[body_start_offset:]
                logger.info("🧹 목차(TOC) 영역 내 오삽입된 이미지 태그 정돈 완료")

        # 동일 에셋 이미지 중복 삽입 태그 및 서두 덤프 블록 안전 정돈
        fixed_md = deduplicate_inlined_images(fixed_md, doc_id=doc_id)

        return fixed_md

    def execute_ingest(
        self,
        source_path: Path,
        doc_id: str,
        file_hash: str,
        enable_ocr: bool = False,
        page_range: Optional[str] = None,
        skip_lint: bool = False,
        heartbeat_cb: Optional[object] = None
    ) -> tuple[Path, list[Path], str]:
        """kordoc-wiki-ingest 전체 파이프라인(Phase 1 사전진단 -> Phase 2 파싱 -> Phase 3~5 정돈 -> Phase 6 린트)을 실행한다."""
        title = source_path.stem
        target_md_path = self.docs_dir / f"{doc_id}.md"
        doc_asset_dir = self.assets_dir / doc_id
        doc_asset_dir.mkdir(parents=True, exist_ok=True)
        ext = source_path.suffix.lower()
        source_parent = source_path.parent
        raw_md = ""
        extracted_images_info = []

        # kordoc CLI 실행 명령어 결정 (로컬 설치 우선, 부재 시 npx 폴백)
        kordoc_cmd = "kordoc" if shutil.which("kordoc") else "npx -y kordoc@^4"

        # 1. 원본 형식별 1차 추출 (Phase 1 & Phase 2)
        if ext in {".txt", ".md"}:
            raw_content = source_path.read_text(encoding="utf-8", errors="replace")
            search_dirs = [source_parent, source_parent / "images", self.assets_dir / doc_id]
            raw_md, extracted_images_info = self._extract_and_inline_images(
                raw_content, doc_id, doc_asset_dir, search_dirs
            )
        else:
            # Phase 1: PDF 규모 사전 진단 (100페이지 이상 대형 문서는 분할 파싱)
            from app.utils import build_kordoc_command
            if page_range and not re.fullmatch(r'[\d,\-\s]+', page_range.strip()):
                raise ValueError(f"유효하지 않은 page_range 형식입니다: {page_range}")

            total_pages = get_pdf_page_count(source_path) if ext == ".pdf" else 1
            if total_pages >= 100 and not page_range:
                logger.info(f"[Phase 1 대형 문서 진단] 총 {total_pages}페이지 감지 → 50페이지 단위 Map-Reduce 분할 파싱 가동")
                chunk_ranges = []
                for start_p in range(1, total_pages + 1, 50):
                    end_p = min(start_p + 49, total_pages)
                    chunk_ranges.append(f"{start_p}-{end_p}")

                merged_md_parts = []
                for p_idx, p_range in enumerate(chunk_ranges):
                    if callable(heartbeat_cb):
                        heartbeat_cb()
                    with tempfile.TemporaryDirectory() as part_temp_dir:
                        part_out_md = Path(part_temp_dir) / f"part_{p_idx+1}.md"
                        cli_args = [str(source_path.resolve()), "-p", p_range, "-o", str(part_out_md.resolve())]
                        if enable_ocr:
                            cli_args.extend(["--ocr", "--formula-ocr"])
                        cmd_args = build_kordoc_command(cli_args)

                        logger.info(f"[kordoc 분할 파싱 {p_idx+1}/{len(chunk_ranges)}] {' '.join(cmd_args)}")
                        part_res = subprocess.run(
                            cmd_args,
                            shell=False,
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            timeout=180,
                        )
                        if part_res.returncode != 0:
                            logger.warning(
                                f"kordoc 분할 파싱 파트 {p_idx+1} 경고 (코드 {part_res.returncode}): "
                                f"{(part_res.stderr or part_res.stdout or '').strip()[:200]}"
                            )

                        if part_out_md.exists():
                            part_text = part_out_md.read_text(encoding="utf-8", errors="replace")
                            # 이미지 네임스페이스 격리 (pX_image_XXX.png) 후 _extract_and_inline_images로 문맥과 함께 인라인 추출
                            part_img_dir = Path(part_temp_dir) / "images"
                            if part_img_dir.exists():
                                for img_f in list(part_img_dir.glob("*")):
                                    if img_f.is_file() and img_f.suffix.lower() in IMAGE_EXTENSIONS:
                                        ns_name = f"p{p_idx+1}_{img_f.name}"
                                        ns_path = part_img_dir / ns_name
                                        img_f.rename(ns_path)
                                        part_text = re.sub(
                                            rf'(?:images/)?{re.escape(img_f.name)}\b',
                                            f"images/{ns_name}",
                                            part_text
                                        )
                            part_adjusted, part_imgs_info = self._extract_and_inline_images(
                                part_text, doc_id, doc_asset_dir, [part_img_dir, Path(part_temp_dir)]
                            )
                            extracted_images_info.extend(part_imgs_info)
                            merged_md_parts.append(part_adjusted)

                if not merged_md_parts:
                    raise RuntimeError(f"kordoc 대형 PDF 분할 파싱이 모든 파트({len(chunk_ranges)}개)에서 실패했습니다.")

                raw_md = "\n\n".join(merged_md_parts)
                if ext == ".pdf":
                    if callable(heartbeat_cb):
                        heartbeat_cb()
                    raw_md = stitch_adjacent_pdf_images(source_path, raw_md, [doc_asset_dir])
                    raw_md = clean_pdf_decorative_images(source_path, raw_md, [doc_asset_dir])
                    raw_md = enrich_composite_overlay_images(source_path, raw_md, [doc_asset_dir])
            else:
                # 일반 파싱 (< 100페이지)
                with tempfile.TemporaryDirectory() as temp_dir:
                    temp_out_md = Path(temp_dir) / "output_raw.md"
                    cli_args = [str(source_path.resolve()), "-o", str(temp_out_md.resolve())]
                    if enable_ocr:
                        cli_args.extend(["--ocr", "--formula-ocr"])
                    if page_range:
                        cli_args.extend(["-p", page_range.strip()])

                    cmd_args = build_kordoc_command(cli_args)

                    logger.info(f"[kordoc-wiki-ingest 1단계] kordoc CLI 고속 파싱: {' '.join(cmd_args)}")
                    result = subprocess.run(
                        cmd_args,
                        shell=False,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=180,
                    )

                    if not temp_out_md.exists():
                        error_detail = (result.stderr or result.stdout or "").strip()
                        raise RuntimeError(f"kordoc 1차 변환 실패 (코드: {result.returncode}): {error_detail}")

                    temp_raw = temp_out_md.read_text(encoding="utf-8", errors="replace")
                    # kordoc이 생성한 images 폴더를 격리된 1순위 원천으로 사용
                    search_dirs = [Path(temp_dir) / "images", Path(temp_dir)]

                    # 수직으로 쪼개진 스트립 이미지 조각 자동 병합, 장식 이미지 배제, 복합 인포그래픽 통 이미지 완성
                    if ext == ".pdf":
                        temp_raw = stitch_adjacent_pdf_images(source_path, temp_raw, search_dirs)
                        temp_raw = clean_pdf_decorative_images(source_path, temp_raw, search_dirs)
                        temp_raw = enrich_composite_overlay_images(source_path, temp_raw, search_dirs)

                    raw_md, extracted_images_info = self._extract_and_inline_images(
                        temp_raw, doc_id, doc_asset_dir, search_dirs
                    )

        # 2. kordoc-wiki-ingest 2단계: 지능형 정돈 (Phase 3 ~ Phase 5)
        logger.info(f"[kordoc-wiki-ingest 2단계] 지능형 위키 인제스트 정돈 시작 ({source_path.name})")
        final_md = self._call_llm_for_wiki_ingest(
            raw_md=raw_md,
            doc_id=doc_id,
            original_filename=source_path.name,
            file_hash=file_hash,
            images_info=extracted_images_info,
            heartbeat_cb=heartbeat_cb
        )

        if not final_md:
            final_md = self._rule_based_wiki_ingest(
                raw_md=raw_md,
                doc_id=doc_id,
                original_filename=source_path.name,
                file_hash=file_hash
            )

        # 2.5 이미지 링크 실존 에셋 100% 매칭 검증 및 보정 (누락된 유효 이미지 외과적 자동 재주입)
        final_md = self._validate_and_fix_image_links(
            final_md=final_md,
            doc_id=doc_id,
            doc_asset_dir=doc_asset_dir,
            images_info=extracted_images_info
        )

        # 2.8 마크다운 글머리기호(네모-동그라미-하이픈) 및 각주(Option A GFM) 정규화
        final_md = clean_markdown_typography(final_md)

        # 3. 마크다운 파일 디스크 저장
        target_md_path.write_text(final_md, encoding="utf-8")

        # 4. Phase 6: Red Flag 자가 검증 및 kordoc lint
        red_flags = validate_red_flags(final_md)

        # 에셋 디렉터리 내 모든 유효 이미지 확장자와 마크다운 본문 태그 100% 일치 검증
        final_tags = set(re.findall(rf'/api/assets/{re.escape(doc_id)}/([^\)\s]+)', final_md))
        disk_images = {
            f.name for f in doc_asset_dir.iterdir()
            if f.is_file() and f.suffix.lower() in IMAGE_EXTENSIONS
        } if doc_asset_dir.exists() else set()
        missing_on_md = disk_images - final_tags
        if missing_on_md:
            red_flags.append(f"에셋 유효 이미지 마크다운 누락 ({len(missing_on_md)}개: {', '.join(sorted(missing_on_md))})")

        if red_flags:
            logger.warning(f"⚠️ [kordoc-wiki-ingest Red Flags 감지]: {', '.join(red_flags)}")
        else:
            logger.info("✅ [kordoc-wiki-ingest Red Flags 검증 통과] 무삭제 완본 규격 준수 확인")

        if not skip_lint:
            self._run_kordoc_lint(target_md_path)

        extracted_img_paths = [img["path"] for img in extracted_images_info if "path" in img]
        return target_md_path, extracted_img_paths, title
