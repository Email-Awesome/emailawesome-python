"""The interface in ``src/emailawesome/realtime.py`` must implement ``client.realtime``.

Pinned API (mirrors the Node and Java SDKs):

* ``emailawesome.realtime.Realtime`` (module ``emailawesome/realtime.py``), reachable as
  ``client.realtime``; also exported from the package root with ``RealtimeResult`` and ``MxRecord``.
* ``client.realtime.validate(email: str, extended: bool = False) -> RealtimeResult``
  - standard: POST /api/validations/email_validation/realtime/direct, client timeout 15 s;
    extended: POST .../realtime/direct/extended, client timeout 40 s. Body is exactly
    ``{"email_address": email}``. The timeout reaches httpx as the per-request timeout
    (``request.extensions["timeout"]``, all four phases) and is independent of the client default.
  - never retried (``safe=False``): 429/502/503/504 and connection errors give one request.
  - local validation, before any request: a blank or non-``str`` email, or a non-``bool``
    ``extended``, raises ``BadRequestError``.
  - the email never appears in any error (message, repr, body, cause or context).
  - a malformed 2xx body (not a JSON object) raises ``ApiError`` without body text and cause.
* ``RealtimeResult`` (frozen dataclass): ``email_address``, ``status``, ``classification``
  (open, kept as raw ``str``), ``mx_records`` (``list[MxRecord]``, ``[]`` when absent),
  ``validator``, ``domain``, ``root_domain``, ``inferred_email_provider`` (``str | None``),
  ``ips`` (``list[str]``, ``[]`` when absent), ``raw`` (the wire dict, unknown fields kept).
  ``MxRecord`` (frozen dataclass): ``pref`` (``int | None``), ``hostname`` (``str | None``).
* The class docstring of ``Realtime`` and the docstring of ``Realtime.validate`` both contain
  "Faster, but may be less conclusive than async validation. Use async validation when accuracy
  matters."
"""

from __future__ import annotations

import dataclasses
import inspect
import json
from typing import Any

import httpx
import pytest
import respx
from _thaw import thaw

import emailawesome
from emailawesome import (
    ApiError,
    BadRequestError,
    ConnectionError,
    EmailAwesome,
    RateLimitedError,
    ServerError,
    TimeoutError,
)

KEY = "ea_live_SECRET_0123456789"
EMAIL = "jane.secret@example.com"
BASE = "https://api.emailawesome.com"
DIRECT = f"{BASE}/api/validations/email_validation/realtime/direct"
EXTENDED = f"{DIRECT}/extended"
BODY_MARKER = "BODY-MARKER-do-not-leak"
CAVEAT = (
    "Faster, but may be less conclusive than async validation. "
    "Use async validation when accuracy matters."
)

WIRE: dict[str, Any] = {
    "email_address": EMAIL,
    "status": "COMPLETE",
    "classification": "VALID",
    "mx_records": [
        {"pref": 10, "hostname": "mx1.example.com"},
        {"pref": 20, "hostname": "mx2.example.com"},
    ],
    "validator": "smtp",
    "domain": "example.com",
    "root_domain": "example.com",
    "inferred_email_provider": "google",
    "ips": ["1.2.3.4", "5.6.7.8"],
}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMAIL_AWESOME_API_KEY", raising=False)


def make(delays: list[float] | None = None, **kw: Any) -> EmailAwesome:
    sink = delays if delays is not None else []
    return EmailAwesome(api_key=KEY, _sleep=sink.append, _random=lambda: 0.0, **kw)


# -- requests ------------------------------------------------------------------------------------


def test_standard_posts_to_direct_with_exact_body() -> None:
    with respx.mock() as router:
        route = router.route().mock(return_value=httpx.Response(200, json=WIRE))
        with make() as client:
            client.realtime.validate(EMAIL)
        request = route.calls.last.request
    assert route.call_count == 1
    assert request.method == "POST"
    assert str(request.url) == DIRECT
    assert request.headers["x-api-key"] == KEY
    assert request.headers["content-type"] == "application/json"
    assert json.loads(request.content) == {"email_address": EMAIL}


