"""반추 루프 예산(Budget), 정체 감지(Stagnation) 및 보고서 동시성 락 제어 모듈."""

from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Iterator, Optional

logger = logging.getLogger("LoopControl")


class ReportBusyError(RuntimeError):
    """동일 보고서에 대한 보정/업데이트 작업이 이미 진행 중일 때 발생하는 예외."""


@dataclass
class LoopBudget:
    """반추 수렴 루프의 총 시간·호출 횟수·토큰 예산 상한을 관리한다."""

    max_iterations: int = 3
    max_llm_calls: int = 8
    max_wall_seconds: float = 180.0
    max_total_tokens: int = 120_000
    stagnation_patience: int = 2
    started_monotonic: float = field(default_factory=time.monotonic)

    @property
    def deadline_monotonic(self) -> float:
        """루프가 종료되어야 하는 monotonic 데드라인 시각을 반환한다."""
        return self.started_monotonic + max(1.0, self.max_wall_seconds)

    def elapsed_seconds(self) -> float:
        """루프 시작 이후 경과 시간(초)을 반환한다."""
        return max(0.0, time.monotonic() - self.started_monotonic)

    def remaining_seconds(self) -> float:
        """데드라인까지 남은 잔여 시간(초)을 반환한다."""
        return max(0.0, self.deadline_monotonic - time.monotonic())

    def check_exhausted(self, llm_calls: int = 0, total_tokens: int = 0) -> Optional[str]:
        """예산 초과 시 사유 문자열을 반환하고, 여유가 있으면 None을 반환한다."""
        if self.elapsed_seconds() >= self.max_wall_seconds:
            return f"wall_timeout({self.elapsed_seconds():.1f}s>={self.max_wall_seconds:.1f}s)"
        if self.max_llm_calls > 0 and llm_calls >= self.max_llm_calls:
            return f"max_llm_calls({llm_calls}>={self.max_llm_calls})"
        if self.max_total_tokens > 0 and total_tokens >= self.max_total_tokens:
            return f"max_total_tokens({total_tokens}>={self.max_total_tokens})"
        return None


class StagnationTracker:
    """반추 턴별 점수 궤적과 결함 집합을 추적해 비수렴·정체 상태를 조기 감지한다."""

    def __init__(self, patience: int = 2) -> None:
        self._patience = max(1, patience)
        self.score_trajectory: list[int] = []
        self._best_score: int = -1
        self._non_improving_streak: int = 0
        self._prev_defect_sig: Optional[frozenset[str]] = None

    def record_turn(self, score: int, defects: list[str]) -> tuple[bool, str]:
        """현재 턴의 점수·결함을 기록하고 조기 중단 여부 및 사유를 반환한다."""
        self.score_trajectory.append(score)
        normalized_defects = frozenset(d.strip() for d in (defects or []) if d and d.strip())

        # 1. 직전 턴과 결함 목록이 100% 동일하게 재발하고 점수 개선도 없으면 즉시 정체 판정
        if (
            self._prev_defect_sig is not None
            and normalized_defects
            and normalized_defects == self._prev_defect_sig
            and score <= self._best_score
        ):
            return True, "repeated_defects"

        if score > self._best_score:
            self._best_score = score
            self._non_improving_streak = 0
        else:
            self._non_improving_streak += 1

        self._prev_defect_sig = normalized_defects

        # 2. 점수 비개선이 patience회 연속 누적된 경우 조기 중단
        if self._non_improving_streak >= self._patience:
            return True, f"no_improvement_streak({self._non_improving_streak})"

        return False, ""


class ReportLockRegistry:
    """report_id 단위로 동시 보정/증분 업데이트 경합을 차단하는 스레드 안전 락 레지스트리."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    def _get_lock(self, report_id: str) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(report_id)
            if lock is None:
                lock = threading.Lock()
                self._locks[report_id] = lock
            return lock

    @contextmanager
    def acquire(self, report_id: str, timeout: float = 0.0) -> Iterator[None]:
        """지정된 report_id에 대한 배타 락을 획득한다(경합 시 ReportBusyError 발생)."""
        lock = self._get_lock(report_id)
        acquired = lock.acquire(blocking=timeout > 0, timeout=timeout) if timeout > 0 else lock.acquire(blocking=False)
        if not acquired:
            raise ReportBusyError(
                f"보고서 '{report_id}'에 대한 보정 또는 업데이트 작업이 이미 진행 중입니다. 완료 후 다시 시도하십시오."
            )
        try:
            yield
        finally:
            lock.release()

    def clear(self) -> None:
        """등록된 락 맵을 초기화한다(테스트 격리용)."""
        with self._guard:
            self._locks.clear()


_default_report_locks = ReportLockRegistry()


def get_report_lock_registry() -> ReportLockRegistry:
    """전역 ReportLockRegistry 인스턴스를 반환한다."""
    return _default_report_locks


def reset_report_lock_registry() -> None:
    """전역 ReportLockRegistry 상태를 초기화한다(테스트 격리용)."""
    _default_report_locks.clear()
