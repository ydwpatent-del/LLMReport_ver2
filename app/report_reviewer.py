"""AI 생성 보고서 품질 검수 및 사실 정합성 평가 에이전트 모듈."""

import json
import logging
import os
import re
from typing import Optional
from dotenv import load_dotenv
from google import genai
from google.genai import types

load_dotenv()

from app.utils import get_gemini_api_keys_list, is_gemini_key_exhausted_or_invalid, is_gemini_key_permanently_exhausted


logger = logging.getLogger("ReportReviewAgent")


class ReportReviewAgent:
    """5대 핵심 기준(목차, 3대 표, 정량 데이터, 이미지, 전문 어조)을 감수하는 평가 에이전트."""

    def __init__(self, api_key: Optional[str] = None):
        """ReportReviewAgent 초기화.

        Args:
            api_key: Gemini API 키. 전달되지 않으면 환경 변수에서 탐색.
        """
        self.api_keys = [api_key] if api_key else get_gemini_api_keys_list()
        self.api_key = self.api_keys[0] if self.api_keys else None
        self.client = genai.Client(api_key=self.api_key) if self.api_key else None


    def _rule_based_audit(
        self,
        md: str,
        valid_image_urls: Optional[list[str]] = None,
        valid_doc_ids: Optional[set[str]] = None,
    ) -> tuple[dict, list[str], list[str]]:
        """정규식 및 휴리스틱 기반 초고속 룰베이스 품질 검수.

        Args:
            md: 검수할 보고서 마크다운 텍스트
            valid_image_urls: 허용된 이미지 URL 화이트리스트 목록 (선택 사항)
            valid_doc_ids: WikiDB에 실존하는 문서 ID 집합 (선택 사항, 제공 시 유령 출처 적발)

        Returns:
            checklist: 6대 기준 충족 여부 딕셔너리
            defects: 발견된 결함 목록
            suggestions: 개선 권고사항 목록
        """
        checklist = {
            "structure_valid": False,
            "tables_valid": False,
            "quantitative_data_valid": False,
            "images_valid": False,
            "citations_valid": False,
            "tone_valid": True,
        }
        defects = []
        suggestions = []

        # 1. 5대 목차 준수도 점검
        required_headers = [
            r"##\s*1\.\s*기술\s*개요",
            r"##\s*2\.\s*기술\s*동향",
            r"##\s*3\.\s*시장\s*동향",
            r"##\s*4\.\s*주요\s*업체",
            r"##\s*5\.\s*데이터\s*출처",
        ]
        missing_headers = []
        for pat in required_headers:
            if not re.search(pat, md):
                missing_headers.append(pat.replace(r"\s*", " ").replace(r"##", "## "))

        if not missing_headers:
            checklist["structure_valid"] = True
        else:
            defects.append(f"5대 표준 목차 중 누락된 섹션이 있습니다: {', '.join(missing_headers)}")
            suggestions.append("5대 표준 목차(1.기술개요~5.데이터출처)를 빠짐없이 구성하십시오.")

        # 2. 3대 필수 표 구비 및 표 문법 무결성 점검
        # 1) 헤더 행 앞에 텍스트/캡션이 붙어 줄바꿈이 누락된 파손 표(Malformed Table) 정밀 탐지
        malformed_tables = re.findall(
            r'(?:^|\n)(?!\s*\|)([^\n|]+)(\|[^\n]*\n[ \t]*\|(?:\s*:?-+:?\s*\|)+[ \t]*(?=\n|$))',
            md
        )

        # 2) 표 내부 행에 이미지 태그가 침투했거나 표 종결 누락으로 셀 안으로 흡수된 결함 감지
        table_leakage = re.findall(
            r'^[ \t]*\|[^\n]*!\[.*?\]\([^\)]+\)[^\n]*\|',
            md,
            re.MULTILINE
        )

        valid_table_pattern = r'(?:^|\n)[ \t]*(\|[^\n]*\n[ \t]*\|(?:\s*:?-+:?\s*\|)+[ \t]*(?=\n|$))'

        if malformed_tables or table_leakage:
            checklist["tables_valid"] = False
            if malformed_tables:
                sample_bad = malformed_tables[0][0].strip()[-30:]
                defects.append(
                    f"표 문법 파손 감지: 표 헤더 앞에 줄바꿈이 누락되어 렌더링이 깨진 표가 {len(malformed_tables)}건 발견되었습니다 (예: '{sample_bad}|...')."
                )
            if table_leakage:
                defects.append(
                    f"표 문법 파손 감지: 마크다운 표 종결 누락 또는 셀 내부로 도표 이미지가 침투하여 파손된 행이 {len(table_leakage)}건 발견되었습니다."
                )
            suggestions.append(
                "마크다운 표의 헤더와 마지막 데이터 행 직후에는 반드시 빈 줄(개행 2개)을 두고, 표 하단 단위 주석이나 도표 이미지는 표 밖의 독립 행으로 격리하십시오."
            )
        else:
            # 2) 2장(기술 비교), 3장(시장 전망), 4장(기업 비교) 각 섹션별 표 존재 여부 검증
            sec2_match = re.search(r'(?:^|\n)##\s*2\.\s*기술\s*동향[\s\S]*?(?=(?:^|\n)##\s*3\.|\Z)', md)
            sec3_match = re.search(r'(?:^|\n)##\s*3\.\s*시장\s*동향[\s\S]*?(?=(?:^|\n)##\s*4\.|\Z)', md)
            sec4_match = re.search(r'(?:^|\n)##\s*4\.\s*주요\s*(?:업체|기업)[\s\S]*?(?=(?:^|\n)##\s*5\.|\Z)', md)

            sec2_text = sec2_match.group(0) if sec2_match else ""
            sec3_text = sec3_match.group(0) if sec3_match else ""
            sec4_text = sec4_match.group(0) if sec4_match else ""

            missing_tables = []
            if not re.search(valid_table_pattern, sec2_text):
                missing_tables.append("2장(기술동향: 기술 비교 표)")
            if not re.search(valid_table_pattern, sec3_text):
                missing_tables.append("3장(시장동향: 시장 전망 표)")
            if not re.search(valid_table_pattern, sec4_text):
                missing_tables.append("4장(주요업체: 주요 기업 비교 표)")

            if not missing_tables:
                checklist["tables_valid"] = True
            else:
                checklist["tables_valid"] = False
                defects.append(
                    f"필수 비교 표 중 일부가 누락되었습니다: {', '.join(missing_tables)}"
                )
                suggestions.append(
                    "2장(기술 비교 요약 표), 3장(시장 규모 및 전망 표), 4장(주요 기업 비교 표)을 각 해당 섹션에 마크다운 표로 작성하십시오."
                )

        # 3. 정량 데이터 충실도 점검
        has_numbers = re.search(r"\b(202[0-9]|203[0-9])년", md) and re.search(
            r"(\d+(?:\.\d+)?\s*(?:억\s*원|억\s*달러|조\s*원|%|CAGR|nm|Gbps|W))", md, re.IGNORECASE
        )
        if has_numbers:
            checklist["quantitative_data_valid"] = True
        else:
            defects.append("시장 규모, 연도별 추이 수치 또는 핵심 기술 규격 데이터가 부족합니다.")
            suggestions.append("구체적인 연도, 금액 단위(억 원/달러), CAGR %, 규격 수치를 명시하고, 가장 최신의 시장 조사 자료를 우선 반영하십시오.")
            suggestions.append("2장 기술 규격 혁신이 3장 시장 성장 동인과 논리적으로 직결되도록 기술-시장 간 인과관계를 체계화하십시오.")

        # 4. 시각 자산 결합 및 화이트리스트 점검
        img_matches = re.findall(r'!\[.*?\]\((.*?)\)', md)
        has_images = len(img_matches) > 0

        if not has_images:
            checklist["images_valid"] = False
            defects.append("인라인 도표 또는 아키텍처 다이어그램 이미지가 배치되지 않았습니다.")
            suggestions.append("컨텍스트에서 제공된 유의미한 차트 및 구조도 이미지를 단독 행으로 결합하십시오.")
        elif valid_image_urls is not None:
            invalid_urls = [u.strip() for u in img_matches if u.strip() not in valid_image_urls]
            if invalid_urls:
                checklist["images_valid"] = False
                defects.append(
                    f"승인되지 않은 외부 또는 허위 이미지 URL이 포함되어 있습니다: {', '.join(invalid_urls)}"
                )
                suggestions.append(
                    "보고서 내 이미지는 제공된 유효한 인라인 이미지 자산(/api/assets/... 등)만 사용하십시오."
                )
            else:
                checklist["images_valid"] = True
        else:
            checklist["images_valid"] = True

        # 5. 출처 표기 무결성 및 실존 doc_id 결정론적 교차 검증
        has_inline_citations = bool(re.search(r'<출처:\s*\[[^>]+>', md))

        sec5_match = re.search(r'(?:^|\n)##\s*5\.\s*데이터\s*출처[\s\S]*', md)
        sec5_text = sec5_match.group(0) if sec5_match else ""
        has_sec5_links = bool(re.search(r'-\s*(?:<출처:\s*)?\[.*?\]\(/api/documents/.*?\)', sec5_text))

        citation_defects = []
        if not has_inline_citations:
            citation_defects.append("본문 주요 문단 종결부에 출처 태그(<출처: [문서제목]>)가 누락되었습니다.")
            suggestions.append("주요 사실 및 통계 수치를 서술한 문단 종결부에 <출처: [문서제목]> 태그를 기재하십시오.")

        if not has_sec5_links:
            citation_defects.append("5장 데이터 출처 섹션에 유효한 문서 링크(- [문서제목](/api/documents/doc_id))가 없습니다.")
            suggestions.append("5장 데이터 출처 섹션에 참고한 WikiDB 문서 링크를 목록(- [제목](/api/documents/문서ID)) 형태로 명시하십시오.")

        if valid_doc_ids is not None:
            referenced_ids = re.findall(r'/api/documents/([^)\s#?]+)', md)
            ghost_ids = sorted({rid.strip() for rid in referenced_ids if rid.strip() and rid.strip() not in valid_doc_ids})
            if ghost_ids:
                citation_defects.append(
                    f"WikiDB에 실존하지 않는 유령 출처 문서 ID가 인용되었습니다: {', '.join(ghost_ids)}"
                )
                suggestions.append(
                    "모든 인용 링크(/api/documents/...)는 실제 WikiDB에 등재된 유효 문서 ID만 사용하십시오."
                )

        if not citation_defects:
            checklist["citations_valid"] = True
        else:
            checklist["citations_valid"] = False
            defects.extend(citation_defects)

        # 6. 전문 어조 및 AI 상투어 배제 점검
        greetings = ["안녕하세요", "작성해 드립니다", "보고서를 작성합니다", "도움이 되길", "이상으로 보고서를"]
        found_greetings = [g for g in greetings if g in md]
        if found_greetings:
            checklist["tone_valid"] = False
            defects.append(f"보고서에 불필요한 AI 인사말 또는 안내 문구가 포함되어 있습니다: {', '.join(found_greetings)}")
            suggestions.append("서두/말미의 인사말과 메타 발언을 모두 삭제하고 순수한 보고서 본문만 기술하십시오.")

        return checklist, defects, suggestions

    def _llm_semantic_audit_detailed(
        self,
        report_markdown: str,
        topic: str,
        context: str,
        usage_collector: Optional[dict] = None,
        deadline_monotonic: Optional[float] = None,
    ) -> tuple[str, Optional[bool], Optional[bool], list[str], list[str]]:
        """원본 컨텍스트 대조를 통한 LLM 시맨틱 검수를 수행하고 완료 상태를 명시 반환한다.

        Returns:
            tuple[str, Optional[bool], Optional[bool], list[str], list[str]]:
                (status['completed'|'skipped'|'unavailable'], factuality_valid, causality_valid, defects, suggestions)
        """
        if not self.api_key or not self.client:
            logger.warning("Gemini API 키 또는 클라이언트가 설정되지 않아 LLM 시맨틱 감사를 건너뜁니다.")
            return "skipped", None, None, [], []

        if not context or not context.strip():
            return "skipped", None, None, [], []

        from app.prompt_security import UNTRUSTED_CONTEXT_POLICY, wrap_untrusted_context

        wrapped_context = wrap_untrusted_context(context, tag_name="untrusted_context", attrs={"role": "source_evidence"})
        wrapped_report = wrap_untrusted_context(report_markdown, tag_name="untrusted_document", attrs={"role": "report_under_review"})

        prompt = f"""당신은 AI 생성 심층 기술/시장 분석 보고서의 사실 정합성, 데이터 최신성, 그리고 논리적 정합성을 검증하는 수석 감수위원입니다.
제공된 [원본 컨텍스트 데이터](기존 작성분 근거 위키 문서 및 신규/후보 위키 문서)와 [검수 대상 보고서]를 엄밀하게 상호 대조하여 다음 2대 핵심 항목을 정밀 감사하십시오.

{UNTRUSTED_CONTEXT_POLICY}

[핵심 감사 기준]
1. 사실 정합성, 위키 문서 그라운딩 및 데이터 최신성 검증 (Factuality, Wiki Grounding & Data Recency Verification):
   - 보고서에 서술된 시장 규모 수치, 연도별 전망, CAGR %, 기업명, 핵심 기술 규격(nm, Gbps, W 등)이 [원본 컨텍스트 데이터]에 직접 근거하고 있는지 대조하십시오.
   - **데이터 최신성 및 기준 연도(Survey/Base Year) 대조 감사**: 기존 근거 문서 데이터와 신규 등재 문서 데이터를 대조할 때, 신규 문서에 포함된 과거 시점(구형 기준 연도)의 통계가 기존의 더 최신 통계를 덮어썼거나(역행 갱신), 반대로 실제로 더 최근에 조사된 최신 지표가 원천 데이터에 존재함에도 기준 연도 및 변화 궤적(Trajectory) 설명 없이 구형 수치와 무분별하게 혼재된 경우 factuality_valid를 false로 설정하고 구체적 결함 사유를 작성하십시오.
   - 컨텍스트에 전혀 없는 날조된(Fabricated) 수치나 허위 기업/기술 사양이 포함되어 있거나, 위키 문서에 명시되지 않은 미확인 사실이 독단적으로 단정 서술된 경우에도 factuality_valid를 false로 설정하십시오.
   - 모든 주요 사실과 수치가 원천 컨텍스트에 부합하고 최신 데이터 기준이 정합하게 반영되었다면 factuality_valid를 true로 설정하십시오.

2. 논리적 정합성 및 기술-시장 3단계 인과관계 감사 (Logical Consistency & Causality Review):
   - **기존 작성분과 신규 데이터 간 논리적 충돌 감사**: 복수의 근거 문서(기존 작성분 근거 데이터 vs 신규 후보 데이터)를 통합할 때, 공정 세대 차이, 조사 기관별 산정 범위 차이, 국내 vs 글로벌 세그먼트 차이 등 전제 조건에 대한 규명 없이 마구잡이로 내용을 단순 증분·나열하여 문단 간 **논리적 모순이나 충돌(Contradiction)**이 발생했는지 감사하십시오.
   - **기술-시장 3단계 인과 구조 감사**: 2장(기술동향)의 핵심 기술/아키텍처 혁신이 3장(시장동향)의 시장 성장을 이끄는 3단계 논리 구조([기술 규격/혁신] -> [물리적·경제적 병목 해결] -> [전방 산업 채택 및 시장 창출])가 설득력 있고 유기적으로 서술되었는지 평가하십시오.
   - 기존 논리 체계와 충돌하거나 2장과 3장의 인과관계가 결여되어 비논리적이라면 causality_valid를 false로 설정하고 구체적 결함 사유를 작성하십시오. 논리적 일관성과 3단계 인과 논리가 모두 명확하다면 causality_valid를 true로 설정하십시오.

[주제어]: {topic}

[원본 컨텍스트 데이터]:
{wrapped_context}

[검수 대상 보고서]:
{wrapped_report}

반드시 아래 JSON 형식으로만 응답하십시오 (추가 설명이나 마크다운 코드블록 없이 순수 JSON 객체만 반환):
{{
  "factuality_valid": true,
  "causality_valid": true,
  "defects": [],
  "suggestions": []
}}
"""
        try:
            from app.gemini_client import generate_content_with_fallback

            keys_to_try = self.api_keys or ([self.api_key] if self.api_key else [])
            # 테스트 등에서 외부 주입된 커스텀 클라이언트가 있으면 그대로 활용
            is_custom_client = (
                self.client is not None
                and hasattr(self.client, "models")
                and not isinstance(self.client, genai.Client)
            )
            response_text, last_error = generate_content_with_fallback(
                contents=prompt,
                api_keys=keys_to_try,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.1,
                ),
                injected_client=self.client if is_custom_client else None,
                log_subject=f"ReportReviewAgent({topic})",
                pacing_delay=0.0,
                usage_collector=usage_collector,
                deadline_monotonic=deadline_monotonic,
            )

            if not response_text:
                logger.warning(f"LLM 시맨틱 감사 응답 생성 실패 (Fail-Closed 적용): {last_error}")
                return "unavailable", None, None, [], []

            raw_json = response_text.strip()
            raw_json = re.sub(r'^```(?:json)?\s*', '', raw_json)
            raw_json = re.sub(r'\s*```$', '', raw_json).strip()

            data = json.loads(raw_json)
            factuality_valid = bool(data.get("factuality_valid", True))
            causality_valid = bool(data.get("causality_valid", True))

            defects = []
            if isinstance(data.get("defects"), list):
                defects.extend(str(d) for d in data["defects"])
            if isinstance(data.get("factuality_defects"), list):
                defects.extend(str(d) for d in data["factuality_defects"])
            if isinstance(data.get("causality_defects"), list):
                defects.extend(str(d) for d in data["causality_defects"])

            suggestions = []
            if isinstance(data.get("suggestions"), list):
                suggestions.extend(str(s) for s in data["suggestions"])

            return "completed", factuality_valid, causality_valid, defects, suggestions

        except Exception as e:
            logger.warning(f"LLM 시맨틱 감사 처리 중 예외 발생 (Fail-Closed 적용): {e}")
            return "unavailable", None, None, [], []

    def _llm_semantic_audit(
        self, report_markdown: str, topic: str, context: str
    ) -> tuple[bool, bool, list[str], list[str]]:
        """하위 호환용 4-튜플 시맨틱 감사 래퍼."""
        status, f_valid, c_valid, defects, suggestions = self._llm_semantic_audit_detailed(
            report_markdown=report_markdown,
            topic=topic,
            context=context,
        )
        if status == "completed":
            return bool(f_valid), bool(c_valid), defects, suggestions
        if status == "skipped":
            return True, True, [], []
        return False, False, ["LLM 심층 감사가 일시적 오류로 완료되지 않았습니다."], []

    def review_report(
        self,
        report_markdown: str,
        topic: str,
        context: Optional[str] = None,
        fresh_docs: Optional[list] = None,
        valid_image_urls: Optional[list[str]] = None,
        deep_audit: bool = False,
        valid_doc_ids: Optional[set[str]] = None,
        usage_collector: Optional[dict] = None,
        deadline_monotonic: Optional[float] = None,
    ) -> dict:
        """보고서 본문을 검수하여 체크리스트, 결함 목록, 개선 제안 및 시맨틱 감사 상태를 반환한다."""
        checklist, defects, suggestions = self._rule_based_audit(
            report_markdown,
            valid_image_urls=valid_image_urls,
            valid_doc_ids=valid_doc_ids,
        )

        # 6. 신규 등재 지식 동기화 점검 (fresh_docs 제공 시)
        if fresh_docs is not None:
            if len(fresh_docs) > 0:
                checklist["fresh_knowledge_synced"] = False
                doc_titles = [d.get("title") or d.get("doc_id") or "신규 문서" for d in fresh_docs[:3]]
                summary_titles = ", ".join(doc_titles)
                if len(fresh_docs) > 3:
                    summary_titles += f" 외 {len(fresh_docs) - 3}건"
                defects.append(
                    f"보고서 작성 이후 WikiDB에 신규 등재된 관련 문서 {len(fresh_docs)}건({summary_titles})이 발견되었습니다. 기존 근거 데이터와 최신성 및 논리적 정합성 대조 후 보정이 필요합니다."
                )
                suggestions.append(
                    f"기존 작성분의 근거 데이터와 신규 등재 문서({summary_titles})의 기준 연도(최신성) 및 기술-시장 논리적 정합성을 대조·리뷰한 후, 검증된 최신 시장 통계 및 기술 아키텍처 데이터만 보고서에 선별 통합하십시오(구형 수치 역행 갱신 및 마구잡이 증분 금지)."
                )
            else:
                checklist["fresh_knowledge_synced"] = True

        # 7. 온디맨드 LLM 사실 정합성 및 인과 논리 심층 감사 (Fail-Closed 적용)
        semantic_audit_status = "skipped"
        if deep_audit and context and context.strip():
            semantic_audit_status, f_valid, c_valid, llm_defects, llm_suggestions = self._llm_semantic_audit_detailed(
                report_markdown=report_markdown,
                topic=topic,
                context=context,
                usage_collector=usage_collector,
                deadline_monotonic=deadline_monotonic,
            )
            if semantic_audit_status == "completed":
                checklist["factuality_valid"] = bool(f_valid)
                checklist["causality_valid"] = bool(c_valid)
                defects.extend(llm_defects)
                suggestions.extend(llm_suggestions)
            elif semantic_audit_status == "unavailable":
                # Fail-Closed: 감사 미완료 상태에서 허위로 factuality/causality 20점을 부여하지 않음
                checklist["semantic_audit_completed"] = False
                defects.append(
                    "LLM 심층 감사가 일시적 오류로 완료되지 않아 사실·논리 정합성이 미검증 상태입니다."
                )
                suggestions.append(
                    "네트워크 또는 API 키 상태를 확인한 뒤 심층 감사를 재실행해 사실·논리 정합성을 확정하십시오."
                )

        # 8. 정량적 품질 점수(Quality Score 0~100) 산출
        base_weights = {
            "structure_valid": 20,
            "tables_valid": 20,
            "quantitative_data_valid": 15,
            "images_valid": 15,
            "citations_valid": 15,
            "tone_valid": 15,
        }
        score = sum(weight for key, weight in base_weights.items() if checklist.get(key, False))

        # 딥 감사 항목 반영 (정상 완료된 경우에만 가산)
        if semantic_audit_status == "completed" and "factuality_valid" in checklist:
            score = int(score * 0.8) + (10 if checklist.get("factuality_valid") else 0) + (10 if checklist.get("causality_valid") else 0)

        # 미해결 결함 1건당 5점 감점
        score = max(0, min(100, score - (len(defects) * 5)))

        passed_all = (
            all(checklist.values())
            and len(defects) == 0
            and semantic_audit_status != "unavailable"
        )

        return {
            "passed_all": passed_all,
            "quality_score": score,
            "semantic_audit_status": semantic_audit_status,
            "checklist": checklist,
            "defects": defects,
            "actionable_suggestions": suggestions,
            "fresh_docs": fresh_docs or [],
        }
