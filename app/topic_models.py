"""주제별 종합 보고서의 구조화된 생성 및 결정론적 마크다운 조립을 위한 Pydantic 데이터 모델."""

from typing import Optional
from pydantic import BaseModel, Field


class TableBlock(BaseModel):
    """보고서에 포함되는 구조화된 마크다운 표 블록."""
    title: Optional[str] = Field(default=None, description="표 제목 또는 설명")
    headers: list[str] = Field(default_factory=list, description="표 열 헤더 목록 (예: ['구분', '2024년', '2029년(E)', 'CAGR'])")
    rows: list[list[str]] = Field(default_factory=list, description="표 데이터 행 목록")
    caption: Optional[str] = Field(default=None, description="표 하단 단위 및 출처 주석 (예: '단위: 억 달러, 자료: MarketsandMarkets')")


class ImageAssetBlock(BaseModel):
    """보고서 본문에 인라인 결합되는 시각 자산 블록."""
    url: str = Field(description="이미지 경로 (예: '/api/assets/DOC_ID/image_001.png')")
    alt: str = Field(description="이미지 대체 텍스트")
    caption: Optional[str] = Field(default=None, description="시각적 캡션 (예: '도표: 글로벌 AI 에이전트 시장 규모')")


class SectionBlock(BaseModel):
    """5대 표준 목차의 개별 섹션 블록."""
    section_number: int = Field(description="목차 번호 (1: 기술개요, 2: 기술동향, 3: 시장동향, 4: 주요업체, 5: 데이터출처)")
    title: str = Field(description="섹션 제목 (예: '기술개요', '기술동향')")
    insight: Optional[str] = Field(default=None, description="1장 핵심 요약 (Key Insight)")
    paragraphs: list[str] = Field(default_factory=list, description="본문 문단 목록 (각 문단 종결부에 출처 표기 포함)")
    tables: list[TableBlock] = Field(default_factory=list, description="섹션에 포함된 필수 비교/전망 표 목록")
    images: list[ImageAssetBlock] = Field(default_factory=list, description="섹션에 인라인 배치된 시각 도표 이미지 목록")


class FootnoteItem(BaseModel):
    """문서 최하단에 수록되는 표준 GFM 각주 항목."""
    index: int = Field(description="각주 번호 (1, 2, 3...)")
    term: str = Field(description="전문 용어 (예: '트랜스포머', '환각')")
    definition: str = Field(description="용어 해설 내용")


import re
from datetime import datetime, timezone


class StructuredTopicReport(BaseModel):
    """Gemini LLM이 생성하는 5대 표준 목차 구조화된 종합 보고서 최상위 모델."""
    title: str = Field(description="보고서 정식 명칭 (예: '양자 컴퓨팅 종합 기술 및 시장 분석 보고서')")
    topic: str = Field(description="보고서 주제어 (예: '양자 컴퓨팅')")
    created_at: Optional[str] = Field(default=None, description="생성일시 UTC 문자열 (미지정 시 현재 UTC 시각 자동 채움)")
    sections: list[SectionBlock] = Field(default_factory=list, description="1장부터 5장까지의 순차적 섹션 블록")
    sources: list[str] = Field(default_factory=list, description="5장 데이터 출처에 수록될 원본 문서 마크다운 링크 목록")
    footnotes: list[FootnoteItem] = Field(default_factory=list, description="표준 GFM 각주 목록")


class PatchedSection(BaseModel):
    """섹션 단위 외과적 보정(Surgical Section Patch) 시 LLM이 반환하는 단일 섹션 패치 블록."""
    section_number: int = Field(ge=1, le=5, description="패치 대상 목차 번호 (1~5)")
    content: str = Field(description="해당 섹션의 완전한 마크다운 본문 (## N. 제목 헤더 포함)")


