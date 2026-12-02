"""경량 구조화 LLM 및 반추 루프 텔레메트리 기록 모듈.

외부 인프라 의존 없이 표준 라이브러리만으로 호출별 토큰, 추정 비용, 지연시간,
채택 모델, 반추 루프 수렴 궤적을 JSONL 파일(5MB 자동 로테이션)과 구조화 로그에 기록한다.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("Telemetry")

DEFAULT_MAX_LOG_BYTES = 5 * 1024 * 1024  # 5MB 로테이션 기준

# 모델 계열별 100만 토큰당 추정 단가 (USD, input / output)
_MODEL_PRICE_PER_1M: dict[str, tuple[float, float]] = {
    "flash-lite": (0.10, 0.40),
    "flash": (0.30, 2.50),
    "pro": (1.25, 10.00),
}


def estimate_llm_cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    """모델명과 입출력 토큰 수로부터 추정 API 비용(USD)을 계산한다."""
    model_l = (model or "").lower()
    if "flash-lite" in model_l:
        in_price, out_price = _MODEL_PRICE_PER_1M["flash-lite"]
    elif "pro" in model_l or "ultra" in model_l:
        in_price, out_price = _MODEL_PRICE_PER_1M["pro"]
    else:
        in_price, out_price = _MODEL_PRICE_PER_1M["flash"]

    cost = (max(0, input_tokens) / 1_000_000.0) * in_price + (
        max(0, output_tokens) / 1_000_000.0
    ) * out_price
    return round(cost, 6)


def extract_usage_tokens(response: Any) -> tuple[int, int, int]:
    """Gemini SDK 응답 객체에서 (input_tokens, output_tokens, total_tokens)를 안전 추출한다."""
    usage = getattr(response, "usage_metadata", None) if response is not None else None
    if usage is None:
        return 0, 0, 0

    def _safe_int(val: Any) -> int:
        return val if isinstance(val, int) and not isinstance(val, bool) and val >= 0 else 0

    in_tok = _safe_int(getattr(usage, "prompt_token_count", 0))
    out_tok = _safe_int(getattr(usage, "candidates_token_count", 0))
    tot_tok = _safe_int(getattr(usage, "total_token_count", 0))
    if tot_tok == 0 and (in_tok or out_tok):
        tot_tok = in_tok + out_tok
    return in_tok, out_tok, tot_tok


def _is_telemetry_enabled() -> bool:
    """환경변수 TELEMETRY_ENABLED 설정 여부를 반환한다(기본값 True)."""
    val = os.getenv("TELEMETRY_ENABLED", "true").strip().lower()
    return val not in ("0", "false", "no", "off")


class TelemetryRecorder:
    """스레드 안전한 JSONL 텔레메트리 및 구조화 로그 기록기."""

    def __init__(
        self,
        log_path: Optional[Path] = None,
        max_bytes: int = DEFAULT_MAX_LOG_BYTES,
    ) -> None:
        self._lock = threading.Lock()
        self._explicit_path = log_path
        self._max_bytes = max(1024, max_bytes)

    def _resolve_log_path(self) -> Path:
        """현재 유효한 JSONL 로그 파일 경로를 결정한다."""
        if self._explicit_path is not None:
            return self._explicit_path
        env_path = os.getenv("TELEMETRY_LOG_PATH", "").strip()
        if env_path:
            return Path(env_path)
        return Path(__file__).resolve().parent.parent / "WikiDB" / "telemetry" / "llm_traces.jsonl"

    def _rotate_if_needed_locked(self, target_path: Path) -> None:
        """파일 크기가 상한을 초과하면 단일 백업(.1)으로 안전 로테이션한다."""
        try:
            if target_path.exists() and target_path.stat().st_size >= self._max_bytes:
                rotated = target_path.with_suffix(target_path.suffix + ".1")
                if rotated.exists():
                    rotated.unlink(missing_ok=True)
                target_path.replace(rotated)
        except OSError as e:
            logger.debug(f"텔레메트리 파일 로테이션 스킵: {e}")

    def record_event(self, event: dict[str, Any]) -> None:
        """이벤트를 구조화 로그 및 JSONL 파일에 기록한다."""
        if not _is_telemetry_enabled():
            return

        payload = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            **event,
        }
        line = json.dumps(payload, ensure_ascii=False)
        logger.info(f"[TELEMETRY] {line}")

        target_path = self._resolve_log_path()
        with self._lock:
            try:
                target_path.parent.mkdir(parents=True, exist_ok=True)
                self._rotate_if_needed_locked(target_path)
                with target_path.open("a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError as e:
                logger.debug(f"텔레메트리 파일 기록 실패 (무시됨): {e}")

    def record_llm_call(
        self,
        *,
        trace_id: str,
        subject: str,
        model: str,
        key_index: int,
        latency_ms: float,
        input_tokens: int,
        output_tokens: int,
        total_tokens: int,
        status: str,
        fallback_count: int = 0,
        error_type: Optional[str] = None,
    ) -> dict[str, Any]:
        """개별 LLM 호출 이벤트를 기록하고 요약 딕셔너리를 반환한다."""
        cost_usd = estimate_llm_cost_usd(model, input_tokens, output_tokens)
        event: dict[str, Any] = {
            "event_type": "llm_call",
            "trace_id": trace_id,
            "subject": subject,
            "model": model,
            "key_index": key_index,
            "latency_ms": round(latency_ms, 2),
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": total_tokens,
            "estimated_cost_usd": cost_usd,
            "status": status,
            "fallback_count": fallback_count,
        }
        if error_type:
            event["error_type"] = error_type
        self.record_event(event)
        return event

    def record_loop_summary(
        self,
        *,
        trace_id: str,
        report_id: str,
        iterations_run: int,
        stop_reason: str,
        score_trajectory: list[int],
        elapsed_seconds: float,
        llm_calls: int,
        total_tokens: int,
        estimated_cost_usd: float,
    ) -> dict[str, Any]:
        """반추 수렴 루프의 전체 실행 요약 이벤트를 기록한다."""
        event = {
            "event_type": "refine_loop_summary",
            "trace_id": trace_id,
            "report_id": report_id,
            "iterations_run": iterations_run,
            "stop_reason": stop_reason,
            "score_trajectory": list(score_trajectory),
            "elapsed_seconds": round(elapsed_seconds, 2),
            "llm_calls": llm_calls,
            "total_tokens": total_tokens,
            "estimated_cost_usd": round(estimated_cost_usd, 6),
        }
        self.record_event(event)
        return event


_recorder_lock = threading.Lock()
_default_recorder: Optional[TelemetryRecorder] = None


def get_telemetry_recorder() -> TelemetryRecorder:
    """전역 TelemetryRecorder 싱글톤 인스턴스를 스레드 안전하게 반환한다."""
    global _default_recorder
    if _default_recorder is None:
        with _recorder_lock:
            if _default_recorder is None:
                _default_recorder = TelemetryRecorder()
    return _default_recorder


def reset_telemetry_recorder(custom_recorder: Optional[TelemetryRecorder] = None) -> None:
    """전역 TelemetryRecorder 인스턴스를 초기화하거나 교체한다(테스트 격리용)."""
    global _default_recorder
    with _recorder_lock:
        _default_recorder = custom_recorder
