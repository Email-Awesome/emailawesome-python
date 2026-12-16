"""``emailawesome.parse_callback(body: str | bytes | dict) -> Validation``."""

from __future__ import annotations

from typing import Any

import pytest

from emailawesome import CallbackParseError, Validation, parse_callback

WIRE = {
    "id": "v-9",
    "status": "COMPLETE",
    "email_address": "jane@example.com",
    "email_address_status": "VALID",
    "creation_date": "2026-11-01T10:00:00Z",
    "last_modification_date": "2026-11-01T10:00:05Z",
}
FIXED_MESSAGE = "malformed callback body"


def _check(out: Validation) -> None:
    assert isinstance(out, Validation)
    assert out.id == "v-9"
    assert out.status == "COMPLETE"
    assert out.email_address == "jane@example.com"
    assert out.email_address_status == "VALID"
    assert out.creation_date == "2026-11-01T10:00:00Z"
    assert out.last_modification_date == "2026-11-01T10:00:05Z"


def test_accepts_str() -> None:
    import json

    _check(parse_callback(json.dumps(WIRE)))


def test_accepts_bytes() -> None:
    import json

    _check(parse_callback(json.dumps(WIRE).encode()))


def test_accepts_dict() -> None:
    _check(parse_callback(dict(WIRE)))


def test_preserves_unknown_fields_and_status() -> None:
    out = parse_callback({**WIRE, "status": "FUTURE_STATUS", "extra_thing": {"a": 1}})
    assert out.status == "FUTURE_STATUS"
    assert out.raw["extra_thing"] == {"a": 1}


def test_insufficient_credits_is_a_status() -> None:
    assert (
        parse_callback({**WIRE, "status": "REJECTED_INSUFFICIENT_CREDITS"}).status
        == "REJECTED_INSUFFICIENT_CREDITS"
    )


@pytest.mark.parametrize(
    "body",
    ["{not json", "", "[1,2]", "null", "42", b"\xff\xfe{", None, 7, b"", [1]],
    ids=[
        "bad-json",
        "empty",
        "array",
        "null",
        "scalar",
        "bad-bytes",
        "None",
        "int",
        "empty-bytes",
        "list",
    ],
)
def test_malformed_raises_callback_parse_error(body: Any) -> None:
    with pytest.raises(CallbackParseError):
        parse_callback(body)


@pytest.mark.parametrize(
    "body",
    [
        '{"email_address":"jane@x.com",',
        '{"email_address":"jane@x.com',
        '{"email_address":"jane@x.com"} trailing-body-text',
        '["jane@x.com", 1',
        b'\xff{"email_address":"jane@x.com",',
    ],
    ids=["truncated", "unterminated", "trailing-garbage", "array", "invalid-bytes"],
)
def test_malformed_never_leaks_body_or_email(body: Any) -> None:
    with pytest.raises(CallbackParseError) as info:
        parse_callback(body)
    err = info.value
    assert str(err) == FIXED_MESSAGE
    assert err.__cause__ is None
    assert err.__context__ is None
    for surface in (str(err), repr(err), *map(str, err.args)):
        assert "jane@x.com" not in surface
        assert "email_address" not in surface
        assert "trailing-body-text" not in surface
