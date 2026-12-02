"""app.utils 모듈에 대한 단위 테스트."""

import pytest
from pathlib import Path
from unittest.mock import patch, MagicMock
from app.utils import (
    get_pdf_page_count,
    generate_standard_metadata_header,
    generate_toc_and_anchors,
    validate_red_flags,
    run_kordoc_lint,
    safe_remove_file,
    safe_remove_dir,
    clean_markdown_typography,
)

def test_get_pdf_page_count(tmp_path: Path):
    """PDF 바이너리에서 페이지 수를 올바르게 파싱하는지 검증한다."""
    # 1. /Count 정규식 매칭
    pdf_file = tmp_path / "test1.pdf"
    pdf_file.write_bytes(b"%PDF-1.4\n/Type /Pages /Count 42 /Kids []\n%%EOF")
    assert get_pdf_page_count(pdf_file) == 42

    # 2. /Page 개수 카운팅
    pdf_file2 = tmp_path / "test2.pdf"
    pdf_file2.write_bytes(b"%PDF-1.4\n/Type /Page \n/Type /Page \n/Type /Page \n%%EOF")
    assert get_pdf_page_count(pdf_file2) == 3

    # 3. 비 PDF 파일
    txt_file = tmp_path / "test.txt"
    txt_file.write_text("일반 텍스트", encoding="utf-8")
    assert get_pdf_page_count(txt_file) == 1


def test_generate_standard_metadata_header():
    """스킬 Phase 5 표준 메타데이터 헤더가 올바르게 생성되는지 검증한다."""
    header = generate_standard_metadata_header(
        title="반도체 산업 전망",
        original_filename="semiconductor.pdf",
        file_hash="sha256_abcdef123456",
        ext=".pdf",
        publisher="LS증권",
        date_str="2026년 06월 02일",
        category="산업 분석 보고서",
        entity_tags="#반도체 #HBM #AI",
        page_info="전체 120페이지 완본"
    )

    assert "# 반도체 산업 전망" in header
    assert "**원본 파일명**: `semiconductor.pdf`" in header
    assert "**발행기관**: LS증권" in header
    assert "**발행일자**: 2026년 06월 02일" in header
    assert "**핵심 엔티티**: #반도체 #HBM #AI" in header
    assert "**원본형식**: `PDF (전체 120페이지 완본)`" in header
    assert "**무결성 해시 (SHA-256)**: `sha256_abcdef123456`" in header
    assert "**데이터 보존 원칙**: 100% 무삭제 완본 (Full-Text Ingestion)" in header
    assert "---\n\n" in header


def test_generate_toc_and_anchors():
    """헤딩 구조로부터 전체 목차(TOC)와 앵커 링크가 올바르게 삽입되는지 검증한다."""
    md = (
        "# 문서 제목\n\n"
        "> - **메타데이터**: 내용\n\n"
        "---\n\n"
        "## I. 산업 동향\n"
        "내용입니다.\n\n"
        "### 1. HBM 시장 전망\n"
        "상세 내용입니다.\n\n"
        "## II. 밸류체인 분석\n"
        "결론입니다.\n"
    )

    toc_md = generate_toc_and_anchors(md)
    assert "## 📑 전체 목차 (Table of Contents)" in toc_md
    assert "- [I. 산업 동향](#i-산업-동향)" in toc_md
    assert "  - [1. HBM 시장 전망](#1-hbm-시장-전망)" in toc_md
    assert "- [II. 밸류체인 분석](#ii-밸류체인-분석)" in toc_md


