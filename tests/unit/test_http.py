"""Transport behaviour (headers, lifecycle).

Assumed internal API (the transport must implement it; resource methods come later):

* ``EmailAwesome(api_key=None, base_url=None, timeout=30.0, max_retries=3, *, _sleep=None,
  _random=None, _now=None)``. ``_sleep(seconds)`` replaces ``time.sleep``, ``_random()`` (a
  float in [0, 1)) replaces the jitter source and ``_now()`` (epoch seconds, replaces
  ``time.time``) is the clock used to turn an HTTP-date ``Retry-After`` into a delay, so backoff
  is deterministic and instant in tests.
* ``client._request(method, path, *, safe, json=None, params=None, headers=None, content=None)``
  sends the request to ``base_url + path`` and returns the successful ``httpx.Response``.
  ``safe=True`` enables the retry policy, ``safe=False`` never retries. Non-2xx responses raise
  the ``ApiError`` subclass chosen by HTTP status alone (any 409 is ``DuplicateListUploadError``,
  whatever the body; ``earlier_list`` is set only when ``errors[0]`` has id/name/creation_date);
  network failures raise ``ConnectionError`` or
  ``TimeoutError`` from ``emailawesome.errors``.
* ``client._client`` is the owned ``httpx.Client``; ``client.close()`` closes it, and the context
  manager calls ``close()`` on exit.
* ``client._max_retries`` holds the configured retry count.
"""

from __future__ import annotations

import platform

import httpx
import pytest
import respx

from emailawesome import EmailAwesome, __version__

KEY = "ea_live_SECRET_0123456789"
BASE = "https://api.emailawesome.com"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMAIL_AWESOME_API_KEY", raising=False)


def test_every_request_carries_api_key_and_user_agent() -> None:
    expected_ua = f"emailawesome-python/{__version__} (python/{platform.python_version()})"
    with respx.mock() as router:
        route = router.route().mock(return_value=httpx.Response(200, json={"ok": True}))
        with EmailAwesome(api_key=KEY, _sleep=lambda _s: None) as client:
            client._request("GET", "/a", safe=True)
            client._request("POST", "/b", safe=False, json={"x": 1})
            client._request("GET", "/c", safe=True, params={"q": "1"})
        assert route.call_count == 3
        for call in route.calls:
            assert call.request.headers["x-api-key"] == KEY
            assert call.request.headers["user-agent"] == expected_ua


def test_user_agent_has_expected_shape() -> None:
    with respx.mock() as router:
        route = router.route().mock(return_value=httpx.Response(200, json={}))
        with EmailAwesome(api_key=KEY) as client:
            client._request("GET", "/a", safe=True)
        ua = route.calls.last.request.headers["user-agent"]
        assert ua.startswith("emailawesome-python/")
        assert "(python/" in ua


def test_caller_cannot_override_api_key_or_user_agent_header() -> None:
    with respx.mock() as router:
        route = router.route().mock(return_value=httpx.Response(200, json={}))
        with EmailAwesome(api_key=KEY) as client:
            client._request(
                "GET", "/a", safe=True, headers={"x-api-key": "evil", "User-Agent": "evil"}
            )
        sent = route.calls.last.request.headers
        assert sent["x-api-key"] == KEY
        assert sent["user-agent"].startswith("emailawesome-python/")


def test_json_body_is_sent_and_response_returned() -> None:
    with respx.mock() as router:
        route = router.post(f"{BASE}/api/validations/email_validation").mock(
            return_value=httpx.Response(200, json={"id": "v1"})
        )
        with EmailAwesome(api_key=KEY) as client:
            response = client._request(
                "POST", "/api/validations/email_validation", safe=False, json={"email": "a@b.co"}
            )
        assert response.json() == {"id": "v1"}
        assert route.calls.last.request.content == b'{"email":"a@b.co"}' or (
            b"a@b.co" in route.calls.last.request.content
        )


def test_context_manager_closes_the_httpx_client() -> None:
    with EmailAwesome(api_key=KEY) as client:
        assert isinstance(client._client, httpx.Client)
        assert not client._client.is_closed
    assert client._client.is_closed


def test_close_is_idempotent_and_closes_the_httpx_client() -> None:
    client = EmailAwesome(api_key=KEY)
    client.close()
    client.close()
    assert client._client.is_closed


def test_context_manager_closes_on_exception() -> None:
    with pytest.raises(RuntimeError), EmailAwesome(api_key=KEY) as client:
        raise RuntimeError("boom")
    assert client._client.is_closed
