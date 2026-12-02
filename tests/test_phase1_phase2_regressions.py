"""Phase 1~2 보안·기능·동시성·동적 모델 탐색 핵심 회귀 테스트 스위트."""

import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, DEFAULT_GEMINI_MODELS, DEFAULT_EMBEDDING_MODEL
from app.gemini_client import (
    discover_available_models,
    resolve_gemini_models,
    reset_model_discovery_cache,
)
from app.gdrive_storage import GDriveStorageManager
from app.html_doc_exporter import HtmlDocExporter
from app.kordoc_engine import KordocEngine
from app.kordoc_wiki_agent import KordocWikiAgent
from app.manifest import ManifestManager, DocumentEntry
from app.server import create_app
from app.task_manager import TaskManager, TaskStatus
from app.topic_generator import TopicReportGenerator
from app.topic_search import search_relevant_sections, EmbeddingCacheManager
from app.utils import build_kordoc_command, clean_markdown_typography, heal_markdown_table_boundaries


def _make_isolated_settings(tmp_path: Path, storage_mode: str = "local") -> Settings:
    """임시 디렉터리 기반 격리 Settings 인스턴스를 생성한다."""
    s = Settings(
        base_dir=tmp_path,
        source_dir=tmp_path / "Source",
        wiki_db_dir=tmp_path / "WikiDB",
        docs_dir=tmp_path / "WikiDB" / "docs",
        assets_dir=tmp_path / "WikiDB" / "assets",
        reports_dir=tmp_path / "WikiDB" / "reports",
        manifest_path=tmp_path / "WikiDB" / "manifest.json",
        storage_mode=storage_mode,
    )
    s.ensure_directories()
    return s


# ---------------------------------------------------------------------------
# 1. Path Traversal 차단 검증 (server, gdrive_storage, html_doc_exporter, kordoc)
# ---------------------------------------------------------------------------
def test_delete_document_blocks_path_traversal(tmp_path: Path):
    """DELETE /api/documents에서 경로 순회 문자열이 상위 디렉터리(WikiDB)를 삭제하지 못하도록 차단한다."""
    settings = _make_isolated_settings(tmp_path)
    sentinel_file = settings.wiki_db_dir / "keep_me.txt"
    sentinel_file.write_text("safe", encoding="utf-8")

    app = create_app(settings=settings, manifest_mgr=ManifestManager(settings.manifest_path))
    client = TestClient(app)

    for payload in ("..%2F..", "%2e%2e", "REPORT_..%2F..", "bad..id", "REPORT_bad..id"):
        res = client.delete(f"/api/documents/{payload}")
        assert res.status_code in (400, 403, 404, 405)
    # 단일 세그먼트 경로 이탈 문자열은 핸들러에서 명시적으로 400으로 거부해야 함
    res_direct = client.delete("/api/documents/bad..id")
    assert res_direct.status_code == 400
    assert sentinel_file.exists()
    assert settings.wiki_db_dir.exists()


def test_serve_asset_and_gdrive_block_path_traversal(tmp_path: Path):
    """에셋 서빙 및 GDriveStorageManager.ensure_asset_file이 doc_id 경로 이탈을 차단한다."""
    settings = _make_isolated_settings(tmp_path)
    secret_file = tmp_path / ".env"
    secret_file.write_text("SECRET=1234", encoding="utf-8")

    storage = GDriveStorageManager(settings=settings)
    assert storage.ensure_asset_file("../..", ".env", assets_dir=settings.assets_dir) is None
    assert storage.ensure_asset_file("..%2F..", ".env", assets_dir=settings.assets_dir) is None

    app = create_app(settings=settings, manifest_mgr=ManifestManager(settings.manifest_path), gdrive_storage=storage)
    client = TestClient(app)
    res = client.get("/api/assets/%2e%2e%2f%2e%2e/.env")
    assert res.status_code in (400, 403, 404)


