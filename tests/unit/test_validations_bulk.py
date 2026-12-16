"""The bulk-create interface (mirrors the Node SDK).

* ``client.validations.create_bulk(emails, callback=Callback(...), contact_list_id=None)``
  returns a ``BulkValidationResult`` with ``accepted_validations`` (``Validation`` objects),
  ``rejected_validations`` (raw dicts) and ``raw``.
* POST /api/validations/email_validation_bulk; 1..200 emails checked locally; never retried;
  no chunking.
"""

from __future__ import annotations

import json
from collections.abc import Mapping

import httpx
import pytest
import respx
from _thaw import thaw

from emailawesome import (
    ApiError,
    BadRequestError,
    Callback,
    ConnectionError,
    EmailAwesome,
    EmailAwesomeError,
    RateLimitedError,
    ServerError,
    TimeoutError,
    Validation,
)

KEY = "ea_live_SECRET_0123456789"
BULK_URL = "https://api.emailawesome.com/api/validations/email_validation_bulk"
CB_URL = "https://hooks.example.com/cb"

WIRE_VALIDATION = {
    "id": "v-1",
    "status": "PENDING",
    "email_address": "a@example.com",
    "email_address_status": "PENDING",
    "creation_date": "2026-11-01T10:00:00Z",
    "last_modification_date": "2026-11-01T10:00:01Z",
}
WIRE = {
    "accepted_validations": [WIRE_VALIDATION],
    "rejected_validations": [{"validation": {"email_address": "b@example.com"}, "error": "nope"}],
}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMAIL_AWESOME_API_KEY", raising=False)


def make(delays: list[float] | None = None) -> EmailAwesome:
    sink = delays if delays is not None else []
    return EmailAwesome(api_key=KEY, _sleep=sink.append, _random=lambda: 0.0)


def emails(n: int) -> list[str]:
    return [f"user{i}@example.com" for i in range(n)]


def test_posts_body_with_callback_headers_unchanged() -> None:
    headers = {"Authorization": "Bearer abc", "X-Custom-Case": "KeepMe"}
    with respx.mock() as router:
        route = router.post(BULK_URL).mock(return_value=httpx.Response(201, json=WIRE))
        with make() as client:
            client.validations.create_bulk(
                ["a@example.com", "b@example.com"],
                callback=Callback(url=CB_URL, method="PUT", headers=headers),
                contact_list_id="list-1",
            )
        assert route.call_count == 1
        request = route.calls.last.request
        assert request.method == "POST"
        assert request.url.path == "/api/validations/email_validation_bulk"
        assert json.loads(request.content) == {
            "emails": ["a@example.com", "b@example.com"],
            "results_callback": {"url": CB_URL, "method": "PUT", "headers": headers},
            "contact_list_id": "list-1",
        }


def test_omits_contact_list_id_when_absent() -> None:
    with respx.mock() as router:
        route = router.post(BULK_URL).mock(return_value=httpx.Response(201, json=WIRE))
        with make() as client:
            client.validations.create_bulk(["a@example.com"], callback=Callback(url=CB_URL))
        body = json.loads(route.calls.last.request.content)
    assert "contact_list_id" not in body
    assert body["results_callback"] == {"url": CB_URL, "method": "POST"}


def test_result_exposes_accepted_rejected_and_raw() -> None:
    with respx.mock() as router:
        router.post(BULK_URL).mock(return_value=httpx.Response(201, json=WIRE))
        with make() as client:
            out = client.validations.create_bulk(["a@example.com"], callback=Callback(url=CB_URL))
    assert len(out.accepted_validations) == 1
    first = out.accepted_validations[0]
    assert isinstance(first, Validation)
    assert first.id == "v-1"
    assert first.status == "PENDING"
    assert first.email_address == "a@example.com"
    assert first.email_address_status == "PENDING"
    assert thaw(out.rejected_validations) == WIRE["rejected_validations"]
    assert isinstance(out.rejected_validations[0], Mapping)
    assert thaw(out.raw) == WIRE


def test_tolerates_unknown_fields_and_open_enum_values() -> None:
    wire = {
        **WIRE,
        "accepted_validations": [{**WIRE_VALIDATION, "status": "BRAND_NEW", "shiny": 42}],
        "extra_top_level": True,
    }
    with respx.mock() as router:
        router.post(BULK_URL).mock(return_value=httpx.Response(201, json=wire))
        with make() as client:
            out = client.validations.create_bulk(["a@example.com"], callback=Callback(url=CB_URL))
    assert out.accepted_validations[0].status == "BRAND_NEW"
    assert out.accepted_validations[0].raw["shiny"] == 42
    assert out.raw["extra_top_level"] is True


@pytest.mark.parametrize("n", [0, 201])
def test_bad_email_count_rejected_locally_with_no_request(n: int) -> None:
    with respx.mock(assert_all_called=False) as router:
        route = router.route().mock(return_value=httpx.Response(201, json=WIRE))
        with make() as client, pytest.raises(BadRequestError):
            client.validations.create_bulk(emails(n), callback=Callback(url=CB_URL))
        assert route.call_count == 0


