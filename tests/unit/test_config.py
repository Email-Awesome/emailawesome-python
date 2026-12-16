"""Client configuration (missing key, env fallback, base URL, no key leakage)."""

from __future__ import annotations

import httpx
import pytest
import respx

from emailawesome import EmailAwesome
from emailawesome.errors import ConfigurationError, EmailAwesomeError

KEY = "ea_live_SECRET_0123456789"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMAIL_AWESOME_API_KEY", raising=False)


def test_missing_key_raises_configuration_error_before_any_request() -> None:
    with respx.mock(assert_all_called=False) as router:
        route = router.route().mock(return_value=httpx.Response(200, json={}))
        with pytest.raises(ConfigurationError):
            EmailAwesome()
        assert route.call_count == 0


def test_configuration_error_is_an_email_awesome_error() -> None:
    assert issubclass(ConfigurationError, EmailAwesomeError)


def test_blank_key_is_rejected() -> None:
    with pytest.raises(ConfigurationError):
        EmailAwesome(api_key="   ")


def test_env_var_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMAIL_AWESOME_API_KEY", KEY)
    with respx.mock() as router:
        route = router.get("https://api.emailawesome.com/ping").mock(
            return_value=httpx.Response(200, json={})
        )
        with EmailAwesome() as client:
            client._request("GET", "/ping", safe=True)
        assert route.calls.last.request.headers["x-api-key"] == KEY


def test_explicit_key_wins_over_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMAIL_AWESOME_API_KEY", "from-env")
    with respx.mock() as router:
        route = router.get("https://api.emailawesome.com/ping").mock(
            return_value=httpx.Response(200, json={})
        )
        with EmailAwesome(api_key=KEY) as client:
            client._request("GET", "/ping", safe=True)
        assert route.calls.last.request.headers["x-api-key"] == KEY


def test_default_base_url() -> None:
    with respx.mock() as router:
        route = router.get("https://api.emailawesome.com/api/billing/me").mock(
            return_value=httpx.Response(200, json={})
        )
        with EmailAwesome(api_key=KEY) as client:
            client._request("GET", "/api/billing/me", safe=True)
        assert route.call_count == 1


def test_base_url_override_with_trailing_slash() -> None:
    with respx.mock() as router:
        route = router.get("https://api.example.test/api/billing/me").mock(
            return_value=httpx.Response(200, json={})
        )
        with EmailAwesome(api_key=KEY, base_url="https://api.example.test/") as client:
            client._request("GET", "/api/billing/me", safe=True)
        assert route.call_count == 1


@pytest.mark.parametrize("bad", ["not a url", "ftp://example.com", "api.emailawesome.com"])
def test_invalid_base_url_raises_configuration_error(bad: str) -> None:
    with pytest.raises(ConfigurationError):
        EmailAwesome(api_key=KEY, base_url=bad)


def test_defaults_for_timeout_and_retries() -> None:
    with EmailAwesome(api_key=KEY) as client:
        assert client._client.timeout == httpx.Timeout(30.0)
        assert client._max_retries == 3


def test_repr_and_str_never_contain_the_key() -> None:
    with EmailAwesome(api_key=KEY) as client:
        assert KEY not in repr(client)
        assert KEY not in str(client)


def test_configuration_error_message_does_not_contain_the_key() -> None:
    with pytest.raises(ConfigurationError) as info:
        EmailAwesome(api_key=KEY, base_url="not a url")
    assert KEY not in str(info.value)
    assert KEY not in repr(info.value)


# --- transport safety ------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://api.example.com",
        "http://localhost.evil.com",
        "http://127.0.0.1.evil.com",
        "https://api.example.com?x=1",
        "https://api.example.com/?x=1",
        "https://api.example.com#frag",
        "http://127.0.0.1:4010?x=1",
    ],
)
def test_unsafe_base_url_is_rejected(url: str) -> None:
    with pytest.raises(ConfigurationError):
        EmailAwesome(api_key=KEY, base_url=url)


@pytest.mark.parametrize(
    "url", ["http://localhost:4010", "http://127.0.0.1:4010", "http://[::1]:4010", "https://x.io"]
)
def test_loopback_http_and_https_base_urls_are_accepted(url: str) -> None:
    EmailAwesome(api_key=KEY, base_url=url).close()


@pytest.mark.parametrize(
    "key", ["ea\nkey", "ea\r\nX-Evil: 1", "ea\x00key", "ea\x7fkey", "eá_key", "ключ"]
)
def test_api_key_with_control_or_non_ascii_chars_is_rejected(key: str) -> None:
    with pytest.raises(ConfigurationError) as info:
        EmailAwesome(api_key=key)
    assert key not in str(info.value)


def test_redirects_are_not_followed_and_key_is_not_sent_elsewhere() -> None:
    from emailawesome.errors import ApiError

    with respx.mock(assert_all_called=False) as router:
        router.get("https://api.emailawesome.com/x").mock(
            return_value=httpx.Response(302, headers={"location": "https://evil.example/steal"})
        )
        other = router.route(host="evil.example").mock(return_value=httpx.Response(200))
        with EmailAwesome(api_key=KEY, max_retries=0) as client, pytest.raises(ApiError) as info:
            client._request("GET", "/x", safe=True)
        assert info.value.http_status == 302
        assert other.call_count == 0