def test_html_doc_exporter_blocks_path_traversal_and_xss(tmp_path: Path):
    """HtmlDocExporter가 Base64 임베딩 경로 순회 및 HTML/제목 XSS를 모두 차단한다."""
    assets_dir = tmp_path / "WikiDB" / "assets"
    assets_dir.mkdir(parents=True)
    secret_file = tmp_path / "secret.txt"
    secret_file.write_text("TOP_SECRET_KEY", encoding="utf-8")

    exporter = HtmlDocExporter(assets_dir=assets_dir)
    assert exporter.find_local_image_file("..%2F..", "secret.txt") is None

    malicious_md = (
        "# 테스트\n\n"
        "<script>alert(1)</script>\n"
        "<img src=x onerror=\"alert(2)\">\n"
        "![leak](/api/assets/..%2F../secret.txt)\n"
        "[click](javascript:alert(3))\n"
    )
    exported = exporter.export_html(malicious_md, title="</title><script>alert(9)</script>", embed_images=True)
    assert "<script>alert(1)</script>" not in exported
    assert "onerror=" not in exported
    assert "TOP_SECRET_KEY" not in exported
    assert "&lt;/title&gt;&lt;script&gt;alert(9)&lt;/script&gt;" in exported


def test_kordoc_agents_block_image_copy_path_traversal(tmp_path: Path):
    """KordocWikiAgent와 KordocEngine이 마크다운 내 상대경로 탈출 비밀 파일 복사를 차단한다."""
    secret_file = tmp_path / ".env"
    secret_file.write_text("GEMINI_API_KEY=supersecret" * 200, encoding="utf-8")

    source_dir = tmp_path / "Source"
    docs_dir = tmp_path / "WikiDB" / "docs"
    assets_dir = tmp_path / "WikiDB" / "assets"
    source_dir.mkdir(parents=True)
    docs_dir.mkdir(parents=True)
    assets_dir.mkdir(parents=True)

    raw_md = "![secret](../.env)\n![secret2](/etc/passwd)\n"

    wiki_agent = KordocWikiAgent(docs_dir=docs_dir, assets_dir=assets_dir)
    doc_asset_1 = assets_dir / "doc_pt_1"
    doc_asset_1.mkdir()
    _, imgs1 = wiki_agent._extract_and_inline_images(raw_md, "doc_pt_1", doc_asset_1, [source_dir])
    assert imgs1 == []
    assert not (doc_asset_1 / ".env").exists()

    engine = KordocEngine(docs_dir=docs_dir, assets_dir=assets_dir)
    doc_asset_2 = assets_dir / "doc_pt_2"
    doc_asset_2.mkdir()
    _, imgs2 = engine._process_and_inline_images(raw_md, "doc_pt_2", doc_asset_2, [source_dir])
    assert imgs2 == []
    assert not (doc_asset_2 / ".env").exists()


# ---------------------------------------------------------------------------
# 2. 크로스플랫폼 kordoc CLI (shell=False) 검증
# ---------------------------------------------------------------------------
def test_build_kordoc_command_returns_safe_arg_list():
    """build_kordoc_command가 cmd /c 없이 OS 독립적인 리스트 인자를 반환한다."""
    with patch("shutil.which", side_effect=lambda name: "/usr/bin/kordoc" if name == "kordoc" else None):
        cmd = build_kordoc_command(["lint", "/tmp/test.md"])
        assert cmd == ["/usr/bin/kordoc", "lint", "/tmp/test.md"]

    with patch("shutil.which", side_effect=lambda name: "/usr/bin/npx" if name == "npx" else None):
        cmd = build_kordoc_command(["/tmp/doc.pdf", "-o", "/tmp/out.md"])
        assert cmd == ["/usr/bin/npx", "-y", "kordoc@^4", "/tmp/doc.pdf", "-o", "/tmp/out.md"]


