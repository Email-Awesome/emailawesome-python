"""V.5 / Security Considerations - no API key and no PII in any log record."""

from __future__ import annotations

import logging

import httpx
import pytest
import respx

from emailawesome import EmailAwesome
from emailawesome import errors as E

KEY = "ea_live_SECRET_0123456789"
EMAIL = "jane.doe@example.com"
URL = "https://api.emailawesome.com/x"


@pytest.fixture(autouse=True)
def _debug_logging(caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMAIL_AWESOME_API_KEY", raising=False)
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="emailawesome")


def _assert_clean(caplog: pytest.LogCaptureFixture) -> None:
    for record in caplog.records:
        texts = [record.getMessage(), str(record.msg), repr(record.args), record.exc_text or ""]
        if record.exc_info:
            texts.append(repr(record.exc_info[1]))
        for text in texts:
            assert KEY not in text, text
            assert EMAIL not in text, text
    assert KEY not in caplog.text
    assert EMAIL not in caplog.text


def test_successful_request_logs_no_key_or_email(caplog: pytest.LogCaptureFixture) -> None:
    with respx.mock() as router:
        router.route().mock(return_value=httpx.Response(200, json={"ok": True}))
        with EmailAwesome(api_key=KEY) as client:
            client._request("POST", "/x", safe=False, json={"email": EMAIL})
    _assert_clean(caplog)


def test_retried_safe_request_logs_no_key_or_email(caplog: pytest.LogCaptureFixture) -> None:
    with respx.mock() as router:
        router.route().mock(
            side_effect=[
                httpx.Response(429, json={"message": "slow"}, headers={"Retry-After": "1"}),
                httpx.Response(200, json={"ok": True}),
            ]
        )
        with EmailAwesome(api_key=KEY, _sleep=lambda _s: None) as client:
            client._request("GET", "/x", safe=True, params={"email": EMAIL})
    _assert_clean(caplog)


def test_error_mapping_logs_no_key_or_email(caplog: pytest.LogCaptureFixture) -> None:
    body = {
        "size": 1,
        "uuid": "u",
        "errors": [{"code": "bad", "message": f"key {KEY} and {EMAIL} rejected"}],
    }
    with respx.mock() as router:
        router.route().mock(return_value=httpx.Response(400, json=body))
        client = EmailAwesome(api_key=KEY, max_retries=0)
        with client, pytest.raises(E.BadRequestError):
            client._request("POST", "/x", safe=False, json={"email": EMAIL})
    _assert_clean(caplog)


def test_connection_error_on_unsafe_request_logs_no_key_or_email(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with respx.mock() as router:
        router.route().mock(side_effect=httpx.ConnectError(f"refused {URL}"))
        client = EmailAwesome(api_key=KEY, _sleep=lambda _s: None)
        with client, pytest.raises(E.ConnectionError):
            client._request("POST", "/x", safe=False, json={"email": EMAIL})
    _assert_clean(caplog)


def test_client_construction_and_repr_log_no_key(caplog: pytest.LogCaptureFixture) -> None:
    client = EmailAwesome(api_key=KEY)
    try:
        assert KEY not in repr(client)
        assert KEY not in str(client)
    finally:
        client.close()
    _assert_clean(caplog)