def test_exactly_200_emails_is_one_request_without_chunking() -> None:
    with respx.mock() as router:
        route = router.post(BULK_URL).mock(return_value=httpx.Response(201, json=WIRE))
        with make() as client:
            client.validations.create_bulk(emails(200), callback=Callback(url=CB_URL))
        assert route.call_count == 1
        assert len(json.loads(route.calls.last.request.content)["emails"]) == 200


def test_invalid_callback_method_rejected_locally_before_any_request() -> None:
    with respx.mock(assert_all_called=False) as router:
        route = router.route().mock(return_value=httpx.Response(201, json=WIRE))
        with make() as client, pytest.raises(EmailAwesomeError):
            client.validations.create_bulk(
                ["a@example.com"], callback=Callback(url=CB_URL, method="TRACE")
            )
        assert route.call_count == 0


def test_400_known_errors_maps_to_bad_request_with_codes_messages_request_id() -> None:
    body = {
        "size": 2,
        "uuid": "req-77",
        "errors": [
            {"code": "bulk_limit", "message": "Too many", "trace": "t1"},
            {"code": "invalid_email", "message": "Bad email", "trace": "t2"},
        ],
    }
    with respx.mock() as router:
        router.post(BULK_URL).mock(return_value=httpx.Response(400, json=body))
        with make() as client, pytest.raises(BadRequestError) as info:
            client.validations.create_bulk(["a@example.com"], callback=Callback(url=CB_URL))
    err = info.value
    assert err.codes == ["bulk_limit", "invalid_email"]
    assert err.messages == ["Too many", "Bad email"]
    assert err.request_id == "req-77"


@pytest.mark.parametrize("status", [429, 502, 503, 504])
def test_never_retried_on_status(status: int) -> None:
    delays: list[float] = []
    expected = RateLimitedError if status == 429 else ServerError
    with respx.mock() as router:
        route = router.post(BULK_URL).mock(
            side_effect=[
                httpx.Response(status, json={"message": "x"}),
                httpx.Response(201, json=WIRE),
            ]
        )
        with make(delays) as client, pytest.raises(expected) as info:
            client.validations.create_bulk(["a@example.com"], callback=Callback(url=CB_URL))
        assert route.call_count == 1
    if status != 429:
        assert info.value.outcome_unknown is True
    assert delays == []


def test_never_retried_on_connect_error() -> None:
    with respx.mock() as router:
        route = router.post(BULK_URL).mock(
            side_effect=[httpx.ConnectError("boom"), httpx.Response(201, json=WIRE)]
        )
        with make() as client, pytest.raises(ConnectionError) as info:
            client.validations.create_bulk(["a@example.com"], callback=Callback(url=CB_URL))
        assert route.call_count == 1
    assert info.value.outcome_unknown is True


def test_callback_header_value_echoed_in_error_body_is_redacted() -> None:
    body = {
        "size": 1,
        "uuid": "u",
        "errors": [{"code": "c", "message": "saw s3cr3t-value here", "trace": "t"}],
    }
    with respx.mock() as router:
        router.post(BULK_URL).mock(return_value=httpx.Response(400, json=body))
        with make() as client, pytest.raises(BadRequestError) as info:
            client.validations.create_bulk(
                ["a@example.com"],
                callback=Callback(url=CB_URL, headers={"X-Custom": "s3cr3t-value"}),
            )
    err = info.value
    assert err.messages == ["saw [REDACTED] here"]
    assert str(err) == "HTTP 400: saw [REDACTED] here"


# -- timeout and 500 are outcome_unknown with exactly one call -------------------------------


def test_timeout_is_timeout_error_outcome_unknown_with_one_call() -> None:
    delays: list[float] = []
    with respx.mock() as router:
        route = router.post(BULK_URL).mock(
            side_effect=[httpx.ReadTimeout("slow"), httpx.Response(201, json=WIRE)]
        )
        with make(delays) as client, pytest.raises(TimeoutError) as info:
            client.validations.create_bulk(["a@example.com"], callback=Callback(url=CB_URL))
        assert route.call_count == 1
    assert info.value.outcome_unknown is True
    assert delays == []


def test_500_is_server_error_outcome_unknown_with_one_call() -> None:
    delays: list[float] = []
    with respx.mock() as router:
        route = router.post(BULK_URL).mock(
            side_effect=[httpx.Response(500, json={"message": "boom"}), httpx.Response(201)]
        )
        with make(delays) as client, pytest.raises(ServerError) as info:
            client.validations.create_bulk(["a@example.com"], callback=Callback(url=CB_URL))
        assert route.call_count == 1
    assert info.value.outcome_unknown is True
    assert delays == []


# -- callback header values never leave create_bulk in message, messages, body or repr -------

HEADER_SECRET = "s3cr3t-hdr-value-9F2"