# ---------------------------------------------------------------------------
# 3. /refine 응답 본문 포함 및 X-Frame-Options SAMEORIGIN 검증
# ---------------------------------------------------------------------------
def test_refine_endpoint_returns_content_and_export_allows_sameorigin(tmp_path: Path):
    """POST /refine 응답에 content/markdown이 포함되고, /export/html만 X-Frame-Options SAMEORIGIN을 반환한다."""
    settings = _make_isolated_settings(tmp_path)
    report_path = settings.reports_dir / "REPORT_AI_1001.md"
    report_md = (
        "# AI 반도체 분석 보고서\n\n"
        "> - **주제어**: AI 반도체\n\n"
        "## 1. 핵심 요약\n요약 본문\n"
        "## 2. 기술 개요\n기술 본문\n"
        "## 3. 시장 및 산업 동향\n시장 본문\n"
        "## 4. 주요 업체 및 기술 동향\n업체 본문\n"
        "## 5. 결론 및 전략적 시사점\n결론 본문\n"
    )
    report_path.write_text(report_md, encoding="utf-8")

    app = create_app(settings=settings, manifest_mgr=ManifestManager(settings.manifest_path))
    client = TestClient(app)

    # 일반 API는 DENY, /export/html은 SAMEORIGIN
    res_docs = client.get("/api/documents")
    assert res_docs.headers.get("x-frame-options") == "DENY"

    res_html = client.get("/api/topic/reports/REPORT_AI_1001/export/html?print_mode=true")
    assert res_html.status_code == 200
    assert res_html.headers.get("x-frame-options") == "SAMEORIGIN"

    # /refine 응답에 content 및 markdown 포함 확인
    with patch.object(TopicReportGenerator, "refine_report_with_loop", return_value={"id": "REPORT_AI_1001", "markdown": report_md}):
        res_ref = client.post(
            "/api/topic/reports/REPORT_AI_1001/refine",
            json={"feedback": {"defects": []}},
        )
        assert res_ref.status_code == 200
        body = res_ref.json()
        assert "content" in body and "# AI 반도체 분석 보고서" in body["content"]
        assert body["markdown"] == body["content"]


# ---------------------------------------------------------------------------
# 4. TaskManager TypeError 단일 실행 검증
# ---------------------------------------------------------------------------
def test_task_manager_does_not_rerun_on_internal_type_error():
    """대상 함수 내부에서 TypeError가 발생해도 TaskManager가 함수를 두 번 실행하지 않는다."""
    tm = TaskManager(max_workers=2)
    call_count = [0]

    def faulty_job():
        call_count[0] += 1
        raise TypeError("내부 타입 에러")

    task_id = tm.create_task("faulty")
    tm.submit_task(task_id, faulty_job)

    for _ in range(30):
        t = tm.get_task(task_id)
        if t and t.status in (TaskStatus.COMPLETED, TaskStatus.FAILED):
            break
        time.sleep(0.02)

    final_task = tm.get_task(task_id)
    assert final_task is not None
    assert final_task.status == TaskStatus.FAILED
    assert call_count[0] == 1


