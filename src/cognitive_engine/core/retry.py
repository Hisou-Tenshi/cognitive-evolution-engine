"""Bounded retry with exponential backoff and jitter for retryable failures only."""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from typing import TypeVar

from cognitive_engine.core.errors import RetryableError

T = TypeVar("T")


def run_with_retries[T](
    operation: Callable[[], T],
    *,
    max_retries: int = 2,
    base_delay_seconds: float = 1.0,
    max_delay_seconds: float = 20.0,
    retry_on: tuple[type[BaseException], ...] = (RetryableError,),
    on_retry: Callable[[int, BaseException, float], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    jitter_ratio: float = 0.1,
) -> T:
    """Run ``operation`` up to ``1 + max_retries`` times.

    Only exceptions matching ``retry_on`` are retried; everything else propagates immediately.
    ``max_retries`` is clamped to [0, 10] as a hard safety bound against misconfiguration.
    """
    bounded_retries = max(0, min(int(max_retries), 10))
    attempt = 0
    while True:
        try:
            return operation()
        except retry_on as exc:
            if attempt >= bounded_retries:
                raise
            attempt += 1
            backoff = min(max_delay_seconds, base_delay_seconds * (2 ** (attempt - 1)))
            jitter = backoff * jitter_ratio * (random.random() * 2 - 1)  # noqa: S311 - non-crypto jitter
            delay = max(0.0, backoff + jitter)
            if on_retry is not None:
                on_retry(attempt, exc, delay)
            sleep(delay)