class SectionPatchResponse(BaseModel):
    """특정 결함 섹션만 외과적으로 치환하기 위한 구조화 패치 응답 스키마."""
    patched_sections: list[PatchedSection] = Field(default_factory=list, description="보정된 섹션 목록")
    new_sources: list[str] = Field(default_factory=list, description="5장 데이터 출처에 추가할 신규 출처 링크 목록")
    new_footnotes: list[FootnoteItem] = Field(default_factory=list, description="최하단에 추가할 신규 GFM 각주 목록")


def assemble_markdown_from_structured_report(report: StructuredTopicReport) -> str:
    """구조화된 보고서 Pydantic 객체를 100% 무결성을 갖춘 표준 GFM 마크다운으로 결정론적 조립(Assemble)한다.
    
    - 표 헤더-구분선 사이 무개행 및 표 앞뒤 개행 2개(\n\n) 엄격 격리
    - 출처 태그 직후 개행 누락 원천 차단
    - 도표 이미지와 캡션의 단독 행 배치
    - 각주 정의 최하단 분리 수록
    """
    lines: list[str] = []
    created_str = (report.created_at or "").strip() or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    # 1. 메타데이터 헤더
    lines.append(f"# {report.title.strip()}")
    lines.append("> - **문서분류**: 🤖 AI 생성 주제 보고서 (Synthesized Report)")
    lines.append(f"> - **주제어**: {report.topic.strip()}")
    lines.append(f"> - **생성일시**: {created_str}")
    lines.append("> - **기반 데이터**: WikiDB 지식 저장소 심층 합성")
    lines.append("")
    lines.append("---")
    lines.append("")

    # 2. 섹션 1~4 조립
    for sec in report.sections:
        if sec.section_number == 5:
            continue  # 5장은 하단에서 별도 일원화 처리

        lines.append(f"## {sec.section_number}. {sec.title.strip()}")

        # 1장의 핵심 요약 인용구
        if sec.section_number == 1 and sec.insight:
            lines.append(f"> 💡 **핵심 요약 (Key Insight)**: {sec.insight.strip()}")
            lines.append("")

        # 본문 문단들 조립
        for para in sec.paragraphs:
            p_clean = para.strip()
            if p_clean:
                lines.append(p_clean)
                lines.append("")

        # 섹션 내 표 조립
        for tbl in sec.tables:
            if not tbl.headers:
                continue

            if tbl.title:
                lines.append(f"### {tbl.title.strip()}")
                lines.append("")

            # 표 헤더 행
            header_line = "| " + " | ".join(h.strip() for h in tbl.headers) + " |"
            sep_line = "|:---" * len(tbl.headers) + "|"

            lines.append(header_line)
            lines.append(sep_line)

            for row in tbl.rows:
                # 열 개수 맞춤
                padded = row + [""] * max(0, len(tbl.headers) - len(row))
                row_line = "| " + " | ".join(c.strip() for c in padded[:len(tbl.headers)]) + " |"
                lines.append(row_line)

            lines.append("")  # 표 블록 명시적 종결

            if tbl.caption:
                lines.append(f"*({tbl.caption.strip()})*")
                lines.append("")

        # 섹션 내 이미지 조립
        for img in sec.images:
            lines.append(f"![{img.alt.strip()}]({img.url.strip()})")
            caption_text = img.caption.strip() if img.caption else f"도표: {img.alt.strip()}"
            lines.append(f"*({caption_text})*")
            lines.append("")

    # 3. 5장 데이터 출처 조립
    lines.append("## 5. 데이터 출처")
    if report.sources:
        for src in report.sources:
            s_clean = src.strip()
            if s_clean.startswith("-"):
                lines.append(s_clean)
            else:
                lines.append(f"- {s_clean}")
    else:
        lines.append("- WikiDB 등록 문헌 심층 합성")
    lines.append("")

    # 4. 최하단 GFM 각주 조립
    if report.footnotes:
        lines.append("---")
        lines.append("")
        lines.append("### 📌 각주 (Footnotes)")
        lines.append("")
        for fn in sorted(report.footnotes, key=lambda x: x.index):
            lines.append(f"[^{fn.index}]: **{fn.term.strip()}**: {fn.definition.strip()}")
        lines.append("")

    return "\n".join(lines).strip() + "\n"