# ---------------------------------------------------------------------------
# 5. TopicReportGenerator: 부분문자열 오삭제 차단, GET mtime 무변경, best_result 복원
# ---------------------------------------------------------------------------
def test_topic_generator_safe_delete_get_mtime_and_best_restore(tmp_path: Path):
    """부분문자열 오삭제 차단, GET 시 mtime 보존, 반추 루프 최고 점수 디스크 복원을 검증한다."""
    reports_dir = tmp_path / "WikiDB" / "reports"
    reports_dir.mkdir(parents=True)
    rep_file = reports_dir / "REPORT_CHIP_12345.md"
    rep_file.write_text("# 칩렛 보고서\n\n> - **주제어**: 칩렛\n\n본문 내용", encoding="utf-8")

    gen = TopicReportGenerator(reports_dir=reports_dir, api_key="dummy")

    # 부분문자열("REPORT")로 삭제 시 무관한 보고서가 삭제되지 않아야 함
    assert gen.delete_report("REPORT") is False
    assert rep_file.exists()

    # GET 상세 조회 시 디스크 mtime이 변동되지 않아야 함
    mtime_before = rep_file.stat().st_mtime_ns
    detail = gen.get_report_detail("REPORT_CHIP_12345")
    assert detail is not None
    assert rep_file.stat().st_mtime_ns == mtime_before

    # refine_report_with_loop: 1회차 92점 -> 2회차 75점 하락 시 1회차 본문이 디스크에 복원되어야 함
    responses = [
        {
            "id": "REPORT_CHIP_12345",
            "title": "칩렛 보고서",
            "topic": "칩렛",
            "markdown": "# 1회차 고품질 버전",
            "file_name": rep_file.name,
            "file_path": str(rep_file),
            "file_size": 20,
            "modified_time": time.time(),
            "is_synthesized": True,
        },
        {
            "id": "REPORT_CHIP_12345",
            "title": "칩렛 보고서",
            "topic": "칩렛",
            "markdown": "# 2회차 하락 버전",
            "file_name": rep_file.name,
            "file_path": str(rep_file),
            "file_size": 20,
            "modified_time": time.time(),
            "is_synthesized": True,
        },
    ]
    idx = [0]

    def fake_refine(report_id, feedback, docs_dir=None):
        res = responses[idx[0]]
        idx[0] += 1
        rep_file.write_text(res["markdown"], encoding="utf-8")
        return res

    mock_reviewer = MagicMock()
    mock_reviewer.review_report.side_effect = [
        {
            "quality_score": 92,
            "defects": ["소규모 결함"],
            "checklist": {"factuality_valid": True, "causality_valid": True},
            "actionable_suggestions": [],
        },
        {
            "quality_score": 75,
            "defects": ["품질 저하"],
            "checklist": {"factuality_valid": True, "causality_valid": True},
            "actionable_suggestions": [],
        },
    ]

    with patch.object(gen, "refine_report", side_effect=fake_refine), patch.object(gen, "_sync_report_to_remote"):
        final = gen.refine_report_with_loop("REPORT_CHIP_12345", {}, reviewer=mock_reviewer, max_iterations=2, target_score=95)
        assert final["markdown"] == "# 1회차 고품질 버전"
        assert rep_file.read_text(encoding="utf-8") == "# 1회차 고품질 버전"


# ---------------------------------------------------------------------------
# 6. search_relevant_sections mtime 반환 & 비-PNG 이미지 보존 & 마크다운 보존
# ---------------------------------------------------------------------------
def test_search_returns_mtime_and_preserves_non_png_and_numbered_lists(tmp_path: Path):
    """search_relevant_sections mtime 반환, 비-PNG 이미지 링크 보존, 일반 번호 목록/인라인 # 보존을 검증한다."""
    docs_dir = tmp_path / "docs"
    assets_dir = tmp_path / "assets"
    docs_dir.mkdir()
    assets_dir.mkdir()

    doc_file = docs_dir / "ai_chip_doc.md"
    doc_file.write_text("# AI 반도체 동향\n\n## 1. 개요\nAI 반도체 시장이 급성장하고 있습니다.\n", encoding="utf-8")
    matched = search_relevant_sections("AI 반도체", docs_dir, top_k=3)
    assert len(matched) == 1
    assert matched[0]["mtime"] > 0

    # 비-PNG(.jpg, .webp) 유효 이미지 링크가 삭제되지 않아야 함
    doc_asset = assets_dir / "doc_img_1"
    doc_asset.mkdir()
    (doc_asset / "chart_01.jpg").write_bytes(b"fakejpg")
    (doc_asset / "diagram_02.webp").write_bytes(b"fakewebp")
    agent = KordocWikiAgent(docs_dir=docs_dir, assets_dir=assets_dir)
    md_in = "본문\n\n![차트](/api/assets/doc_img_1/chart_01.jpg)\n\n![다이어그램](/api/assets/doc_img_1/diagram_02.webp)\n"
    fixed = agent._validate_and_fix_image_links(md_in, "doc_img_1", doc_asset)
    assert "chart_01.jpg" in fixed
    assert "diagram_02.webp" in fixed

    # 인라인 C# 및 일반 번호 목록(1) 추진 배경) 보존 확인
    assert "C# 개발자" in heal_markdown_table_boundaries("본문에서 C# 개발자 수요가 증가함.")
    cleaned_list = clean_markdown_typography("## 계획\n\n1) 추진 배경\n2) 세부 전략\n")
    assert "1) 추진 배경" in cleaned_list
    assert "2) 세부 전략" in cleaned_list


