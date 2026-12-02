"""pytest 공통 설정 및 테스트 환경 격리 fixture."""

import pytest
from app.config import reset_settings_cache
from app.gdrive_storage import reset_gdrive_storage_cache
from app.task_manager import reset_task_manager_cache
from app.topic_router import reset_topic_router_caches
from app.gemini_client import reset_model_discovery_cache
from app.telemetry import reset_telemetry_recorder
from app.loop_control import reset_report_lock_registry


def _reset_all_caches() -> None:
    """테스트 간 상태 오염을 방지하기 위해 모든 전역 싱글톤 및 캐시를 초기화한다."""
    reset_settings_cache()
    reset_gdrive_storage_cache()
    reset_task_manager_cache()
    reset_topic_router_caches()
    reset_model_discovery_cache()
    reset_telemetry_recorder()
    reset_report_lock_registry()


@pytest.fixture(autouse=True)
def isolate_test_environment(monkeypatch):
    """테스트 실행 시 실제 인증 및 외부 Google Drive/Gemini 연동이 호출되지 않도록 완벽히 격리한다."""
    for env_key in (
        "WIKI_ACCESS_PIN",
        "GDRIVE_FOLDER_ID",
        "GDRIVE_CREDENTIALS_JSON",
        "GDRIVE_LOCAL_MIRROR_DIR",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GEMINI_API_KEY_FALLBACK",
        "GEMINI_API_KEYS",
        "GEMINI_MODELS",
        "GEMINI_EMBEDDING_MODEL",
        "TELEMETRY_LOG_PATH",
        "STRUCTURED_REPORT_GENERATION",
    ):
        monkeypatch.delenv(env_key, raising=False)
    monkeypatch.setenv("STORAGE_MODE", "local")
    monkeypatch.setenv("TELEMETRY_ENABLED", "false")
    _reset_all_caches()
    yield
    _reset_all_caches()