def test_validate_red_flags():
    """스킬 Red Flags 표현 및 결함을 정확히 탐지하는지 검증한다."""
    # 1. 생략 표현이 포함된 불완전 마크다운
    bad_md = (
        "# 제목\n\n"
        "주요 내용 요약입니다...\n"
        "세부 지표는 등... 외 생략함.\n"
    )
    flags = validate_red_flags(bad_md)
    assert any("생략 표현" in f for f in flags)
    assert any("표준 메타데이터 누락" in f for f in flags)

    # 2. 이미지는 있는데 수치 표가 없는 Dual-Mode 위반 (통계 차트 캡션 포함)
    bad_dual_md = (
        "# 제목\n\n"
        "> - **원본 파일명**: `test.pdf`\n"
        "> - **발행기관**: 기관\n"
        "> - **무결성 해시 (SHA-256)**: `hash`\n"
        "> - **데이터 보존 원칙**: 완본\n\n"
        "![차트](/api/assets/doc/chart.png)\n"
        "*(자료: 기관, 단위: 억원)*\n"
    )
    flags2 = validate_red_flags(bad_dual_md)
    assert any("Dual-Mode" in f for f in flags2)

    # 3. 완벽한 마크다운 (콜론 정렬 표 구분선 지원 검증)
    good_md = (
        "# 제목\n\n"
        "> - **원본 파일명**: `test.pdf`\n"
        "> - **발행기관**: 기관\n"
        "> - **무결성 해시 (SHA-256)**: `hash`\n"
        "> - **데이터 보존 원칙**: 완본\n\n"
        "![차트](/api/assets/doc/chart.png)\n\n"
        "| 연도 | 지표 |\n|:---|---:|\n| 2026 | 100 |\n"
    )
    flags3 = validate_red_flags(good_md)
    assert len(flags3) == 0


def test_run_kordoc_lint():
    """kordoc lint 실행기 래퍼가 subprocess 호출 결과를 올바르게 처리하는지 검증한다."""
    mock_res = MagicMock()
    mock_res.returncode = 0
    mock_res.stdout = "Lint OK"

    with patch("subprocess.run", return_value=mock_res):
        passed, out = run_kordoc_lint(Path("dummy.md"))
        assert passed is True
        assert out == "Lint OK"


def test_safe_remove_file_and_dir(tmp_path: Path):
    """안전 파일 및 디렉터리 삭제 유틸리티 동작 검증."""
    test_file = tmp_path / "test.txt"
    test_file.write_text("sample", encoding="utf-8")
    assert test_file.exists()
    assert safe_remove_file(test_file) is True
    assert not test_file.exists()

    # 이미 존재하지 않는 파일 삭제 시도 시에도 True 반환
    assert safe_remove_file(test_file) is True

    test_dir = tmp_path / "sub_dir"
    test_dir.mkdir()
    (test_dir / "child.txt").write_text("child", encoding="utf-8")
    assert test_dir.exists()
    assert safe_remove_dir(test_dir) is True
    assert not test_dir.exists()

    # 이미 존재하지 않는 디렉터리 삭제 시도 시에도 True 반환
    assert safe_remove_dir(test_dir) is True


def test_run_kordoc_lint_prefers_local_cli():
    """kordoc CLI가 시스템에 존재하는 경우 npx 대신 직접 kordoc 명령을 shell=False 리스트 인자로 우선 실행하는지 검증한다."""
    mock_res = MagicMock()
    mock_res.returncode = 0
    mock_res.stdout = "OK"

    with patch("shutil.which", return_value="/usr/local/bin/kordoc"):
        with patch("subprocess.run", return_value=mock_res) as mock_run:
            passed, _ = run_kordoc_lint(Path("dummy.md"))
            assert passed is True
            cmd_args = mock_run.call_args[0][0]
            assert isinstance(cmd_args, list)
            assert cmd_args[0] == "/usr/local/bin/kordoc"
            assert cmd_args[1] == "lint"
            assert mock_run.call_args[1].get("shell") is False


def test_clean_markdown_typography_hierarchical_bullets():
    """불릿 기호 체계(□ -> ○ -> -) 및 계층형 들여쓰기(0칸 -> 2칸 -> 4칸) 정규화 검증."""
    raw_md = (
        "## 1. 개요\n\n"
        "□ 대항목 1\n"
        "- ○ 중항목 1-1\n"
        "- - 소항목 1-1-1\n"
        "- 소항목 1-1-2\n"
        "○ 중항목 1-2\n"
        "■ 대항목 2\n"
        "- 소항목 2-1\n"
    )
    cleaned = clean_markdown_typography(raw_md)
    lines = [line.rstrip() for line in cleaned.splitlines()]

    assert "□ 대항목 1" in lines
    assert "  ○ 중항목 1-1" in lines
    assert "    - 소항목 1-1-1" in lines
    assert "    - 소항목 1-1-2" in lines
    assert "  ○ 중항목 1-2" in lines
    assert "□ 대항목 2" in lines
    assert "  - 소항목 2-1" in lines


