"""Bare str emails, Callback repr secrecy, malformed 2xx bodies."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from emailawesome import BadRequestError, Callback, EmailAwesome, EmailAwesomeError

KEY = "ea_live_SECRET_0123456789"
BULK_URL = "https://api.emailawesome.com/api/validations/email_validation_bulk"
SINGLE_URL = "https://api.emailawesome.com/api/validations/email_validation"
CB_URL = "https://hooks.example.com/cb"
SECRET = "s3cret-token-value"
BODY_MARKER = "BODY-MARKER-do-not-leak"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMAIL_AWESOME_API_KEY", raising=False)


def make() -> EmailAwesome:
    return EmailAwesome(api_key=KEY, _sleep=lambda _s: None, _random=lambda: 0.0)


@pytest.mark.parametrize("value", ["john@acme.com", "x" * 201, "x" * 5])
def test_bare_str_emails_rejected_locally_with_no_request(value: str) -> None:
    with respx.mock(assert_all_called=False) as router:
        route = router.route().mock(return_value=httpx.Response(201, json={}))
        with make() as client, pytest.raises(BadRequestError):
            client.validations.create_bulk(value, callback=Callback(url=CB_URL))  # type: ignore[arg-type]
        assert route.call_count == 0


@pytest.mark.parametrize(
    "value",
    [iter(["a@b.co"]), (x for x in ["a@b.co"]), 5, None],
    ids=["iterator", "generator", "int", "none"],
)
def test_non_sized_emails_are_rejected_locally_with_no_request(value: object) -> None:
    with respx.mock(assert_all_called=False) as router:
        route = router.route().mock(return_value=httpx.Response(201, json={}))
        with make() as client, pytest.raises(BadRequestError):
            client.validations.create_bulk(value, callback=Callback(url=CB_URL))  # type: ignore[arg-type]
        assert route.call_count == 0


@pytest.mark.parametrize("render", [repr, str])
def test_callback_repr_hides_header_values_and_url(render: object) -> None:
    cb = Callback(
        url=f"{CB_URL}?token=qs-secret-123",
        method="PUT",
        headers={"X-Auth": SECRET, "X-Other": "another-value"},
    )
    text = render(cb)  # type: ignore[operator]
    assert SECRET not in text
    assert "another-value" not in text
    assert "qs-secret-123" not in text
    assert "token=" not in text
    assert "hooks.example.com" not in text
    # Java format: Callback{method=PUT, headers=2 (values hidden)}
    assert text == "Callback(method='PUT', headers=2 (values hidden))"


def test_callback_repr_without_headers_counts_zero() -> None:
    assert repr(Callback(url=CB_URL)) == "Callback(method='POST', headers=0 (values hidden))"


MALFORMED = [
    pytest.param(f"not json {BODY_MARKER}", id="non-json"),
    pytest.param(f'["{BODY_MARKER}"]', id="json-array"),
    pytest.param(f'{{"accepted_validations": "{BODY_MARKER}"}}', id="accepted-not-list"),
]


def _assert_clean(err: BaseException) -> None:
    assert isinstance(err, EmailAwesomeError)
    assert err.__cause__ is None
    assert err.__context__ is None
    assert BODY_MARKER not in str(err)
    assert BODY_MARKER not in repr(err)


@pytest.mark.parametrize("content", MALFORMED)
def test_create_bulk_malformed_2xx_raises_sdk_error(content: str) -> None:
    with respx.mock() as router:
        router.post(BULK_URL).mock(return_value=httpx.Response(201, content=content))
        with make() as client, pytest.raises(EmailAwesomeError) as info:
            client.validations.create_bulk(["a@example.com"], callback=Callback(url=CB_URL))
    _assert_clean(info.value)


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(f"not json {BODY_MARKER}", id="non-json"),
        pytest.param(f'["{BODY_MARKER}"]', id="json-array"),
    ],
)
def test_create_malformed_2xx_raises_sdk_error(content: str) -> None:
    with respx.mock() as router:
        router.post(SINGLE_URL).mock(return_value=httpx.Response(201, content=content))
        with make() as client, pytest.raises(EmailAwesomeError) as info:
            client.validations.create("a@example.com", callback=Callback(url=CB_URL))
    _assert_clean(info.value)


_VALID_VALIDATION = {
    "id": "v-1",
    "status": "PENDING",
    "email_address": "a@example.com",
    "email_address_status": "PENDING",
    "creation_date": "2026-11-01T10:00:00Z",
    "last_modification_date": "2026-11-01T10:00:01Z",
}


def _bulk_malformed(content: str) -> BaseException:
    with respx.mock() as router:
        router.post(BULK_URL).mock(return_value=httpx.Response(201, content=content))
        with make() as client, pytest.raises(EmailAwesomeError) as info:
            client.validations.create_bulk(["a@example.com"], callback=Callback(url=CB_URL))
    return info.value


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(f'{{"accepted_validations": ["{BODY_MARKER}"]}}', id="accepted-str-element"),
        pytest.param('{"accepted_validations": [1]}', id="accepted-int-element"),
        pytest.param('{"accepted_validations": [null]}', id="accepted-null-element"),
        pytest.param(
            '{"accepted_validations": [' + json.dumps(_VALID_VALIDATION) + f', "{BODY_MARKER}"]}}',
            id="accepted-mixed",
        ),
    ],
)
def test_create_bulk_non_object_accepted_elements_raise_sdk_error(content: str) -> None:
    _assert_clean(_bulk_malformed(content))


@pytest.mark.parametrize(
    "literal",
    [
        pytest.param("0", id="zero"),
        pytest.param('""', id="empty-string"),
        pytest.param("false", id="false"),
        pytest.param("{}", id="empty-object"),
    ],
)
def test_create_bulk_falsy_wrong_type_accepted_raises_sdk_error(literal: str) -> None:
    _assert_clean(_bulk_malformed(f'{{"accepted_validations": {literal}}}'))


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(f'{{"rejected_validations": ["{BODY_MARKER}"]}}', id="rejected-str-element"),
        pytest.param('{"rejected_validations": [1]}', id="rejected-int-element"),
    ],
)
def test_create_bulk_non_object_rejected_elements_raise_sdk_error(content: str) -> None:
    _assert_clean(_bulk_malformed(content))


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(f"not json {BODY_MARKER}", id="non-json"),
        pytest.param(f'["{BODY_MARKER}"]', id="json-array"),
        pytest.param("42", id="json-scalar-int"),
        pytest.param(f'"{BODY_MARKER}"', id="json-scalar-str"),
    ],
)
def test_get_malformed_2xx_raises_sdk_error(content: str) -> None:
    with respx.mock() as router:
        router.get(f"{SINGLE_URL}/v-1").mock(return_value=httpx.Response(200, content=content))
        with make() as client, pytest.raises(EmailAwesomeError) as info:
            client.validations.get("v-1")
    _assert_clean(info.value)
