"""Gemini API 3계층 하이브리드 동적 모델 탐색 및 통합 Fallback 호출 모듈.

1순위: GEMINI_MODELS 환경변수 명시 오버라이드
2순위: API 키별 지연(Lazy) 동적 모델 탐색(client.models.list() + GA Flash 정책 필터링 + 6시간 TTL 캐시)
3순위: 정적 안전 폴백(DEFAULT_GEMINI_MODELS)
"""

import hashlib
import logging
import os
import re
import threading
import time
from typing import Any, Callable, Optional

from google import genai

from app.config import DEFAULT_GEMINI_MODELS
from app.utils import (
    get_gemini_api_keys_list,
    is_gemini_key_permanently_exhausted,
    is_gemini_rate_limited,
)

logger = logging.getLogger("GeminiClient")

DEFAULT_DISCOVERY_TTL_SECONDS = 6 * 3600  # 6시간 TTL 캐시

# 텍스트/멀티모달 보고서 생성에 부적합한 특수 목적 모델 필터링 키워드
_EXCLUDED_MODEL_TOKENS = (
    "-tts",
    "-image",
    "-audio",
    "-live",
    "-robotics",
    "-embedding",
    "-aqa",
    "-vision",
    "imagen",
    "veo",
    "gemma",
    "learnlm",
    "tuning",
    "-customtools",
    "-computer-use",
)

_model_cache_lock = threading.Lock()
_model_discovery_cache: dict[str, tuple[float, list[str]]] = {}


def reset_model_discovery_cache() -> None:
    """동적 모델 탐색 TTL 캐시를 초기화한다(테스트 환경 격리 및 강제 리로드용)."""
    with _model_cache_lock:
        _model_discovery_cache.clear()


def _parse_env_model_list() -> list[str]:
    """GEMINI_MODELS 환경변수에서 명시적 모델 체인을 파싱한다."""
    raw = os.getenv("GEMINI_MODELS", "").strip()
    if not raw:
        return []
    models: list[str] = []
    for item in re.split(r"[,;\s]+", raw):
        clean = item.strip().strip("'\"")
        if clean and clean not in models:
            models.append(clean)
    return models


def _is_dynamic_discovery_enabled() -> bool:
    """동적 모델 탐색 기능 활성화 여부를 환경변수에서 확인한다(기본값 True)."""
    val = os.getenv("GEMINI_DYNAMIC_MODEL_DISCOVERY", "true").strip().lower()
    return val not in ("0", "false", "no", "off")


def _is_pro_fallback_allowed() -> bool:
    """비용 방어를 위해 Pro 계열 자동 편입 여부를 환경변수에서 확인한다(기본값 False)."""
    val = os.getenv("GEMINI_ALLOW_PRO_FALLBACK", "false").strip().lower()
    return val in ("1", "true", "yes", "on")


def _score_model_candidate(model_name: str, allow_pro: bool = False) -> Optional[tuple[int, float, str]]:
    """모델명을 정책에 따라 필터링하고 우선순위 정렬 키를 반환한다(낮을수록 우선)."""
    name_l = model_name.strip().lower()
    if not name_l.startswith("gemini-"):
        return None
    if any(tok in name_l for tok in _EXCLUDED_MODEL_TOKENS):
        return None

    is_pro = "pro" in name_l or "ultra" in name_l
    if is_pro and not allow_pro:
        return None

    # 1.5 이하 구형 퇴역 모델 제외
    ver_match = re.match(r"^gemini-(\d+(?:\.\d+)?)", name_l)
    version = float(ver_match.group(1)) if ver_match else 0.0
    if ver_match and version < 2.0:
        return None

    # 우선순위 그룹: 0=GA Flash, 1=GA Flash-Lite, 2=기타/Preview Flash, 3=*-latest 별칭, 4=Pro(허용 시)
    if re.fullmatch(r"gemini-\d+(?:\.\d+)?-flash", name_l):
        group = 0
    elif re.fullmatch(r"gemini-\d+(?:\.\d+)?-flash-lite", name_l):
        group = 1
    elif "flash" in name_l and name_l.endswith("-latest"):
        group = 3
    elif "flash" in name_l:
        group = 2
    elif is_pro:
        group = 4
    else:
        return None

    return (group, -version, name_l)