def test_validate_red_flags_no_dual_mode_false_positive_for_diagram():
    """개념도 이미지만 있고 수치 표가 없어도 Dual-Mode 위반 오탐이 없어야 한다."""
    from app.utils import validate_red_flags
    md = """# 시스템 아키텍처
> - **원본 파일명**: `arch.pdf`
> - **발행기관**: 기술팀
> - **발행일자**: 2026년 01월 01일
> - **문서분류**: 기술 문서
> - **핵심 엔티티**: #시스템
> - **원본형식**: `PDF (100% 무삭제 전수 인제스트)`
> - **인제스트 일시**: `2026-01-01 00:00:00 UTC`
> - **무결성 해시 (SHA-256)**: `abcdef1234567890abcdef1234567890abcdef1234567890abcdef1234567890`
> - **데이터 보존 원칙**: 100% 무삭제 완본 (Full-Text Ingestion)
---
## 개요
![시스템 아키텍처](/api/assets/arch_doc/arch_diagram.png)
*(자료: 기술팀, 시스템 전체 흐름도 개념도)*
"""
    flags = validate_red_flags(md, check_metadata=True)
    dual_flags = [f for f in flags if "Dual-Mode" in f]
    assert len(dual_flags) == 0, f"개념도에서 Dual-Mode 오탐 발생: {dual_flags}"


def test_validate_red_flags_dual_mode_triggers_for_stat_chart():
    """수치 단위 캡션이 있는 통계 차트 + 표 없음 → Dual-Mode 위반이어야 한다."""
    from app.utils import validate_red_flags
    md = """# 시장 분석
> - **원본 파일명**: `market.pdf`
> - **발행기관**: 리서치팀
> - **발행일자**: 2026년 01월 01일
> - **문서분류**: 리서치 보고서 / 기술 문서
> - **핵심 엔티티**: #시장
> - **원본형식**: `PDF (100% 무삭제 전수 인제스트)`
> - **인제스트 일시**: `2026-01-01 00:00:00 UTC`
> - **무결성 해시 (SHA-256)**: `abcdef1234567890abcdef1234567890abcdef1234567890abcdef1234567890`
> - **데이터 보존 원칙**: 100% 무삭제 완본 (Full-Text Ingestion)
---
## 시장 규모
![성장 차트](/api/assets/market_doc/growth_chart.png)
*(자료: 리서치팀, 단위: 억원, CAGR 15%)*
"""
    flags = validate_red_flags(md, check_metadata=True)
    dual_flags = [f for f in flags if "Dual-Mode" in f]
    assert len(dual_flags) > 0, "통계 차트 + 표 없음에서 Dual-Mode 위반이 감지되어야 합니다"


def test_is_valid_content_image_grayscale_safety(tmp_path: Path):
    """그레이스케일(n=1, n=2) 이미지 검사 시 채널 인덱스 에러 없이 안전하게 처리되는지 검증한다."""
    import os
    import pymupdf
    from app.utils import is_valid_content_image

    # 1. 500x500 그레이스케일(n=1) 이미지 생성 (area = 250,000 >= 200,000 트리거)
    samples = os.urandom(500 * 500)
    gray_pix = pymupdf.Pixmap(pymupdf.csGRAY, 500, 500, samples, 0)
    assert gray_pix.n == 1
    img_path = tmp_path / "gray_test.png"
    gray_pix.save(str(img_path))

    # 채널 1(Gray) 처리 시 samples 인덱스 접근 오류 없이 정상 평가되어야 함
    result = is_valid_content_image(img_path, has_caption=True)
    assert result is True

    # 2. 500x500 그레이스케일+알파(n=2) 이미지 생성
    samples_ga = os.urandom(500 * 500 * 2)
    gray_alpha_pix = pymupdf.Pixmap(pymupdf.csGRAY, 500, 500, samples_ga, 1)
    assert gray_alpha_pix.n == 2
    img_ga_path = tmp_path / "gray_alpha_test.png"
    gray_alpha_pix.save(str(img_ga_path))

    # 채널 2(GA) 처리 시 samples 인덱스 접근 오류 없이 정상 평가되어야 함
    result_ga = is_valid_content_image(img_ga_path, has_caption=True)
    assert result_ga is True