def split_report_sections(markdown_text: str) -> dict[str, str]:
    """5대 목차 마크다운 보고서를 header, 1~5 섹션, footnotes 슬롯으로 결정론적 분해한다."""
    text = markdown_text or ""
    # 최하단 각주 영역 분리 (--- 이후 ### 📌 각주 또는 첫 [^1]: 정의 블록)
    footnotes_part = ""
    body_part = text
    fn_match = re.search(
        r"(?:\n---\s*\n+)?(?:###\s*📌\s*각주[^\n]*\n+|\n(?=\[\^\d+\]:))",
        text,
    )
    if fn_match:
        body_part = text[: fn_match.start()].rstrip()
        footnotes_part = text[fn_match.start() :].strip()

    sec_matches = list(re.finditer(r"(?m)^##\s+([1-5])\.\s+[^\n]+", body_part))
    if not sec_matches:
        return {"header": body_part.strip(), "footnotes": footnotes_part}

    slots: dict[str, str] = {"header": body_part[: sec_matches[0].start()].rstrip()}
    for idx, m in enumerate(sec_matches):
        sec_num = m.group(1)
        start = m.start()
        end = sec_matches[idx + 1].start() if idx + 1 < len(sec_matches) else len(body_part)
        slots[sec_num] = body_part[start:end].strip()

    if footnotes_part:
        slots["footnotes"] = footnotes_part
    return slots


def apply_section_patches(original_md: str, patch: SectionPatchResponse) -> str:
    """패치 대상 섹션만 정밀 치환하고 미수정 섹션·이미지·출처·각주를 100% 원형 보존해 재조립한다."""
    slots = split_report_sections(original_md)
    if not patch.patched_sections:
        return original_md

    # 필수 5대 섹션 중 패치 대상이 원문에 존재할 때만 외과적 치환 수행
    for item in patch.patched_sections:
        sec_key = str(item.section_number)
        patched_body = (item.content or "").strip()
        if not patched_body:
            continue
        # 패치 본문에 ## N. 헤더가 누락되었으면 기존 섹션의 첫 헤더 행을 보존해 부착
        if not re.match(rf"^##\s+{item.section_number}\.", patched_body):
            orig_sec = slots.get(sec_key, "")
            first_line = orig_sec.splitlines()[0] if orig_sec else f"## {item.section_number}."
            patched_body = f"{first_line}\n\n{patched_body}"
        slots[sec_key] = patched_body

    # 신규 출처 링크가 있으면 5장 말미에 중복 없이 병합
    if patch.new_sources and "5" in slots:
        sec5 = slots["5"]
        additions = []
        for src in patch.new_sources:
            s_clean = src.strip()
            if not s_clean:
                continue
            bullet = s_clean if s_clean.startswith("-") else f"- {s_clean}"
            if bullet not in sec5:
                additions.append(bullet)
        if additions:
            slots["5"] = sec5.rstrip() + "\n" + "\n".join(additions)

    # 신규 각주가 있으면 각주 영역 말미에 중복 없이 병합
    if patch.new_footnotes:
        existing_fn = slots.get("footnotes", "")
        fn_lines = []
        for fn in patch.new_footnotes:
            marker = f"[^{fn.index}]:"
            if marker not in existing_fn:
                fn_lines.append(f"[^{fn.index}]: **{fn.term.strip()}**: {fn.definition.strip()}")
        if fn_lines:
            if existing_fn:
                slots["footnotes"] = existing_fn.rstrip() + "\n" + "\n".join(fn_lines)
            else:
                slots["footnotes"] = "---\n\n### 📌 각주 (Footnotes)\n\n" + "\n".join(fn_lines)

    ordered_parts: list[str] = []
    if slots.get("header"):
        ordered_parts.append(slots["header"])
    for n in ("1", "2", "3", "4", "5"):
        if slots.get(n):
            ordered_parts.append(slots[n])
    if slots.get("footnotes"):
        ordered_parts.append(slots["footnotes"])

    return "\n\n".join(ordered_parts).strip() + "\n"