def test_extended_false_is_standard() -> None:
    with respx.mock() as router:
        route = router.route().mock(return_value=httpx.Response(200, json=WIRE))
        with make() as client:
            client.realtime.validate(EMAIL, extended=False)
        assert str(route.calls.last.request.url) == DIRECT


def test_extended_posts_to_direct_extended_with_exact_body() -> None:
    with respx.mock() as router:
        route = router.route().mock(return_value=httpx.Response(200, json=WIRE))
        with make() as client:
            client.realtime.validate(EMAIL, extended=True)
        request = route.calls.last.request
    assert route.call_count == 1
    assert request.method == "POST"
    assert str(request.url) == EXTENDED
    assert json.loads(request.content) == {"email_address": EMAIL}


# -- client timeouts -----------------------------------------------------------------------------


def _timeouts_seen(client: EmailAwesome, **call: Any) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    def capture(request: httpx.Request) -> httpx.Response:
        seen.update(request.extensions["timeout"])
        return httpx.Response(200, json=WIRE)

    with respx.mock() as router:
        router.route().mock(side_effect=capture)
        client.realtime.validate(EMAIL, **call)
    return seen


@pytest.mark.parametrize(
    ("call", "seconds"),
    [pytest.param({}, 15.0, id="standard"), pytest.param({"extended": True}, 40.0, id="extended")],
)
@pytest.mark.parametrize("client_default", [0.2, 30.0, 120.0])
def test_per_call_timeout_is_independent_of_the_client_default(
    call: dict[str, Any], seconds: float, client_default: float
) -> None:
    with make(timeout=client_default) as client:
        seen = _timeouts_seen(client, **call)
    assert seen == {"connect": seconds, "read": seconds, "write": seconds, "pool": seconds}


def test_other_operations_keep_the_client_default_timeout() -> None:
    seen: dict[str, Any] = {}

    def capture(request: httpx.Request) -> httpx.Response:
        seen.update(request.extensions["timeout"])
        return httpx.Response(200, json={"id": "v-1", "status": "PENDING"})

    with respx.mock() as router, make(timeout=7.0) as client:
        router.route().mock(side_effect=capture)
        client.validations.get("v-1")
    assert seen == {"connect": 7.0, "read": 7.0, "write": 7.0, "pool": 7.0}


@pytest.mark.parametrize("call", [{}, {"extended": True}])
def test_timeout_raises_timeout_error_once_without_the_email(call: dict[str, Any]) -> None:
    delays: list[float] = []
    with respx.mock() as router:
        route = router.route().mock(side_effect=httpx.ReadTimeout(f"timed out for {EMAIL}"))
        with make(delays, max_retries=3) as client, pytest.raises(TimeoutError) as info:
            client.realtime.validate(EMAIL, **call)
        assert route.call_count == 1
    err = info.value
    assert not isinstance(err, ConnectionError)
    assert delays == []
    for text in (str(err), repr(err)):
        assert EMAIL not in text
        assert "jane.secret" not in text
    assert err.__cause__ is None
    assert err.__context__ is None


# -- never retried -------------------------------------------------------------------------------


@pytest.mark.parametrize("extended", [False, True])
@pytest.mark.parametrize("status", [429, 502, 503, 504])
def test_transient_statuses_make_exactly_one_request(status: int, extended: bool) -> None:
    delays: list[float] = []
    with respx.mock() as router:
        route = router.route().mock(
            side_effect=[
                httpx.Response(status, json={"message": "x"}),
                httpx.Response(200, json=WIRE),
            ]
        )
        with make(delays, max_retries=3) as client, pytest.raises(ApiError) as info:
            client.realtime.validate(EMAIL, extended=extended)
        assert route.call_count == 1
    assert isinstance(info.value, RateLimitedError if status == 429 else ServerError)
    assert delays == []


