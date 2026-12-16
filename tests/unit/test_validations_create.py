"""The create interface (mirrors the Node SDK).

* ``emailawesome.Callback(url, method="POST", headers=None)``: frozen dataclass.
* ``client.validations.create(email, callback=Callback(...), force_cache_refresh=False)``
  returns a Validation
  (POST /api/validations/email_validation, never retried).
* ``client.validations.get(id) -> Validation`` (GET, retried as safe, id URL-encoded).
* ``emailawesome.Validation``: frozen dataclass with ``id``, ``status``, ``email_address``,
  ``email_address_status``, ``creation_date``, ``last_modification_date`` and ``raw`` (the decoded
  wire dict, unknown fields kept); unknown status strings are kept as plain strings.
* ``emailawesome.is_final(status: str) -> bool``.
"""

from __future__ import annotations

import dataclasses
import json
import logging

import httpx
import pytest
import respx
from _thaw import thaw

from emailawesome import (
    Callback,
    ConnectionError,
    EmailAwesome,
    EmailAwesomeError,
    ServerError,
    TimeoutError,
    Validation,
    is_final,
)

KEY = "ea_live_SECRET_0123456789"
BASE = "https://api.emailawesome.com"
CREATE_URL = f"{BASE}/api/validations/email_validation"
CB_URL = "https://hooks.example.com/cb"

WIRE = {
    "id": "v-123",
    "status": "PENDING",
    "email_address": "jane@example.com",
    "email_address_status": "PENDING",
    "creation_date": "2026-11-01T10:00:00Z",
    "last_modification_date": "2026-11-01T10:00:01Z",
}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMAIL_AWESOME_API_KEY", raising=False)


def make(delays: list[float] | None = None) -> EmailAwesome:
    sink = delays if delays is not None else []
    return EmailAwesome(api_key=KEY, _sleep=sink.append, _random=lambda: 0.0)


def test_create_posts_snake_case_body_with_headers_passed_through() -> None:
    headers = {"Authorization": "Bearer abc", "X-Custom-Case": "KeepMe"}
    with respx.mock() as router:
        route = router.post(CREATE_URL).mock(return_value=httpx.Response(201, json=WIRE))
        with make() as client:
            out = client.validations.create(
                "jane@example.com",
                callback=Callback(url=CB_URL, method="PUT", headers=headers),
                force_cache_refresh=True,
            )
        assert route.call_count == 1
        assert json.loads(route.calls.last.request.content) == {
            "email": "jane@example.com",
            "results_callback": {"url": CB_URL, "method": "PUT", "headers": headers},
            "force_cache_refresh": True,
        }
    assert out.id == "v-123"


def test_create_defaults_method_post_and_force_cache_refresh_false() -> None:
    with respx.mock() as router:
        route = router.post(CREATE_URL).mock(return_value=httpx.Response(201, json=WIRE))
        with make() as client:
            client.validations.create("jane@example.com", callback=Callback(url=CB_URL))
        body = json.loads(route.calls.last.request.content)
    assert body["results_callback"]["url"] == CB_URL
    assert body["results_callback"]["method"] == "POST"
    assert body["force_cache_refresh"] is False


def test_create_returns_frozen_validation_dataclass() -> None:
    with respx.mock() as router:
        router.post(CREATE_URL).mock(return_value=httpx.Response(201, json=WIRE))
        with make() as client:
            out = client.validations.create("jane@example.com", callback=Callback(url=CB_URL))
    assert isinstance(out, Validation)
    assert dataclasses.is_dataclass(out)
    assert out.id == "v-123"
    assert out.status == "PENDING"
    assert out.email_address == "jane@example.com"
    assert out.email_address_status == "PENDING"
    assert out.creation_date == "2026-11-01T10:00:00Z"
    assert out.last_modification_date == "2026-11-01T10:00:01Z"
    assert thaw(out.raw) == WIRE
    with pytest.raises(dataclasses.FrozenInstanceError):
        out.id = "other"  # type: ignore[misc]


def test_create_preserves_unknown_fields_and_unknown_status() -> None:
    wire = {**WIRE, "status": "BRAND_NEW_STATE", "shiny_new_field": 42}
    with respx.mock() as router:
        router.post(CREATE_URL).mock(return_value=httpx.Response(201, json=wire))
        with make() as client:
            out = client.validations.create("jane@example.com", callback=Callback(url=CB_URL))
    assert out.status == "BRAND_NEW_STATE"
    assert out.raw["shiny_new_field"] == 42


def test_insufficient_credits_is_a_status_not_an_error() -> None:
    wire = {**WIRE, "status": "REJECTED_INSUFFICIENT_CREDITS"}
    with respx.mock() as router:
        router.post(CREATE_URL).mock(return_value=httpx.Response(201, json=wire))
        with make() as client:
            out = client.validations.create("jane@example.com", callback=Callback(url=CB_URL))
    assert out.status == "REJECTED_INSUFFICIENT_CREDITS"
    assert is_final(out.status) is True


