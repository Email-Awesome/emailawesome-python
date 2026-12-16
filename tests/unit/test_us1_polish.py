"""US1 polish. Local blank-email checks, header secrets across the cause chain,
no retry of a 500 on get, bytearray/memoryview callbacks, and callbacks missing id or status."""

from __future__ import annotations

import json
import traceback
from typing import Any

import httpx
import pytest
import respx
from _thaw import thaw

from emailawesome import (
    BadRequestError,
    Callback,
    CallbackParseError,
    EmailAwesome,
    EmailAwesomeError,
    Validation,
    parse_callback,
)

KEY = "ea_live_SECRET_0123456789"
BASE = "https://api.emailawesome.com"
CREATE_URL = f"{BASE}/api/validations/email_validation"
BULK_URL = CREATE_URL + "_bulk"
CB_URL = "https://hooks.example.com/cb"
SECRET = "hdr-secret-Zk9Qw7Lm"

WIRE: dict[str, Any] = {
    "id": "v-9",
    "status": "COMPLETE",
    "email_address": "jane@example.com",
    "email_address_status": "VALID",
    "creation_date": "2026-11-01T10:00:00Z",
    "last_modification_date": "2026-11-01T10:00:05Z",
}


def _client(sleeps: list[float] | None = None) -> EmailAwesome:
    sink = sleeps if sleeps is not None else []
    return EmailAwesome(api_key=KEY, _sleep=sink.append, _random=lambda: 0.0)


# 1. blank email rejected locally


@pytest.mark.parametrize(
    "email",
    [
        "",
        " ",
        "   ",
        "\t",
        "\n",
        "\u00a0",
        "\u3000",
        "\u0085",
        "\u2028",
        "\u1680",
        " \t\r\n\u00a0\u3000 ",
    ],
)
def test_create_rejects_blank_email_with_zero_requests(email: str) -> None:
    with respx.mock(assert_all_called=False) as router:
        route = router.route().mock(return_value=httpx.Response(200, json=WIRE))
        with _client() as client, pytest.raises(BadRequestError):
            client.validations.create(email)
        assert route.call_count == 0


@pytest.mark.parametrize("email", ["\u001c", "\u001f", " \u001d ", "\u200b", "a"])
def test_create_does_not_treat_non_white_space_as_blank(email: str) -> None:  # guard
    # U+001C-U+001F are not Unicode White_Space (str.isspace() wrongly accepts them); not blank.
    with respx.mock() as router:
        route = router.post(CREATE_URL).mock(return_value=httpx.Response(200, json=WIRE))
        with _client() as client:
            client.validations.create(email)
        assert route.call_count == 1


@pytest.mark.parametrize("entry", ["", "  ", "\t\n"])
def test_create_bulk_sends_blank_entry_with_no_local_error(entry: str) -> None:  # guard
    with respx.mock() as router:
        route = router.post(BULK_URL).mock(
            return_value=httpx.Response(
                200, json={"accepted_validations": [], "rejected_validations": []}
            )
        )
        with _client() as client:
            client.validations.create_bulk(["ok@example.com", entry])
        assert route.call_count == 1
        assert json.loads(route.calls[0].request.content)["emails"] == ["ok@example.com", entry]


def test_create_still_sends_a_normal_email() -> None:  # guard
    with respx.mock() as router:
        route = router.post(CREATE_URL).mock(return_value=httpx.Response(200, json=WIRE))
        with _client() as client:
            out = client.validations.create("jane@example.com")
        assert route.call_count == 1
        assert out.id == "v-9"


# 2. header secrets across the cause chain


@pytest.mark.parametrize("status", [400, 500])
def test_header_secret_absent_from_cause_context_traceback_and_repr(status: int) -> None:
    body = f"bad header {SECRET} echoed"
    with respx.mock() as router:
        router.post(CREATE_URL).mock(
            return_value=httpx.Response(status, text=body, headers={"content-type": "text/plain"})
        )
        with _client() as client, pytest.raises(EmailAwesomeError) as info:
            client.validations.create(
                "bob@acme.com", callback=Callback(url=CB_URL, headers={"X-Token": SECRET})
            )
    err = info.value
    chain: list[BaseException] = []
    seen: BaseException | None = err
    while seen is not None and seen not in chain:
        chain.append(seen)
        seen = seen.__cause__ or seen.__context__
    texts = [str(e) + repr(e) for e in chain]
    texts.append("".join(traceback.format_exception(err)))
    for text in texts:
        assert SECRET not in text
    assert err.__cause__ is None or SECRET not in repr(err.__cause__)
    assert err.__context__ is None or SECRET not in repr(err.__context__)