@pytest.mark.parametrize("extended", [False, True])
def test_connection_error_makes_exactly_one_request(extended: bool) -> None:
    delays: list[float] = []
    with respx.mock() as router:
        route = router.route().mock(
            side_effect=[httpx.ConnectError(f"refused {EMAIL}"), httpx.Response(200, json=WIRE)]
        )
        with make(delays, max_retries=3) as client, pytest.raises(ConnectionError) as info:
            client.realtime.validate(EMAIL, extended=extended)
        assert route.call_count == 1
    err = info.value
    assert delays == []
    for text in (str(err), repr(err)):
        assert EMAIL not in text
        assert "jane.secret" not in text
    assert err.__cause__ is None
    assert err.__context__ is None


# -- result --------------------------------------------------------------------------------------


def test_result_is_typed_with_every_field() -> None:
    with respx.mock() as router:
        router.route().mock(return_value=httpx.Response(200, json=WIRE))
        with make() as client:
            out = client.realtime.validate(EMAIL)
    assert isinstance(out, emailawesome.RealtimeResult)
    assert dataclasses.is_dataclass(out)
    assert out.email_address == EMAIL
    assert out.status == "COMPLETE"
    assert out.classification == "VALID"
    assert tuple(out.mx_records) == (
        emailawesome.MxRecord(pref=10, hostname="mx1.example.com"),
        emailawesome.MxRecord(pref=20, hostname="mx2.example.com"),
    )
    assert out.validator == "smtp"
    assert out.domain == "example.com"
    assert out.root_domain == "example.com"
    assert out.inferred_email_provider == "google"
    assert tuple(out.ips) == ("1.2.3.4", "5.6.7.8")
    assert thaw(out.raw) == WIRE


def test_absent_fields_are_none_or_empty_and_unknown_fields_stay_in_raw() -> None:
    with respx.mock() as router:
        router.route().mock(
            return_value=httpx.Response(200, json={"status": "COMPLETE", "future_field": {"a": 1}})
        )
        with make() as client:
            out = client.realtime.validate(EMAIL, extended=True)
    assert out.status == "COMPLETE"
    assert out.email_address is None
    assert out.classification is None
    assert tuple(out.mx_records) == ()
    assert tuple(out.ips) == ()
    assert out.validator is None
    assert thaw(out.raw["future_field"]) == {"a": 1}


def test_unknown_status_and_classification_stay_raw_strings() -> None:
    with respx.mock() as router:
        router.route().mock(
            return_value=httpx.Response(
                200, json={"status": "BRAND_NEW_STATUS", "classification": "SOMETHING_ELSE"}
            )
        )
        with make() as client:
            out = client.realtime.validate(EMAIL)
    assert type(out.status) is str
    assert out.status == "BRAND_NEW_STATUS"
    assert type(out.classification) is str
    assert out.classification == "SOMETHING_ELSE"


def test_a_server_side_timeout_status_is_a_result_not_an_error() -> None:
    with respx.mock() as router:
        router.route().mock(
            return_value=httpx.Response(200, json={"email_address": EMAIL, "status": "TIMEOUT"})
        )
        with make() as client:
            out = client.realtime.validate(EMAIL)
    assert out.status == "TIMEOUT"


# -- errors --------------------------------------------------------------------------------------


@pytest.mark.parametrize("extended", [False, True])
def test_400_known_errors_is_bad_request_with_the_email_redacted(extended: bool) -> None:
    body = {
        "size": 1,
        "uuid": "u-1",
        "errors": [{"code": "INVALID_EMAIL", "message": f"{EMAIL} is not valid"}],
    }
    with respx.mock() as router:
        route = router.route().mock(return_value=httpx.Response(400, json=body))
        with make() as client, pytest.raises(BadRequestError) as info:
            client.realtime.validate(EMAIL, extended=extended)
        assert route.call_count == 1
    err = info.value
    assert err.http_status == 400
    assert err.codes == ["INVALID_EMAIL"]
    assert err.request_id == "u-1"
    assert err.messages == ["[EMAIL] is not valid"]
    for text in (str(err), repr(err), json.dumps(err.body), repr(err.messages)):
        assert EMAIL not in text
        assert "jane.secret" not in text


# -- local validation ----------------------------------------------------------------------------


