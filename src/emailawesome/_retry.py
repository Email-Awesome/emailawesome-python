"""Retry policy: exponential backoff with full jitter, honouring ``Retry-After``."""

from __future__ import annotations

from collections.abc import Callable

BASE_DELAY = 0.5
FACTOR = 2.0
MAX_DELAY = 8.0
RETRYABLE_STATUSES = frozenset({429, 502, 503, 504})


def backoff_delay(
    retry_index: int, retry_after: float | None, random: Callable[[], float]
) -> float:
    """Seconds to wait before retry number ``retry_index`` (0-based)."""
    if retry_after is not None:
        return min(retry_after, MAX_DELAY)
    ceiling = min(BASE_DELAY * FACTOR**retry_index, MAX_DELAY)
    return ceiling * random()