# ---------------------------------------------------------------------------
# 7. 3계층 하이브리드 동적 Gemini 모델 탐색 & 임베딩 캐시 네임스페이스 검증
# ---------------------------------------------------------------------------
def test_dynamic_gemini_model_discovery_policy_cache_and_fallback(monkeypatch, tmp_path: Path):
    """3계층 동적 모델 탐색 정책 필터링, TTL 캐시, 실패 폴백, 환경변수 오버라이드 및 임베딩 캐시 격리를 검증한다."""
    reset_model_discovery_cache()

    fake_models = [
        SimpleNamespace(name="models/gemini-3.8-flash", supported_actions=["generateContent"]),
        SimpleNamespace(name="models/gemini-3.8-flash-tts", supported_actions=["generateContent"]),
        SimpleNamespace(name="models/gemini-3.1-flash-image", supported_actions=["generateContent"]),
        SimpleNamespace(name="models/gemini-3.6-flash", supported_actions=["generateContent"]),
        SimpleNamespace(name="models/gemini-2.5-flash", supported_actions=["generateContent"]),
        SimpleNamespace(name="models/gemini-2.5-flash-lite", supported_actions=["generateContent"]),
        SimpleNamespace(name="models/gemini-2.5-pro", supported_actions=["generateContent"]),
        SimpleNamespace(name="models/gemini-1.5-flash", supported_actions=["generateContent"]),
        SimpleNamespace(name="models/gemini-embedding-001", supported_actions=["embedContent"]),
    ]

    mock_client = MagicMock()
    mock_client.models.list.return_value = fake_models

    # 1) 정책 필터링 & 버전 내림차순 정렬 (Pro/TTS/Image/1.5/Embedding 제외)
    discovered = discover_available_models(mock_client, allow_pro=False)
    assert discovered == ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-2.5-flash", "gemini-2.5-flash-lite"]

    # 2) 키별 TTL 캐시 적중 (2회 호출 시 models.list는 1회만 호출)
    mock_client.models.list.reset_mock()
    m1 = resolve_gemini_models("live_key_abc", client=mock_client)
    m2 = resolve_gemini_models("live_key_abc", client=mock_client)
    assert m1 == discovered
    assert m2 == discovered
    assert mock_client.models.list.call_count == 1

    # 3) models.list() 오류 시 DEFAULT_GEMINI_MODELS로 즉시 폴백
    failing_client = MagicMock()
    failing_client.models.list.side_effect = RuntimeError("network error")
    fallback = resolve_gemini_models("other_key_xyz", client=failing_client)
    assert fallback == DEFAULT_GEMINI_MODELS

    # 4) GEMINI_MODELS 환경변수 최우선 오버라이드
    monkeypatch.setenv("GEMINI_MODELS", "gemini-3.8-flash,gemini-2.5-flash")
    assert resolve_gemini_models("other_key_xyz", client=failing_client) == ["gemini-3.8-flash", "gemini-2.5-flash"]
    monkeypatch.delenv("GEMINI_MODELS", raising=False)

    # 5) 임베딩 캐시 모델별 네임스페이스 분리 검증
    cache = EmbeddingCacheManager(tmp_path / "emb_cache.json")
    cache.set("반도체", [0.1, 0.2], model_name=DEFAULT_EMBEDDING_MODEL)
    cache.set("반도체", [0.9, 0.8], model_name="gemini-embedding-2")
    assert cache.get("반도체", model_name=DEFAULT_EMBEDDING_MODEL) == [0.1, 0.2]
    assert cache.get("반도체", model_name="gemini-embedding-2") == [0.9, 0.8]
