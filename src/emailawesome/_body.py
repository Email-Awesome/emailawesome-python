"""Helpers shared by the resource modules for reading a 2xx response body."""

from __future__ import annotations

from typing import Any

from ._types import within_depth
from .errors import ApiError


def json_object(response: Any) -> dict[str, Any] | None:
    """Decode a 2xx body to a JSON object, or None (never keeps the parse error)."""
    try:
        value = response.json()
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) and within_depth(value) else None


def malformed(response: Any) -> ApiError:
    """The error for a 2xx body that is not the expected shape (carries no body text)."""
    return ApiError("Malformed response body from the API", http_status=int(response.status_code))


def list_or_empty(value: Any) -> Any:
    """A missing or null list is empty; any other value is returned for the caller to check."""
    return [] if value is None else value