def discover_available_models(
    client: Any,
    allow_pro: Optional[bool] = None,
    max_models: int = 5,
) -> list[str]:
    """client.models.list()를 조회하여 generateContent를 지원하는 정책 부합 모델 체인을 반환한다."""
    use_pro = _is_pro_fallback_allowed() if allow_pro is None else allow_pro
    scored: list[tuple[tuple[int, float, str], str]] = []
    seen: set[str] = set()

    try:
        listed = client.models.list()
        for m in listed or []:
            raw_name = getattr(m, "name", None)
            if not isinstance(raw_name, str) or not raw_name.strip():
                continue
            model_id = raw_name.strip()
            if model_id.startswith("models/"):
                model_id = model_id[len("models/"):]

            actions = (
                getattr(m, "supported_actions", None)
                or getattr(m, "supported_generation_methods", None)
            )
            if actions and "generateContent" not in actions:
                continue

            if model_id in seen:
                continue

            score = _score_model_candidate(model_id, allow_pro=use_pro)
            if score is not None:
                seen.add(model_id)
                scored.append((score, model_id))
    except Exception as e:
        logger.debug(f"동적 Gemini 모델 목록 조회 스킵 (정적 폴백 사용): {e}")
        return []

    scored.sort(key=lambda item: item[0])
    return [model_id for _, model_id in scored[:max_models]]


def resolve_gemini_models(
    api_key: str,
    client: Any = None,
    preferred_models: Optional[list[str]] = None,
    is_injected_client: bool = False,
    ttl_seconds: int = DEFAULT_DISCOVERY_TTL_SECONDS,
) -> list[str]:
    """3계층 하이브리드 우선순위에 따라 해당 API 키의 유효 모델 체인을 결정한다."""
    # 호출자가 명시적 모델 리스트를 지정한 경우
    if preferred_models:
        deduped = list(dict.fromkeys(m.strip() for m in preferred_models if m and m.strip()))
        if deduped:
            return deduped

    # 1순위: GEMINI_MODELS 환경변수 오버라이드
    env_models = _parse_env_model_list()
    if env_models:
        return env_models

    # 테스트 주입 클라이언트이거나 동적 탐색 비활성 시 즉시 정적 안전 폴백
    if is_injected_client or not _is_dynamic_discovery_enabled() or not isinstance(api_key, str) or not api_key.strip():
        return list(DEFAULT_GEMINI_MODELS)

    allow_pro = _is_pro_fallback_allowed()
    key_hash = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]
    cache_key = f"{key_hash}:{int(allow_pro)}"
    now = time.time()

    # 2순위: 키별 TTL 캐시 확인
    with _model_cache_lock:
        cached = _model_discovery_cache.get(cache_key)
        if cached and (now - cached[0]) < ttl_seconds and cached[1]:
            return list(cached[1])

    # 캐시 미스: 지연 동적 모델 탐색 수행
    target_client = client if client is not None else genai.Client(api_key=api_key)
    discovered = discover_available_models(target_client, allow_pro=allow_pro)
    if discovered:
        with _model_cache_lock:
            _model_discovery_cache[cache_key] = (now, list(discovered))
        logger.info(f"동적 Gemini 가용 모델 탐색 완료 (키 해시 {key_hash[:6]}): {discovered}")
        return discovered

    # 3순위: 정적 안전 폴백
    return list(DEFAULT_GEMINI_MODELS)