@pytest.mark.parametrize("email", ["", "   ", None, 42, b"jane@example.com", ["a@b.co"]])
def test_blank_or_non_str_email_is_rejected_locally(email: Any) -> None:
    with respx.mock(assert_all_called=False) as router:
        route = router.route().mock(return_value=httpx.Response(200, json=WIRE))
        with make() as client, pytest.raises(BadRequestError):
            client.realtime.validate(email)
        assert route.call_count == 0


@pytest.mark.parametrize("extended", ["yes", 1, 0, None, "true"])
def test_non_bool_extended_is_rejected_locally(extended: Any) -> None:
    with respx.mock(assert_all_called=False) as router:
        route = router.route().mock(return_value=httpx.Response(200, json=WIRE))
        with make() as client, pytest.raises(BadRequestError) as info:
            client.realtime.validate(EMAIL, extended=extended)
        assert route.call_count == 0
    assert "jane.secret" not in str(info.value)


# -- malformed 2xx bodies ------------------------------------------------------------------------

MALFORMED = [
    pytest.param("42", id="scalar-number"),
    pytest.param(f'"{BODY_MARKER}"', id="scalar-string"),
    pytest.param(f'["{BODY_MARKER}"]', id="array"),
    pytest.param("null", id="null"),
    pytest.param(f"not json {BODY_MARKER}", id="non-json"),
]


@pytest.mark.parametrize("extended", [False, True])
@pytest.mark.parametrize("content", MALFORMED)
def test_malformed_2xx_body_raises_api_error_without_body_text_or_cause(
    content: str, extended: bool
) -> None:
    with respx.mock() as router:
        router.route().mock(return_value=httpx.Response(200, content=content))
        with make() as client, pytest.raises(ApiError) as info:
            client.realtime.validate(EMAIL, extended=extended)
    err = info.value
    assert err.__cause__ is None
    assert err.__context__ is None
    for text in (str(err), repr(err), repr(err.body), repr(err.messages)):
        assert BODY_MARKER not in text
        assert "jane.secret" not in text


# -- the accuracy caveat -------------------------------------------------------------------------


def _doc(obj: object) -> str:
    return " ".join((inspect.getdoc(obj) or "").split())


def test_class_and_validate_docstrings_carry_the_exact_caveat() -> None:
    from emailawesome.realtime import Realtime

    assert CAVEAT in _doc(Realtime)
    assert CAVEAT in _doc(Realtime.validate)
    with make() as client:
        assert isinstance(client.realtime, Realtime)


# -- the blank rule is Unicode White_Space exactly ------------------------------------------


@pytest.mark.parametrize("extended", [False, True])
def test_u0085_is_blank_and_rejected_locally(extended: bool) -> None:
    with respx.mock(assert_all_called=False) as router:
        route = router.route().mock(return_value=httpx.Response(200, json=WIRE))
        with make() as client, pytest.raises(BadRequestError):
            client.realtime.validate("\u0085", extended=extended)
        assert route.call_count == 0


@pytest.mark.parametrize("email", ["\u001c", "\u001f", " \u001d ", "\ufeff", "\u200b"])
@pytest.mark.parametrize("extended", [False, True])
def test_non_white_space_is_not_blank_and_is_sent(email: str, extended: bool) -> None:
    with respx.mock() as router:
        route = router.route().mock(return_value=httpx.Response(200, json=WIRE))
        with make() as client:
            client.realtime.validate(email, extended=extended)
        assert route.call_count == 1
        assert json.loads(route.calls.last.request.content) == {"email_address": email}


# -- the input is redacted from errors even when it is not an address ----------------

NOT_AN_ADDRESS = "plainly-not-an-address-77"