def _echo_bodies() -> list[tuple[int, object]]:
    errors = {
        "size": 1,
        "uuid": "u",
        "errors": [
            {"code": "c", "message": f"saw {HEADER_SECRET} here", "trace": f"t-{HEADER_SECRET}"}
        ],
    }
    return [
        (400, errors),
        (409, errors),
        (500, {"message": f"saw {HEADER_SECRET}"}),
        (400, f"plain {HEADER_SECRET}"),
    ]


@pytest.mark.parametrize(("status", "body"), _echo_bodies())
def test_header_value_absent_from_message_messages_body_and_repr(status: int, body: object) -> None:
    response = (
        httpx.Response(status, text=body)
        if isinstance(body, str)
        else httpx.Response(status, json=body)
    )
    with respx.mock() as router:
        router.post(BULK_URL).mock(return_value=response)
        with make() as client, pytest.raises(EmailAwesomeError) as info:
            client.validations.create_bulk(
                ["a@example.com"],
                callback=Callback(url=CB_URL, headers={"Authorization": HEADER_SECRET}),
            )
    err = info.value
    surfaces = [str(err), repr(err), json.dumps(getattr(err, "body", None), default=str)]
    surfaces += [str(m) for m in getattr(err, "messages", [])]
    surfaces.append(repr(getattr(err, "messages", [])))
    assert all(HEADER_SECRET not in surface for surface in surfaces)
    assert "[REDACTED]" in " ".join(surfaces)


def test_callback_repr_hides_header_values_and_url() -> None:
    callback = Callback(url=CB_URL, headers={"Authorization": HEADER_SECRET})
    assert HEADER_SECRET not in repr(callback)
    assert CB_URL not in repr(callback)


# -- the accepted Validation is pinned field by field ----------------------------------------


def test_accepted_validation_is_pinned_field_by_field_including_both_dates() -> None:
    with respx.mock() as router:
        router.post(BULK_URL).mock(return_value=httpx.Response(201, json=WIRE))
        with make() as client:
            out = client.validations.create_bulk(["a@example.com"], callback=Callback(url=CB_URL))
    first = out.accepted_validations[0]
    assert first.id == "v-1"
    assert first.status == "PENDING"
    assert first.email_address == "a@example.com"
    assert first.email_address_status == "PENDING"
    assert first.creation_date == "2026-11-01T10:00:00Z"
    assert first.last_modification_date == "2026-11-01T10:00:01Z"
    assert thaw(first.raw) == WIRE_VALIDATION


# -- rejected elements, with a valid accepted list present (D10) -----------------------------


@pytest.mark.parametrize("element", ["x", None, 4, [1], True])
def test_non_object_rejected_element_is_malformed_even_with_valid_accepted(element: object) -> None:
    wire = {"accepted_validations": [WIRE_VALIDATION], "rejected_validations": [element]}
    with respx.mock() as router:
        router.post(BULK_URL).mock(return_value=httpx.Response(201, json=wire))
        with make() as client, pytest.raises(ApiError) as info:
            client.validations.create_bulk(["a@example.com"], callback=Callback(url=CB_URL))
    assert type(info.value) is ApiError
    assert info.value.http_status == 201
    assert info.value.__cause__ is None
    assert info.value.__context__ is None


def test_null_rejected_validations_is_empty_with_valid_accepted() -> None:
    wire = {"accepted_validations": [WIRE_VALIDATION], "rejected_validations": None}
    with respx.mock() as router:
        router.post(BULK_URL).mock(return_value=httpx.Response(201, json=wire))
        with make() as client:
            out = client.validations.create_bulk(["a@example.com"], callback=Callback(url=CB_URL))
    assert out.rejected_validations == ()
    assert len(out.accepted_validations) == 1


@pytest.mark.parametrize("falsy", [0, 0.0, "", False, {}])
@pytest.mark.parametrize("key", ["rejected_validations", "accepted_validations"])
def test_falsy_non_null_non_list_is_malformed_not_empty(key: str, falsy: object) -> None:
    wire: dict[str, object] = {
        "accepted_validations": [WIRE_VALIDATION],
        "rejected_validations": [],
        key: falsy,
    }
    with respx.mock() as router:
        router.post(BULK_URL).mock(return_value=httpx.Response(201, json=wire))
        with make() as client, pytest.raises(ApiError) as info:
            client.validations.create_bulk(["a@example.com"], callback=Callback(url=CB_URL))
    assert type(info.value) is ApiError


@pytest.mark.parametrize("content", [b'"x"', b"5", b"true", b"null", b"[]", b"0", b'""'])
def test_scalar_or_array_bulk_body_is_malformed(content: bytes) -> None:
    with respx.mock() as router:
        router.post(BULK_URL).mock(return_value=httpx.Response(201, content=content))
        with make() as client, pytest.raises(ApiError) as info:
            client.validations.create_bulk(["a@example.com"], callback=Callback(url=CB_URL))
    assert type(info.value) is ApiError
    assert info.value.http_status == 201