def test_header_secret_absent_when_connection_fails() -> None:
    with respx.mock() as router:
        router.post(CREATE_URL).mock(
            side_effect=httpx.ConnectError(f"cannot connect, header {SECRET}")
        )
        with _client() as client, pytest.raises(EmailAwesomeError) as info:
            client.validations.create(
                "bob@acme.com", callback=Callback(url=CB_URL, headers={"X-Token": SECRET})
            )
    err = info.value
    assert SECRET not in "".join(traceback.format_exception(err))
    assert SECRET not in repr(err)
    assert SECRET not in str(err)
    assert err.__cause__ is None or SECRET not in repr(err.__cause__)
    assert err.__context__ is None or SECRET not in repr(err.__context__)


# 3. a 500 on get is not retried


def test_get_500_with_default_retries_makes_one_request_and_no_sleeps() -> None:
    sleeps: list[float] = []
    with respx.mock() as router:
        route = router.get(f"{CREATE_URL}/v-9").mock(return_value=httpx.Response(500, text="boom"))
        with _client(sleeps) as client, pytest.raises(EmailAwesomeError) as info:
            client.validations.get("v-9")
        assert route.call_count == 1
    assert getattr(info.value, "http_status", None) == 500
    assert sleeps == []


# 4. parse_callback accepts bytearray and memoryview


def test_parse_callback_accepts_bytearray_and_memoryview() -> None:
    raw = json.dumps(WIRE).encode()
    expected = parse_callback(raw)
    for body in (bytearray(raw), memoryview(raw), memoryview(bytearray(raw))):
        out = parse_callback(body)  # type: ignore[arg-type]
        assert isinstance(out, Validation)
        assert out == expected
        assert out.id == "v-9"
        assert thaw(out.raw) == WIRE


def test_parse_callback_bytearray_garbage_is_parse_error() -> None:
    with pytest.raises(CallbackParseError):
        parse_callback(bytearray(b"\xff\xfe not json"))
    with pytest.raises(CallbackParseError):
        parse_callback(memoryview(b"[1, 2]"))  # type: ignore[arg-type]


# 5. missing / non-str id or status


def _without(key: str) -> dict[str, Any]:
    return {k: v for k, v in WIRE.items() if k != key}


MALFORMED: list[tuple[str, Any]] = [
    ("missing id", _without("id")),
    ("missing status", _without("status")),
    ("empty object", {}),
    ("int id", {**WIRE, "id": 7}),
    ("null id", {**WIRE, "id": None}),
    ("list id", {**WIRE, "id": ["v-9"]}),
    ("int status", {**WIRE, "status": 1}),
    ("null status", {**WIRE, "status": None}),
    ("dict status", {**WIRE, "status": {"a": "COMPLETE"}}),
]


@pytest.mark.parametrize("name,obj", MALFORMED, ids=[m[0] for m in MALFORMED])
@pytest.mark.parametrize("form", ["dict", "str", "bytes"])
def test_callback_missing_or_non_str_id_status_is_parse_error(
    name: str, obj: dict[str, Any], form: str
) -> None:
    secret_marker = "SENTINEL-pii-jane@example.com"
    obj = {**obj, "email_address": secret_marker}
    body: Any = obj
    if form == "str":
        body = json.dumps(obj)
    elif form == "bytes":
        body = json.dumps(obj).encode()
    with pytest.raises(CallbackParseError) as info:
        parse_callback(body)
    err = info.value
    assert err.__cause__ is None
    assert err.__context__ is None
    assert str(err) == "malformed callback body"
    assert secret_marker not in repr(err)
    assert secret_marker not in "".join(traceback.format_exception(err))


@pytest.mark.parametrize(
    "field",
    ["email_address", "email_address_status", "creation_date", "last_modification_date"],
)
def test_callback_missing_other_fields_is_tolerated(field: str) -> None:  # guard
    out = parse_callback(_without(field))
    assert out.id == "v-9"
    assert out.status == "COMPLETE"
    assert getattr(out, field) is None


def test_callback_with_only_id_and_status_is_tolerated() -> None:  # guard
    out = parse_callback({"id": "v-1", "status": "PENDING"})
    assert (out.id, out.status) == ("v-1", "PENDING")
    assert thaw(out.raw) == {"id": "v-1", "status": "PENDING"}
