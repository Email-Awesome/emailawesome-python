"""Retry policy (safe vs unsafe operations, backoff schedule, Retry-After)."""

from __future__ import annotations

import httpx
import pytest
import respx

from emailawesome import EmailAwesome
from emailawesome import errors as E

KEY = "ea_live_SECRET_0123456789"
URL = "https://api.emailawesome.com/x"


def _client(sleeps: list[float], **kwargs: object) -> EmailAwesome:
    # _random() == 1.0 turns full jitter into its upper bound, making delays predictable.
    return EmailAwesome(
        api_key=KEY,
        _sleep=sleeps.append,
        _random=lambda: 1.0,
        **kwargs,  # type: ignore[arg-type]
    )


@pytest.mark.parametrize("status", [429, 502, 503, 504])
def test_safe_operation_retried_on_retryable_status_then_succeeds(status: int) -> None:
    sleeps: list[float] = []
    with respx.mock() as router:
        route = router.get(URL).mock(
            side_effect=[
                httpx.Response(status),
                httpx.Response(status),
                httpx.Response(200, json={}),
            ]
        )
        with _client(sleeps) as client:
            response = client._request("GET", "/x", safe=True)
    assert response.status_code == 200
    assert route.call_count == 3
    assert len(sleeps) == 2


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 500])
def test_safe_operation_not_retried_on_other_statuses(status: int) -> None:
    sleeps: list[float] = []
    with respx.mock() as router:
        route = router.get(URL).mock(return_value=httpx.Response(status))
        with _client(sleeps) as client, pytest.raises(E.ApiError):
            client._request("GET", "/x", safe=True)
    assert route.call_count == 1
    assert sleeps == []


def test_safe_operation_retried_on_connection_error() -> None:
    sleeps: list[float] = []
    with respx.mock() as router:
        route = router.get(URL).mock(
            side_effect=[httpx.ConnectError("refused"), httpx.Response(200, json={})]
        )
        with _client(sleeps) as client:
            response = client._request("GET", "/x", safe=True)
    assert response.status_code == 200
    assert route.call_count == 2


def test_gives_up_after_max_retries_and_raises_last_error() -> None:
    sleeps: list[float] = []
    with respx.mock() as router:
        route = router.get(URL).mock(return_value=httpx.Response(503))
        with _client(sleeps) as client, pytest.raises(E.ServerError) as info:
            client._request("GET", "/x", safe=True)
    assert info.value.http_status == 503
    assert route.call_count == 4  # 1 attempt + 3 retries
    assert len(sleeps) == 3


def test_exhausted_connection_errors_raise_connection_error() -> None:
    sleeps: list[float] = []
    with respx.mock() as router:
        route = router.get(URL).mock(side_effect=httpx.ConnectError("refused"))
        with _client(sleeps) as client, pytest.raises(E.ConnectionError) as info:
            client._request("GET", "/x", safe=True)
    assert route.call_count == 4
    assert info.value.outcome_unknown is False


def test_max_retries_is_configurable() -> None:
    sleeps: list[float] = []
    with respx.mock() as router:
        route = router.get(URL).mock(return_value=httpx.Response(503))
        with _client(sleeps, max_retries=1) as client, pytest.raises(E.ServerError):
            client._request("GET", "/x", safe=True)
    assert route.call_count == 2


def test_max_retries_zero_disables_retry() -> None:
    sleeps: list[float] = []
    with respx.mock() as router:
        route = router.get(URL).mock(return_value=httpx.Response(503))
        with _client(sleeps, max_retries=0) as client, pytest.raises(E.ServerError):
            client._request("GET", "/x", safe=True)
    assert route.call_count == 1
    assert sleeps == []


def test_exponential_backoff_base_factor_and_cap() -> None:
    sleeps: list[float] = []
    with respx.mock() as router:
        router.get(URL).mock(return_value=httpx.Response(503))
        with _client(sleeps, max_retries=6) as client, pytest.raises(E.ServerError):
            client._request("GET", "/x", safe=True)
    # base 0.5 s, factor 2, cap 8 s, jitter at its upper bound
    assert sleeps == [0.5, 1.0, 2.0, 4.0, 8.0, 8.0]


def test_full_jitter_scales_the_delay() -> None:
    sleeps: list[float] = []
    with respx.mock() as router:
        router.get(URL).mock(return_value=httpx.Response(503))
        client = EmailAwesome(api_key=KEY, _sleep=sleeps.append, _random=lambda: 0.5)
        with client, pytest.raises(E.ServerError):
            client._request("GET", "/x", safe=True)
    assert sleeps == [0.25, 0.5, 1.0]


def test_jitter_never_exceeds_the_cap_with_default_random() -> None:
    sleeps: list[float] = []
    with respx.mock() as router:
        router.get(URL).mock(return_value=httpx.Response(503))
        client = EmailAwesome(api_key=KEY, max_retries=3, _sleep=sleeps.append)
        with client, pytest.raises(E.ServerError):
            client._request("GET", "/x", safe=True)
    assert len(sleeps) == 3
    for sleep, ceiling in zip(sleeps, [0.5, 1.0, 2.0], strict=True):
        assert 0 <= sleep <= ceiling