@pytest.mark.parametrize("extended", [False, True])
@pytest.mark.parametrize(
    ("status", "body"),
    [
        (
            400,
            {"size": 1, "uuid": "u", "errors": [{"code": "c", "message": f"bad {NOT_AN_ADDRESS}"}]},
        ),
        (500, {"message": f"bad {NOT_AN_ADDRESS}"}),
        (400, f"bad {NOT_AN_ADDRESS}"),
    ],
)
def test_non_address_input_is_redacted_from_every_error_surface(
    status: int, body: object, extended: bool
) -> None:
    response = (
        httpx.Response(status, text=body)
        if isinstance(body, str)
        else httpx.Response(status, json=body)
    )
    with respx.mock() as router:
        router.route().mock(return_value=response)
        with make() as client, pytest.raises(ApiError) as info:
            client.realtime.validate(NOT_AN_ADDRESS, extended=extended)
    err = info.value
    surfaces = [str(err), repr(err), json.dumps(getattr(err, "body", None), default=str)]
    surfaces += [str(m) for m in getattr(err, "messages", [])]
    assert all(NOT_AN_ADDRESS not in surface for surface in surfaces)


# -- integral numbers are judged by value; priority range matches pref (32-bit) -------------


def _mx_body(mx: str) -> bytes:
    return b'{"status": "COMPLETE", "mx_records": [' + mx.encode() + b"]}"


@pytest.mark.parametrize("spelling", ["10.0", "1e1", "1E1", "10.00", "100e-1"])
@pytest.mark.parametrize("field_name", ["pref", "priority"])
def test_integral_float_pref_and_priority_are_valid_by_value(
    spelling: str, field_name: str
) -> None:
    body = _mx_body(f'{{"{field_name}": {spelling}, "hostname": "mx.example.com"}}')
    with respx.mock() as router:
        router.route().mock(return_value=httpx.Response(200, content=body))
        with make() as client:
            out = client.realtime.validate(EMAIL)
    value = getattr(out.mx_records[0], field_name)
    assert value == 10
    assert type(value) is int


@pytest.mark.parametrize(
    "spelling", ["10.5", "1e400", "-1e400", "NaN", "true", '"10"', "2147483648.0", "1e10"]
)
@pytest.mark.parametrize("field_name", ["pref", "priority"])
def test_non_integral_or_out_of_range_pref_and_priority_are_malformed(
    spelling: str, field_name: str
) -> None:
    body = _mx_body(f'{{"{field_name}": {spelling}, "hostname": "mx.example.com"}}')
    with respx.mock() as router:
        router.route().mock(return_value=httpx.Response(200, content=body))
        with make() as client, pytest.raises(ApiError) as info:
            client.realtime.validate(EMAIL)
    assert type(info.value) is ApiError


@pytest.mark.parametrize("value", [2**31 - 1, -(2**31)])
@pytest.mark.parametrize("field_name", ["pref", "priority"])
def test_pref_and_priority_accept_the_32_bit_bounds(value: int, field_name: str) -> None:
    body = _mx_body(f'{{"{field_name}": {value}}}')
    with respx.mock() as router:
        router.route().mock(return_value=httpx.Response(200, content=body))
        with make() as client:
            out = client.realtime.validate(EMAIL)
    assert getattr(out.mx_records[0], field_name) == value


@pytest.mark.parametrize("value", [2**31, -(2**31) - 1, 2**63])
def test_priority_beyond_32_bit_is_malformed_like_pref(value: int) -> None:
    body = _mx_body(f'{{"priority": {value}}}')
    with respx.mock() as router:
        router.route().mock(return_value=httpx.Response(200, content=body))
        with make() as client, pytest.raises(ApiError):
            client.realtime.validate(EMAIL)


# -- null optional lists are empty; any other wrong type is malformed ---------------


@pytest.mark.parametrize("key", ["mx_records", "ips"])
def test_null_optional_list_is_empty(key: str) -> None:
    with respx.mock() as router:
        router.route().mock(return_value=httpx.Response(200, json={**WIRE, key: None}))
        with make() as client:
            out = client.realtime.validate(EMAIL)
    assert getattr(out, key) == ()


@pytest.mark.parametrize("falsy", [False, 0, 0.0, "", {}])
@pytest.mark.parametrize("key", ["mx_records", "ips"])
def test_falsy_non_null_optional_list_is_malformed_not_empty(key: str, falsy: Any) -> None:
    with respx.mock() as router:
        router.route().mock(return_value=httpx.Response(200, json={**WIRE, key: falsy}))
        with make() as client, pytest.raises(ApiError) as info:
            client.realtime.validate(EMAIL)
    assert type(info.value) is ApiError