def test_invalid_callback_method_rejected_locally_before_any_request() -> None:
    with respx.mock(assert_all_called=False) as router:
        route = router.route().mock(return_value=httpx.Response(201, json=WIRE))
        with make() as client, pytest.raises(EmailAwesomeError):
            client.validations.create(
                "jane@example.com", callback=Callback(url=CB_URL, method="TRACE")
            )
        assert route.call_count == 0


def test_create_never_retried_on_503() -> None:
    delays: list[float] = []
    with respx.mock() as router:
        route = router.post(CREATE_URL).mock(
            side_effect=[
                httpx.Response(503, json={"message": "unavailable"}),
                httpx.Response(201, json=WIRE),
            ]
        )
        with make(delays) as client, pytest.raises(ServerError) as info:
            client.validations.create("jane@example.com", callback=Callback(url=CB_URL))
        assert route.call_count == 1
    assert info.value.outcome_unknown is True
    assert delays == []


def test_create_never_retried_on_connect_error() -> None:
    with respx.mock() as router:
        route = router.post(CREATE_URL).mock(
            side_effect=[httpx.ConnectError("boom"), httpx.Response(201, json=WIRE)]
        )
        with make() as client, pytest.raises(ConnectionError) as info:
            client.validations.create("jane@example.com", callback=Callback(url=CB_URL))
        assert route.call_count == 1
    assert info.value.outcome_unknown is True


def test_get_500_is_server_error_with_outcome_unknown_false() -> None:
    with respx.mock() as router:
        router.route().mock(return_value=httpx.Response(500, json={"message": "boom"}))
        with make() as client, pytest.raises(ServerError) as info:
            client.validations.get("v-123")
    assert info.value.outcome_unknown is False


def test_get_url_encodes_id_and_returns_validation() -> None:
    with respx.mock() as router:
        route = router.route().mock(return_value=httpx.Response(200, json=WIRE))
        with make() as client:
            out = client.validations.get("a/b c?d")
        request = route.calls.last.request
    assert request.method == "GET"
    assert request.url.raw_path.split(b"?")[0] == b"/api/validations/email_validation/a%2Fb%20c%3Fd"
    assert isinstance(out, Validation)
    assert out.email_address_status == "PENDING"


def test_get_is_retried_as_safe() -> None:
    with respx.mock() as router:
        route = router.route().mock(
            side_effect=[httpx.Response(503, json={"message": "x"}), httpx.Response(200, json=WIRE)]
        )
        with make() as client:
            out = client.validations.get("v-123")
        assert route.call_count == 2
    assert out.id == "v-123"


@pytest.mark.parametrize(
    "status",
    [
        "COMPLETE",
        "FAILED",
        "FAILED_EXPIRED",
        "IN_PROGRESS_EXPIRED",
        "PENDING_EXPIRED",
        "REJECTED_INSUFFICIENT_CREDITS",
        "BILLING_EXPIRED",
    ],
)
def test_is_final_true(status: str) -> None:
    assert is_final(status) is True


@pytest.mark.parametrize(
    "status", ["PENDING_BILLING", "PENDING", "IN_PROGRESS", "SOMETHING_NEW", ""]
)
def test_is_final_false(status: str) -> None:
    assert is_final(status) is False


SECRETS = ["Bearer s3cr3t-value", "s3cr3t-value", "tok_abc123"]
ECHO = "rejected headers Authorization: Bearer s3cr3t-value X-Custom: tok_abc123"
LEAK_CASES: list[tuple[str, int, object]] = [
    (
        "400 KnownErrors",
        400,
        {"size": 1, "uuid": "u", "errors": [{"code": "c", "message": ECHO, "trace": "t"}]},
    ),
    (
        "409 KnownErrors",
        409,
        {"size": 1, "uuid": "u", "errors": [{"code": "c", "message": ECHO, "trace": ECHO}]},
    ),
    ("500 gateway message", 500, {"message": ECHO}),
    ("400 plain text", 400, ECHO),
    ("500 plain text", 500, ECHO),
]