def generate_content_with_fallback(
    contents: Any,
    api_keys: Optional[list[str]] = None,
    models: Optional[list[str]] = None,
    config: Any = None,
    injected_client: Any = None,
    log_subject: str = "",
    pacing_delay: float = 2.5,
    rate_limit_delay: float = 4.0,
    response_validator: Optional[Callable[[str], bool]] = None,
    heartbeat_cb: Optional[Callable[[], None]] = None,
    usage_collector: Optional[dict[str, Any]] = None,
    trace_id: Optional[str] = None,
    deadline_monotonic: Optional[float] = None,
) -> tuple[Optional[str], Optional[Exception]]:
    """다중 API 키 로테이션, 동적 모델 체인, 429 쿨다운 재시도 및 텔레메트리 기록을 통합 수행한다."""
    import uuid
    from app.telemetry import extract_usage_tokens, get_telemetry_recorder

    keys_to_try = list(api_keys) if api_keys else get_gemini_api_keys_list()
    if not keys_to_try:
        if injected_client is not None:
            keys_to_try = ["injected"]
        else:
            return None, ValueError("등록된 Gemini API 키가 없습니다. .env 파일의 GEMINI_API_KEY를 확인해 주십시오.")

    active_trace_id = trace_id or f"tr_{uuid.uuid4().hex[:10]}"
    recorder = get_telemetry_recorder()
    last_error: Optional[Exception] = None
    subject_label = f": {log_subject}" if log_subject else ""
    fallback_count = 0

    def _accumulate_usage(event: dict[str, Any]) -> None:
        if usage_collector is None:
            return
        usage_collector["llm_calls"] = int(usage_collector.get("llm_calls", 0)) + 1
        usage_collector["input_tokens"] = int(usage_collector.get("input_tokens", 0)) + int(event.get("input_tokens", 0))
        usage_collector["output_tokens"] = int(usage_collector.get("output_tokens", 0)) + int(event.get("output_tokens", 0))
        usage_collector["total_tokens"] = int(usage_collector.get("total_tokens", 0)) + int(event.get("total_tokens", 0))
        usage_collector["estimated_cost_usd"] = round(
            float(usage_collector.get("estimated_cost_usd", 0.0)) + float(event.get("estimated_cost_usd", 0.0)),
            6,
        )
        if event.get("status") == "success":
            usage_collector["last_model"] = event.get("model")

    def _check_deadline() -> Optional[TimeoutError]:
        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            return TimeoutError(f"LLM 호출 전체 시간 예산(deadline) 초과{subject_label}")
        return None

    for key_idx, current_key in enumerate(keys_to_try, 1):
        dl_err = _check_deadline()
        if dl_err is not None:
            return None, dl_err

        if callable(heartbeat_cb):
            heartbeat_cb()

        use_injected = injected_client is not None
        client = injected_client if use_injected else genai.Client(api_key=current_key)
        key_masked = f"{current_key[:8]}...{current_key[-4:]}" if len(current_key) > 12 else "key"

        # 보조키(무료 티어) 사용 시 15 RPM 한도 초과 방지를 위한 호출 전 안전 대기
        if key_idx > 1 and pacing_delay > 0:
            sleep_sec = pacing_delay
            if deadline_monotonic is not None:
                rem = deadline_monotonic - time.monotonic()
                if rem <= 0:
                    return None, TimeoutError(f"보조키 대기 전 시간 예산 초과{subject_label}")
                sleep_sec = min(sleep_sec, rem)
            logger.info(
                f"보조키(무료 티어 #{key_idx}) 사용 중: 15 RPM 한도 보호를 위해 {sleep_sec:.1f}초 대기..."
            )
            time.sleep(sleep_sec)

        candidate_models = resolve_gemini_models(
            api_key=current_key,
            client=client,
            preferred_models=models,
            is_injected_client=use_injected,
        )

        def _invoke(model_name: str) -> tuple[Optional[str], int, int, int]:
            if config is not None:
                resp = client.models.generate_content(model=model_name, contents=contents, config=config)
            else:
                resp = client.models.generate_content(model=model_name, contents=contents)
            in_tok, out_tok, tot_tok = extract_usage_tokens(resp)
            text = getattr(resp, "text", None) if resp else None
            if not text:
                return None, in_tok, out_tok, tot_tok
            if response_validator is not None and not response_validator(text):
                return None, in_tok, out_tok, tot_tok
            return text, in_tok, out_tok, tot_tok

        for model_name in candidate_models:
            dl_err = _check_deadline()
            if dl_err is not None:
                return None, dl_err

            if callable(heartbeat_cb):
                heartbeat_cb()

            t0 = time.monotonic()
            try:
                logger.info(f"Gemini 모델 '{model_name}' (키 #{key_idx}: {key_masked}) 호출 시도 중{subject_label}")
                text, in_tok, out_tok, tot_tok = _invoke(model_name)
                latency_ms = (time.monotonic() - t0) * 1000.0
                if text:
                    ev = recorder.record_llm_call(
                        trace_id=active_trace_id,
                        subject=log_subject or "gemini_call",
                        model=model_name,
                        key_index=key_idx,
                        latency_ms=latency_ms,
                        input_tokens=in_tok,
                        output_tokens=out_tok,
                        total_tokens=tot_tok,
                        status="success",
                        fallback_count=fallback_count,
                    )
                    _accumulate_usage(ev)
                    return text, None
                ev = recorder.record_llm_call(
                    trace_id=active_trace_id,
                    subject=log_subject or "gemini_call",
                    model=model_name,
                    key_index=key_idx,
                    latency_ms=latency_ms,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    total_tokens=tot_tok,
                    status="empty_or_rejected",
                    fallback_count=fallback_count,
                )
                _accumulate_usage(ev)
                fallback_count += 1
            except Exception as e:
                latency_ms = (time.monotonic() - t0) * 1000.0
                last_error = e
                if is_gemini_key_permanently_exhausted(e):
                    ev = recorder.record_llm_call(
                        trace_id=active_trace_id,
                        subject=log_subject or "gemini_call",
                        model=model_name,
                        key_index=key_idx,
                        latency_ms=latency_ms,
                        input_tokens=0,
                        output_tokens=0,
                        total_tokens=0,
                        status="exhausted",
                        fallback_count=fallback_count,
                        error_type=type(e).__name__,
                    )
                    _accumulate_usage(ev)
                    fallback_count += 1
                    logger.warning(
                        f"Gemini API 키 #{key_idx}({key_masked}) 크레딧 소진 또는 인증 오류 감지 ({e}). "
                        f"다음 대체 키로 자동 전환을 시도합니다."
                    )
                    break
                if is_gemini_rate_limited(e):
                    ev = recorder.record_llm_call(
                        trace_id=active_trace_id,
                        subject=log_subject or "gemini_call",
                        model=model_name,
                        key_index=key_idx,
                        latency_ms=latency_ms,
                        input_tokens=0,
                        output_tokens=0,
                        total_tokens=0,
                        status="rate_limited",
                        fallback_count=fallback_count,
                        error_type=type(e).__name__,
                    )
                    _accumulate_usage(ev)
                    fallback_count += 1
                    dl_err = _check_deadline()
                    if dl_err is not None:
                        return None, dl_err
                    logger.warning(
                        f"Gemini 모델 '{model_name}' (키 #{key_idx}) 일시적 속도 제한(429) 감지 → "
                        f"{rate_limit_delay}초 쿨다운 후 1회 재시도..."
                    )
                    if rate_limit_delay > 0:
                        sleep_sec = rate_limit_delay
                        if deadline_monotonic is not None:
                            rem = deadline_monotonic - time.monotonic()
                            if rem <= 0:
                                return None, TimeoutError(f"429 쿨다운 대기 전 시간 예산 초과{subject_label}")
                            sleep_sec = min(sleep_sec, rem)
                        time.sleep(sleep_sec)
                    t_retry = time.monotonic()
                    try:
                        retry_text, r_in, r_out, r_tot = _invoke(model_name)
                        retry_ms = (time.monotonic() - t_retry) * 1000.0
                        if retry_text:
                            ev_ok = recorder.record_llm_call(
                                trace_id=active_trace_id,
                                subject=log_subject or "gemini_call",
                                model=model_name,
                                key_index=key_idx,
                                latency_ms=retry_ms,
                                input_tokens=r_in,
                                output_tokens=r_out,
                                total_tokens=r_tot,
                                status="success",
                                fallback_count=fallback_count,
                            )
                            _accumulate_usage(ev_ok)
                            logger.info(f"Gemini 모델 '{model_name}' 429 쿨다운 재시도 성공{subject_label}")
                            return retry_text, None
                    except Exception as retry_e:
                        retry_ms = (time.monotonic() - t_retry) * 1000.0
                        last_error = retry_e
                        ev_fail = recorder.record_llm_call(
                            trace_id=active_trace_id,
                            subject=log_subject or "gemini_call",
                            model=model_name,
                            key_index=key_idx,
                            latency_ms=retry_ms,
                            input_tokens=0,
                            output_tokens=0,
                            total_tokens=0,
                            status="error",
                            fallback_count=fallback_count,
                            error_type=type(retry_e).__name__,
                        )
                        _accumulate_usage(ev_fail)
                        fallback_count += 1
                        logger.warning(
                            f"Gemini 모델 '{model_name}' 429 재시도 실패 ({retry_e}), 다음 모델로 폴백합니다."
                        )
                else:
                    ev = recorder.record_llm_call(
                        trace_id=active_trace_id,
                        subject=log_subject or "gemini_call",
                        model=model_name,
                        key_index=key_idx,
                        latency_ms=latency_ms,
                        input_tokens=0,
                        output_tokens=0,
                        total_tokens=0,
                        status="error",
                        fallback_count=fallback_count,
                        error_type=type(e).__name__,
                    )
                    _accumulate_usage(ev)
                    fallback_count += 1
                    logger.warning(
                        f"Gemini 모델 '{model_name}' (키 #{key_idx}) 호출 오류 ({e}), 다음 모델로 폴백합니다."
                    )

    return None, last_error
