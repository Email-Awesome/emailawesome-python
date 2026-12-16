"""The interface in ``src/emailawesome/account.py`` must implement ``client.account``.

Pinned API (mirrors the Node and Java SDKs):

* ``emailawesome.account.Account`` (module ``emailawesome/account.py``), reachable as
  ``client.account``; ``AccountStatus`` and ``Subscription`` are exported from the package root.
* ``client.account.status() -> AccountStatus``: GET /api/billing/me with x-api-key; retried as
  safe (connection errors, 429, 502, 503, 504; default 3 retries = 4 requests); a 500 is not
  retried; 401/403 are ``AuthenticationError`` after one request.
* ``AccountStatus`` (frozen dataclass): ``balance`` (``int | None``, integer credits),
  ``subscription`` (``Subscription | None``; ``None`` when null or absent), ``top_up``
  (opaque ``dict | None``; ``None`` when absent), ``raw`` (the wire dict, unknown fields kept).
* ``Subscription`` (frozen dataclass): ``id``, ``plan`` (opaque ``dict | None``),
  ``next_renewal_date`` and ``cancel_at`` (raw date-time ``str``; ``None`` when null/absent),
  ``cancel_at_period_end`` (``bool | None``), ``raw``.
* The API key never appears in str/repr of any error, even when the server echoes it, nor in
  the str/repr of an ``AccountStatus``.
* A malformed 2xx body (not a JSON object, or wrong-typed fields) raises ``ApiError`` without
  body text and without cause.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Mapping
from typing import Any

import httpx
import pytest
import respx
from _thaw import thaw

import emailawesome
from emailawesome import (
    ApiError,
    AuthenticationError,
    ConnectionError,
    EmailAwesome,
    ServerError,
)

KEY = "ea_live_SECRET_0123456789"
URL = "https://api.emailawesome.com/api/billing/me"
BODY_MARKER = "BODY-MARKER-do-not-leak"

# The real TopUpQuote wire shape (OpenAPI components/schemas/TopUpQuote).
TOP_UP: dict[str, Any] = {
    "enabled": True,
    "price_per_thousand_cents": 420,
    "min_credits": 1000,
    "step": 1000,
    "purchased_balance": 5000,
}

WIRE: dict[str, Any] = {
    "id": "w1",
    "balance": 1250,
    "last_modification_date": "2026-11-01T10:00:00Z",
    "subscription": {
        "id": "sub_1",
        "plan": {"name": "pro", "credits": 5000, "nested": {"a": [1, 2]}},
        "next_renewal_date": "2026-12-01T00:00:00Z",
        "cancel_at_period_end": True,
        "cancel_at": "2026-12-15T00:00:00Z",
        "future": 1,
    },
    "top_up": TOP_UP,
    "brand_new": "x",
}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMAIL_AWESOME_API_KEY", raising=False)


def make(delays: list[float] | None = None, **kw: Any) -> EmailAwesome:
    sink = delays if delays is not None else []
    return EmailAwesome(api_key=KEY, _sleep=sink.append, _random=lambda: 0.0, **kw)


def _status(body: Any, *, code: int = 200) -> emailawesome.AccountStatus:
    with respx.mock() as router:
        router.route().mock(return_value=httpx.Response(code, json=body))
        with make() as client:
            return client.account.status()


# -- request -------------------------------------------------------------------------------------


def test_gets_billing_me_with_the_api_key_header() -> None:
    with respx.mock() as router:
        route = router.route().mock(return_value=httpx.Response(200, json=WIRE))
        with make() as client:
            client.account.status()
        request = route.calls.last.request
    assert route.call_count == 1
    assert request.method == "GET"
    assert str(request.url) == URL
    assert request.headers["x-api-key"] == KEY


# -- result --------------------------------------------------------------------------------------


def test_status_is_typed_with_balance_subscription_and_opaque_top_up() -> None:
    out = _status(WIRE)
    assert isinstance(out, emailawesome.AccountStatus)
    assert dataclasses.is_dataclass(out)
    assert out.balance == 1250
    assert type(out.balance) is int
    sub = out.subscription
    assert isinstance(sub, emailawesome.Subscription)
    assert sub.id == "sub_1"
    assert isinstance(sub.plan, Mapping)
    assert thaw(sub.plan) == {"name": "pro", "credits": 5000, "nested": {"a": [1, 2]}}
    assert sub.plan["nested"]["a"] == (1, 2)
    assert sub.next_renewal_date == "2026-12-01T00:00:00Z"
    assert sub.cancel_at_period_end is True
    assert sub.cancel_at == "2026-12-15T00:00:00Z"
    assert out.top_up == TOP_UP


def test_dates_stay_raw_strings() -> None:
    sub = _status(WIRE).subscription
    assert sub is not None
    assert type(sub.next_renewal_date) is str
    assert type(sub.cancel_at) is str


def test_unknown_fields_are_tolerated_and_kept_in_raw() -> None:
    out = _status(WIRE)
    assert thaw(out.raw) == WIRE
    assert out.raw["brand_new"] == "x"
    assert out.subscription is not None
    assert out.subscription.raw["future"] == 1


def test_subscription_null_is_none() -> None:
    out = _status({"balance": 0, "subscription": None})
    assert out.balance == 0
    assert out.subscription is None


def test_subscription_and_top_up_absent_are_none() -> None:
    out = _status({"balance": 7})
    assert out.balance == 7
    assert out.subscription is None
    assert out.top_up is None


def test_subscription_with_null_dates_and_absent_plan_gives_none() -> None:
    out = _status(
        {"balance": 1, "subscription": {"id": "s", "next_renewal_date": None, "cancel_at": None}}
    )
    sub = out.subscription
    assert sub is not None
    assert sub.id == "s"
    assert sub.next_renewal_date is None
    assert sub.cancel_at is None
    assert sub.cancel_at_period_end is None
    assert sub.plan is None


def test_top_up_disabled_quote_is_kept_opaque() -> None:
    out = _status({"balance": 3, "top_up": {"enabled": False}})
    assert out.top_up == {"enabled": False}


def test_status_repr_does_not_contain_the_api_key() -> None:
    out = _status(WIRE)
    for text in (str(out), repr(out)):
        assert KEY not in text


# -- retries -------------------------------------------------------------------------------------


@pytest.mark.parametrize("status", [429, 502, 503, 504])
def test_retried_as_safe_on_transient_statuses(status: int) -> None:
    delays: list[float] = []
    with respx.mock() as router:
        route = router.route().mock(
            side_effect=[httpx.Response(status, json={}), httpx.Response(200, json=WIRE)]
        )
        with make(delays) as client:
            out = client.account.status()
        assert route.call_count == 2
    assert out.balance == 1250
    assert len(delays) == 1


def test_retried_as_safe_on_a_connection_error() -> None:
    with respx.mock() as router:
        route = router.route().mock(
            side_effect=[httpx.ConnectError("boom"), httpx.Response(200, json=WIRE)]
        )
        with make() as client:
            out = client.account.status()
        assert route.call_count == 2
    assert out.balance == 1250


def test_persistent_connection_error_stops_after_the_default_four_requests() -> None:
    delays: list[float] = []
    with respx.mock() as router:
        route = router.route().mock(side_effect=httpx.ConnectError("boom"))
        with make(delays) as client, pytest.raises(ConnectionError) as info:
            client.account.status()
        assert route.call_count == 4
    assert len(delays) == 3
    assert info.value.outcome_unknown is False


def test_persistent_503_stops_after_the_default_four_requests() -> None:
    with respx.mock() as router:
        route = router.route().mock(return_value=httpx.Response(503, json={"message": "x"}))
        with make() as client, pytest.raises(ServerError):
            client.account.status()
        assert route.call_count == 4


def test_a_500_is_not_retried() -> None:
    delays: list[float] = []
    with respx.mock() as router:
        route = router.route().mock(
            return_value=httpx.Response(500, json={"errors": [{"code": "X", "message": "m"}]})
        )
        with make(delays) as client, pytest.raises(ServerError):
            client.account.status()
        assert route.call_count == 1
    assert delays == []


@pytest.mark.parametrize("status", [401, 403])
def test_auth_failures_are_authentication_error_after_one_request(status: int) -> None:
    delays: list[float] = []
    with respx.mock() as router:
        route = router.route().mock(
            return_value=httpx.Response(status, json={"message": "Forbidden"})
        )
        with make(delays) as client, pytest.raises(AuthenticationError) as info:
            client.account.status()
        assert route.call_count == 1
    assert info.value.http_status == status
    assert delays == []


# -- the key never leaks -------------------------------------------------------------------------


@pytest.mark.parametrize("status", [401, 403, 500, 503])
def test_the_api_key_never_appears_in_errors_even_when_echoed(status: int) -> None:
    with respx.mock() as router:
        router.route().mock(return_value=httpx.Response(status, json={"message": f"bad key {KEY}"}))
        with make() as client, pytest.raises(ApiError) as info:
            client.account.status()
    err = info.value
    for text in (str(err), repr(err), json.dumps(err.body), repr(err.messages)):
        assert KEY not in text


def test_the_api_key_never_appears_in_a_connection_error() -> None:
    with respx.mock() as router:
        router.route().mock(side_effect=httpx.ConnectError(f"refused {KEY}"))
        with make() as client, pytest.raises(ConnectionError) as info:
            client.account.status()
    for text in (str(info.value), repr(info.value)):
        assert KEY not in text
    assert info.value.__cause__ is None
    assert info.value.__context__ is None


# -- malformed 2xx bodies ------------------------------------------------------------------------

MALFORMED = [
    pytest.param("42", id="scalar-number"),
    pytest.param(f'"{BODY_MARKER}"', id="scalar-string"),
    pytest.param(f'["{BODY_MARKER}"]', id="array"),
    pytest.param("null", id="null"),
    pytest.param(f"not json {BODY_MARKER}", id="non-json"),
    pytest.param("", id="empty"),
    pytest.param(f'{{"balance": "{BODY_MARKER}"}}', id="balance-not-integer"),
    pytest.param('{"balance": 1.5}', id="balance-fractional"),
    pytest.param('{"balance": true}', id="balance-bool"),
    pytest.param('{"balance": 1, "subscription": [1]}', id="subscription-not-object"),
]


@pytest.mark.parametrize("content", MALFORMED)
def test_malformed_2xx_body_raises_api_error_without_body_text_or_cause(content: str) -> None:
    with respx.mock() as router:
        router.route().mock(return_value=httpx.Response(200, content=content))
        with make() as client, pytest.raises(ApiError) as info:
            client.account.status()
    err = info.value
    assert err.__cause__ is None
    assert err.__context__ is None
    for text in (str(err), repr(err), repr(err.body), repr(err.messages)):
        assert BODY_MARKER not in text


# -- Retry-After is honoured for status() (a safe operation) --------------------------------


@pytest.mark.parametrize("status", [429, 503])
def test_retry_after_seconds_is_honoured(status: int) -> None:
    delays: list[float] = []
    with respx.mock() as router:
        route = router.route().mock(
            side_effect=[
                httpx.Response(status, headers={"Retry-After": "3"}, json={}),
                httpx.Response(200, json=WIRE),
            ]
        )
        with make(delays) as client:
            out = client.account.status()
        assert route.call_count == 2
    assert out.balance == 1250
    assert delays == [3.0]


def test_retry_after_is_capped_for_status() -> None:
    delays: list[float] = []
    with respx.mock() as router:
        router.route().mock(
            side_effect=[
                httpx.Response(429, headers={"Retry-After": "120"}, json={}),
                httpx.Response(200, json=WIRE),
            ]
        )
        with make(delays) as client:
            client.account.status()
    assert delays == [8.0]


def test_invalid_retry_after_falls_back_to_backoff_for_status() -> None:
    delays: list[float] = []
    with respx.mock() as router:
        router.route().mock(
            side_effect=[
                httpx.Response(429, headers={"Retry-After": "soon"}, json={}),
                httpx.Response(200, json=WIRE),
            ]
        )
        with EmailAwesome(api_key=KEY, _sleep=delays.append, _random=lambda: 1.0) as client:
            client.account.status()
    assert delays == [0.5]


# -- an integral balance is judged by value; a bool is never a balance ----------------------


@pytest.mark.parametrize("spelling", ["10.0", "1e1", "1E1", "100e-1"])
def test_integral_float_balance_is_valid_by_value(spelling: str) -> None:
    with respx.mock() as router:
        router.route().mock(
            return_value=httpx.Response(200, content=f'{{"balance": {spelling}}}'.encode())
        )
        with make() as client:
            out = client.account.status()
    assert out.balance == 10
    assert type(out.balance) is int


@pytest.mark.parametrize("spelling", ["true", "false", "10.5", "1e30", "-1e30", '"10"'])
def test_bool_fraction_and_out_of_range_balance_are_malformed(spelling: str) -> None:
    with respx.mock() as router:
        router.route().mock(
            return_value=httpx.Response(200, content=f'{{"balance": {spelling}}}'.encode())
        )
        with make() as client, pytest.raises(ApiError) as info:
            client.account.status()
    assert type(info.value) is ApiError