@pytest.mark.parametrize(("_name", "status", "body"), LEAK_CASES, ids=[c[0] for c in LEAK_CASES])
def test_callback_header_secrets_never_leak(
    _name: str, status: int, body: object, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    headers = {"Authorization": "Bearer s3cr3t-value", "X-Custom": "tok_abc123"}
    response = (
        httpx.Response(status, text=body)
        if isinstance(body, str)
        else httpx.Response(status, json=body)
    )
    with respx.mock() as router:
        router.post(CREATE_URL).mock(return_value=response)
        with make() as client, pytest.raises(EmailAwesomeError) as info:
            client.validations.create(
                "jane@example.com", callback=Callback(url=CB_URL, headers=headers)
            )
    err = info.value
    surfaces = [str(err), repr(err), json.dumps(getattr(err, "body", None), default=str)]
    surfaces += [str(m) for m in getattr(err, "messages", [])]
    surfaces.append(caplog.text)
    surfaces += [r.getMessage() for r in caplog.records]
    for surface in surfaces:
        for secret in SECRETS:
            assert secret not in surface


def _surfaces(err: EmailAwesomeError) -> list[str]:
    out = [str(err), repr(err), json.dumps(getattr(err, "body", None), default=str)]
    out += [str(m) for m in getattr(err, "messages", [])]
    return out


@pytest.mark.parametrize("headers", [{"X-User": "smith"}, {"X-User": "john"}, {"X-Tenant": "corp"}])
def test_emails_redacted_before_secrets(headers: dict[str, str]) -> None:
    body = {
        "size": 1,
        "uuid": "u",
        "errors": [{"code": "c", "message": "Invalid email john.smith@corp.com", "trace": "t"}],
    }
    with respx.mock() as router:
        router.post(CREATE_URL).mock(return_value=httpx.Response(400, json=body))
        with make() as client, pytest.raises(EmailAwesomeError) as info:
            client.validations.create(
                "john.smith@corp.com", callback=Callback(url=CB_URL, headers=headers)
            )
    err = info.value
    assert str(err) == "HTTP 400: Invalid email [EMAIL]"
    for surface in _surfaces(err):
        for fragment in ("john", "corp.com", "smith"):
            assert fragment not in surface


def test_short_secrets_do_not_damage_structured_fields() -> None:
    body = {
        "size": 1,
        "uuid": "1f0c-aaaa-bbbb",
        "errors": [{"code": "E1001", "message": "bad token tok_long_secret", "trace": "t"}],
    }
    headers = {"X-Api-Version": "1", "X-Flag": "on", "X-Long": "tok_long_secret"}
    with respx.mock() as router:
        router.post(CREATE_URL).mock(return_value=httpx.Response(400, json=body))
        with make() as client, pytest.raises(EmailAwesomeError) as info:
            client.validations.create(
                "jane@example.com", callback=Callback(url=CB_URL, headers=headers)
            )
    err = info.value
    assert err.request_id == "1f0c-aaaa-bbbb"
    assert err.codes == ["E1001"]
    for surface in _surfaces(err):
        assert "tok_long_secret" not in surface


def test_non_str_header_value_rejected_locally_before_any_request() -> None:
    with respx.mock(assert_all_called=False) as router:
        route = router.route().mock(return_value=httpx.Response(201, json=WIRE))
        with make() as client, pytest.raises(EmailAwesomeError):
            client.validations.create(
                "jane@example.com",
                callback=Callback(url=CB_URL, headers={"X-N": 5}),  # type: ignore[dict-item]
            )
        assert route.call_count == 0


# -- timeout and 500 are outcome_unknown with exactly one call -------------------------------


def test_create_timeout_is_timeout_error_outcome_unknown_with_one_call() -> None:
    delays: list[float] = []
    with respx.mock() as router:
        route = router.post(CREATE_URL).mock(
            side_effect=[httpx.ReadTimeout("slow"), httpx.Response(201, json=WIRE)]
        )
        with make(delays) as client, pytest.raises(TimeoutError) as info:
            client.validations.create("jane@example.com", callback=Callback(url=CB_URL))
        assert route.call_count == 1
    assert info.value.outcome_unknown is True
    assert delays == []


def test_create_500_is_server_error_outcome_unknown_with_one_call() -> None:
    delays: list[float] = []
    with respx.mock() as router:
        route = router.post(CREATE_URL).mock(
            side_effect=[httpx.Response(500, json={"message": "boom"}), httpx.Response(201)]
        )
        with make(delays) as client, pytest.raises(ServerError) as info:
            client.validations.create("jane@example.com", callback=Callback(url=CB_URL))
        assert route.call_count == 1
    assert info.value.outcome_unknown is True
    assert delays == []


# -- the created Validation is pinned field by field, and scalar bodies are malformed (D10) --


def test_create_validation_is_pinned_field_by_field_including_both_dates() -> None:
    with respx.mock() as router:
        router.post(CREATE_URL).mock(return_value=httpx.Response(201, json=WIRE))
        with make() as client:
            out = client.validations.create("jane@example.com", callback=Callback(url=CB_URL))
    assert out.id == "v-123"
    assert out.status == "PENDING"
    assert out.email_address == "jane@example.com"
    assert out.email_address_status == "PENDING"
    assert out.creation_date == "2026-11-01T10:00:00Z"
    assert out.last_modification_date == "2026-11-01T10:00:01Z"
    assert thaw(out.raw) == WIRE


@pytest.mark.parametrize("content", [b'"x"', b"5", b"true", b"null", b"[]", b"0", b'""', b"[{}]"])
def test_create_scalar_or_array_body_is_malformed(content: bytes) -> None:
    with respx.mock() as router:
        router.post(CREATE_URL).mock(return_value=httpx.Response(201, content=content))
        with make() as client, pytest.raises(EmailAwesomeError) as info:
            client.validations.create("jane@example.com", callback=Callback(url=CB_URL))
    assert type(info.value).__name__ == "ApiError"
    assert getattr(info.value, "http_status", None) == 201
