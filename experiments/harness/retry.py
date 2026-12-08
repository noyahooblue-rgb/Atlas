"""Exponential backoff retry policy for 429/5xx/timeout errors."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable

from .dsclient import DSHTTPError, DSTransportError


@dataclass(frozen=True)
class RetryPolicy:
    """Retry configuration with 3-consecutive-failure circuit breaker per run."""

    max_consecutive_failures: int = 3
    base_delay_seconds: float = 1.0
    max_delay_seconds: float = 30.0
    sleep_fn: Callable[[float], None] = time.sleep

    def is_retryable(self, exc: BaseException) -> bool:
        if isinstance(exc, DSTransportError):
            return True
        if isinstance(exc, DSHTTPError):
            return exc.status_code == 429 or 500 <= exc.status_code <= 599
        return False

    def delay_for_attempt(self, attempt_index: int) -> float:
        """Exponential backoff: base * 2^(attempt_index - 1) capped at max_delay."""
        exp = max(0, attempt_index - 1)
        return min(self.max_delay_seconds, self.base_delay_seconds * (2**exp))

    def wait(self, attempt_index: int) -> float:
        delay = self.delay_for_attempt(attempt_index)
        if delay > 0:
            self.sleep_fn(delay)
        return delay