def test_retry_after_is_honoured() -> None:
    sleeps: list[float] = []
    with respx.mock() as router:
        router.get(URL).mock(
            side_effect=[httpx.Response(429, headers={"Retry-After": "3"}), httpx.Response(200)]
        )
        with _client(sleeps) as client:
            client._request("GET", "/x", safe=True)
    assert sleeps == [3.0]


def test_retry_after_is_capped() -> None:
    sleeps: list[float] = []
    with respx.mock() as router:
        router.get(URL).mock(
            side_effect=[httpx.Response(503, headers={"Retry-After": "120"}), httpx.Response(200)]
        )
        with _client(sleeps) as client:
            client._request("GET", "/x", safe=True)
    assert sleeps == [8.0]


def test_invalid_retry_after_falls_back_to_backoff() -> None:
    sleeps: list[float] = []
    with respx.mock() as router:
        router.get(URL).mock(
            side_effect=[httpx.Response(429, headers={"Retry-After": "soon"}), httpx.Response(200)]
        )
        with _client(sleeps) as client:
            client._request("GET", "/x", safe=True)
    assert sleeps == [0.5]


@pytest.mark.parametrize("status", [429, 502, 503, 504])
def test_unsafe_operation_is_never_retried_on_status(status: int) -> None:
    sleeps: list[float] = []
    with respx.mock() as router:
        route = router.post(URL).mock(return_value=httpx.Response(status))
        with _client(sleeps) as client, pytest.raises(E.ApiError):
            client._request("POST", "/x", safe=False)
    assert route.call_count == 1
    assert sleeps == []


def test_unsafe_connection_error_not_retried_and_outcome_unknown() -> None:
    sleeps: list[float] = []
    with respx.mock() as router:
        route = router.post(URL).mock(side_effect=httpx.ConnectError("reset"))
        with _client(sleeps) as client, pytest.raises(E.ConnectionError) as info:
            client._request("POST", "/x", safe=False)
    assert route.call_count == 1
    assert sleeps == []
    assert info.value.outcome_unknown is True


def test_unsafe_timeout_not_retried_and_outcome_unknown() -> None:
    sleeps: list[float] = []
    with respx.mock() as router:
        route = router.post(URL).mock(side_effect=httpx.ReadTimeout("slow"))
        with _client(sleeps) as client, pytest.raises(E.TimeoutError) as info:
            client._request("POST", "/x", safe=False)
    assert route.call_count == 1
    assert info.value.outcome_unknown is True


def test_safe_timeout_is_retried() -> None:
    sleeps: list[float] = []
    with respx.mock() as router:
        route = router.get(URL).mock(
            side_effect=[httpx.ReadTimeout("slow"), httpx.Response(200, json={})]
        )
        with _client(sleeps) as client:
            client._request("GET", "/x", safe=True)
    assert route.call_count == 2


def test_safe_post_is_retried_when_marked_safe() -> None:
    # Export-link creation is a POST but safe to retry (data-model.md).
    sleeps: list[float] = []
    with respx.mock() as router:
        route = router.post(URL).mock(
            side_effect=[httpx.Response(503), httpx.Response(200, json={})]
        )
        with _client(sleeps) as client:
            client._request("POST", "/x", safe=True)
    assert route.call_count == 2


# --- Retry-After in HTTP-date form -------------------------------------------------------


def _retry_after_delay(value: str, rnd: float = 0.0) -> float:
    from emailawesome import EmailAwesome

    slept: list[float] = []
    with respx.mock() as router:
        router.route().mock(
            side_effect=[
                httpx.Response(429, headers={"retry-after": value}),
                httpx.Response(200, json={}),
            ]
        )
        with EmailAwesome(
            api_key="k",
            max_retries=1,
            _sleep=slept.append,
            _random=lambda: rnd,
            _now=lambda: NOW,
        ) as c:
            c._request("GET", "/x", safe=True)
    assert len(slept) == 1
    return slept[0]


NOW = 1_700_000_000.0  # fixed epoch injected via _now; never the wall clock


def _http_date(offset: float) -> str:
    from email.utils import formatdate

    return formatdate(NOW + offset, usegmt=True)


def test_retry_after_http_date_is_honoured() -> None:
    delay = _retry_after_delay(_http_date(5))
    assert delay == 5.0  # random()==0 would otherwise give 0.0


def test_retry_after_far_future_http_date_is_capped() -> None:
    assert _retry_after_delay(_http_date(3600)) == 8.0


def test_retry_after_past_http_date_falls_back_to_backoff() -> None:
    # first retry ceiling is 0.5s; random()==0.5 -> 0.25s
    assert _retry_after_delay(_http_date(-60), rnd=0.5) == 0.25


def test_safe_502_with_pathologically_deep_json_is_retried_then_server_error() -> None:
    sleeps: list[float] = []
    deep = ("[" * 100000 + "]" * 100000).encode()
    with respx.mock() as router:
        route = router.get(URL).mock(
            return_value=httpx.Response(
                502, content=deep, headers={"Content-Type": "application/json"}
            )
        )
        with _client(sleeps) as client, pytest.raises(E.EmailAwesomeError) as info:
            client._request("GET", "/x", safe=True)
    assert isinstance(info.value, E.ServerError)
    assert route.call_count == 4
    assert len(sleeps) == 3
