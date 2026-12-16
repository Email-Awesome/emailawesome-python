"""Callback parsing and the ``is_final`` status predicate."""

from __future__ import annotations

import json
from typing import Any

from ._types import Validation, WireTypeError, build_or_none, freeze, strict, within_depth
from .errors import CallbackParseError

_FINAL = frozenset(
    {
        "COMPLETE",
        "FAILED",
        "FAILED_EXPIRED",
        "IN_PROGRESS_EXPIRED",
        "PENDING_EXPIRED",
        "REJECTED_INSUFFICIENT_CREDITS",
        "BILLING_EXPIRED",
    }
)


def is_final(status: str) -> bool:
    """Pure predicate: true when the validation status will not change again (not polling)."""
    return status in _FINAL


def to_validation(raw: dict[str, Any]) -> Validation:
    """Map a decoded wire object to a Validation; unknown fields stay in ``raw``.

    Raises ``WireTypeError`` when a present field has the wrong type (absent or null is None).
    """
    if not has_identity(raw):
        raise WireTypeError
    return Validation(
        id=raw["id"],
        status=raw["status"],
        email_address=strict(raw.get("email_address"), str),
        email_address_status=strict(raw.get("email_address_status"), str),
        creation_date=strict(raw.get("creation_date"), str),
        last_modification_date=strict(raw.get("last_modification_date"), str),
        raw=freeze(raw),
    )


def validation_or_none(raw: Any) -> Validation | None:
    """A Validation from a wire object, or None when it is not an object or is malformed."""
    return build_or_none(to_validation, raw) if isinstance(raw, dict) else None


def has_identity(raw: dict[str, Any]) -> bool:
    """True when a wire Validation carries a string ``id`` and a string ``status``."""
    return isinstance(raw.get("id"), str) and isinstance(raw.get("status"), str)


def parse_callback(body: str | bytes | bytearray | memoryview | dict[str, Any]) -> Validation:
    """Parse an incoming results callback body.

    ``body`` is the raw request body (``str``, or UTF-8 ``bytes``, ``bytearray`` or ``memoryview``,
    with an optional leading byte-order mark) or an already decoded ``dict``.

    Raises ``CallbackParseError`` (fixed message, no cause, no part of the body) when the body
    is not valid JSON, is not an object, nests deeper than the supported limit, or lacks a string
    ``id`` or ``status`` (or has a wrong-typed known field).
    """
    value: Any = body
    ok = True
    try:
        if isinstance(body, bytes | bytearray | memoryview):
            text = bytes(body).decode("utf-8")
            value = json.loads(text[1:] if text.startswith("\ufeff") else text)
        elif isinstance(body, str):
            value = json.loads(body[1:] if body.startswith("\ufeff") else body)
    except (ValueError, RecursionError):
        ok = False
    # Raised outside the except block so __context__ is None.
    result = validation_or_none(value) if ok and within_depth(value) else None
    if result is None:
        raise CallbackParseError("malformed callback body")
    return result
