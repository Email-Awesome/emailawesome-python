"""Core transport parity, Retry-After and client configuration tables."""

from __future__ import annotations

import calendar
import math
import os
import time

import httpx
import pytest
import respx

from emailawesome import EmailAwesome
from emailawesome.errors import ConfigurationError, RateLimitedError, parse_retry_after

KEY = "ea_live_SECRET_0123456789"
URL = "https://api.emailawesome.com/x"
ONE_DAY = 86_400
# Sun, 06 Nov 1994 08:49:37 GMT
EPOCH = 784_111_777.0
IMF = "Sun, 06 Nov 1994 08:49:37 GMT"
RFC850 = "Sunday, 06-Nov-94 08:49:37 GMT"
ASCTIME = "Sun Nov  6 08:49:37 1994"


# --- Retry-After table -------------------------------------------------------------------------


def test_digits_only_delta_is_whole_seconds() -> None:
    result = parse_retry_after("120", lambda: EPOCH)
    assert result == 120
    assert isinstance(result, int)


def test_zero_delta_is_zero() -> None:
    assert parse_retry_after("0", lambda: EPOCH) == 0


@pytest.mark.parametrize("value", ["1.5", "-5", "+5", "1e3", "nan", "inf", "1_0", "", "abc"])
def test_non_digit_delta_counts_as_absent(value: str) -> None:
    assert parse_retry_after(value, lambda: EPOCH) is None


def test_400_digit_delta_is_one_day_never_infinity() -> None:
    result = parse_retry_after("9" * 400, lambda: EPOCH)
    assert result == ONE_DAY
    assert result is not None and not math.isinf(result)


def test_large_delta_is_bounded_to_one_day() -> None:
    assert parse_retry_after("999999", lambda: EPOCH) == ONE_DAY


def test_http_date_90_4_seconds_ahead_rounds_up_to_91() -> None:
    result = parse_retry_after(IMF, lambda: EPOCH - 90.4)
    assert result == 91
    assert isinstance(result, int)


def test_http_date_two_days_ahead_is_bounded_to_one_day() -> None:
    assert parse_retry_after(IMF, lambda: EPOCH - 2 * ONE_DAY) == ONE_DAY


def test_past_http_date_counts_as_absent() -> None:
    assert parse_retry_after(IMF, lambda: EPOCH + 60) is None


@pytest.mark.parametrize("value", [RFC850, ASCTIME], ids=["rfc850", "asctime"])
def test_obsolete_http_date_forms_are_parsed(value: str) -> None:
    assert parse_retry_after(value, lambda: EPOCH - 30) == 30


def test_rate_limit_error_exposes_whole_seconds() -> None:
    with respx.mock() as router:
        router.get(URL).mock(return_value=httpx.Response(429, headers={"Retry-After": "7"}))
        with (
            EmailAwesome(api_key=KEY, max_retries=0) as client,
            pytest.raises(RateLimitedError) as excinfo,
        ):
            client._request("GET", "/x", safe=True)
    assert excinfo.value.retry_after == 7
    assert isinstance(excinfo.value.retry_after, int)


def test_retry_sleep_stays_at_or_under_8_seconds() -> None:
    sleeps: list[float] = []
    with respx.mock() as router:
        router.get(URL).mock(
            side_effect=[
                httpx.Response(429, headers={"Retry-After": "9" * 400}),
                httpx.Response(200, json={}),
            ]
        )
        with EmailAwesome(api_key=KEY, _sleep=sleeps.append, _random=lambda: 1.0) as client:
            client._request("GET", "/x", safe=True)
    assert len(sleeps) == 1
    assert sleeps[0] <= 8.0


# --- Configuration table -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://user@api.example.com",
        "https://user:pass@api.example.com",
        "http://user:pass@localhost:8080",
    ],
)
def test_base_url_with_userinfo_is_rejected(url: str) -> None:
    with pytest.raises(ConfigurationError):
        EmailAwesome(api_key=KEY, base_url=url)


def test_base_url_without_userinfo_is_accepted() -> None:
    with EmailAwesome(api_key=KEY, base_url="https://api.example.com"):
        pass


@pytest.mark.parametrize("key", ["ea_live SECRET", "a b", "key\tx", "cafékey", "k\x7fey"])
def test_api_key_outside_visible_ascii_is_rejected(key: str) -> None:
    with pytest.raises(ConfigurationError):
        EmailAwesome(api_key=key)


def test_api_key_in_visible_ascii_is_accepted() -> None:
    with EmailAwesome(api_key="!~AZaz09-_.:"):
        pass


@pytest.mark.parametrize(
    "timeout",
    [math.nan, math.inf, -math.inf, 0, 0.0, -1, -0.5, 2_147_483.648, 1e12],
)
def test_invalid_timeout_raises_instead_of_clamping(timeout: float) -> None:
    with pytest.raises(ConfigurationError):
        EmailAwesome(api_key=KEY, timeout=timeout)


@pytest.mark.parametrize("timeout", [0.001, 30, 30.0, 2_147_483.647])
def test_valid_timeout_is_accepted(timeout: float) -> None:
    with EmailAwesome(api_key=KEY, timeout=timeout):
        pass


@pytest.mark.parametrize("retries", [-1, 11, 1000, 1.5, 3.0, "3", None, True, False])
def test_invalid_max_retries_raises_instead_of_clamping(retries: object) -> None:
    with pytest.raises(ConfigurationError):
        EmailAwesome(api_key=KEY, max_retries=retries)  # type: ignore[arg-type]


@pytest.mark.parametrize("retries", [0, 3, 10])
def test_valid_max_retries_is_accepted(retries: int) -> None:
    with EmailAwesome(api_key=KEY, max_retries=retries):
        pass


# --- parity rulings (2026-11-25) ---------------------------------------------------------


def test_retry_after_none_is_absent() -> None:
    assert parse_retry_after(None, lambda: EPOCH) is None


def test_retry_after_surrounding_whitespace_is_absent() -> None:
    assert parse_retry_after("  120 ", lambda: EPOCH) is None


def test_http_date_at_exact_whole_second_offset_is_not_rounded_further() -> None:
    result = parse_retry_after(IMF, lambda: EPOCH - 90)
    assert result == 90
    assert isinstance(result, int)


def test_http_date_equal_to_now_is_absent() -> None:
    assert parse_retry_after(IMF, lambda: EPOCH) is None


@pytest.mark.parametrize("value", [RFC850, ASCTIME], ids=["rfc850", "asctime"])
def test_past_obsolete_http_date_forms_are_absent(value: str) -> None:
    assert parse_retry_after(value, lambda: EPOCH + 60) is None


def test_rate_limit_error_with_400_digit_header_is_one_day() -> None:
    with respx.mock() as router:
        router.get(URL).mock(return_value=httpx.Response(429, headers={"Retry-After": "9" * 400}))
        with (
            EmailAwesome(api_key=KEY, max_retries=0) as client,
            pytest.raises(RateLimitedError) as excinfo,
        ):
            client._request("GET", "/x", safe=True)
    assert excinfo.value.retry_after == ONE_DAY


@pytest.mark.parametrize("zone", ["America/Los_Angeles", "Asia/Kolkata", "Pacific/Auckland"])
def test_asctime_is_read_as_utc_whatever_the_local_timezone(
    monkeypatch: pytest.MonkeyPatch, zone: str
) -> None:
    original = os.environ.get("TZ")
    monkeypatch.setenv("TZ", zone)
    if hasattr(time, "tzset"):
        time.tzset()
    try:
        assert parse_retry_after(ASCTIME, lambda: EPOCH - 30) == 30
    finally:
        if original is None:
            monkeypatch.delenv("TZ", raising=False)
        else:
            monkeypatch.setenv("TZ", original)
        if hasattr(time, "tzset"):
            time.tzset()


def test_base_url_scheme_and_host_are_lower_cased_without_trailing_slash() -> None:
    with EmailAwesome(api_key=KEY, base_url="HTTPS://Api.Example.com/") as client:
        assert repr(client) == "EmailAwesome(base_url='https://api.example.com')"


def test_base_url_normalised_form_is_used_for_requests() -> None:
    with respx.mock() as router:
        route = router.get("https://api.example.com/x").mock(
            return_value=httpx.Response(200, json={})
        )
        with EmailAwesome(api_key=KEY, base_url="HTTPS://Api.Example.com/") as client:
            client._request("GET", "/x", safe=True)
    assert route.called


def test_api_key_is_trimmed_and_accepted_and_sent_trimmed() -> None:
    with respx.mock() as router:
        route = router.get(URL).mock(return_value=httpx.Response(200, json={}))
        with EmailAwesome(api_key="  ea_key  ") as client:
            client._request("GET", "/x", safe=True)
    assert route.calls.last.request.headers["x-api-key"] == "ea_key"


# --- Fix cycle 1: config edges ----------------------------------------------------------------


def test_huge_integer_timeout_raises_configuration_error() -> None:
    with pytest.raises(ConfigurationError):
        EmailAwesome(api_key=KEY, timeout=10**400)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "url",
    [
        "https://api.example.com:abc",
        "https://api.example.com:99999",
        "https://h:/",
        "https://api.example.com:-1",
    ],
)
def test_base_url_with_invalid_port_is_rejected_at_construction(url: str) -> None:
    with pytest.raises(ConfigurationError):
        EmailAwesome(api_key=KEY, base_url=url)


# --- Fix cycle 1: HTTP-date details -------------------------------------------------------------

NOW_2026 = float(calendar.timegm((2026, 11, 25, 0, 0, 0)))
NOW_2060 = float(calendar.timegm((2060, 6, 1, 0, 0, 0)))


@pytest.mark.parametrize(
    ("value", "now"),
    [
        ("Thursday, 01-Jan-70 00:00:00 GMT", NOW_2026),
        ("Thursday, 01-Jan-60 00:00:00 GMT", NOW_2026),
        ("Thursday, 01-Jan-05 00:00:00 GMT", NOW_2060),
    ],
    ids=["70-is-2070", "60-is-2060", "05-is-2105-at-2060"],
)
def test_rfc850_two_digit_year_rolls_within_fifty_years(value: str, now: float) -> None:
    # A fixed 69/68 pivot reads these as 1970/1960/2005, i.e. past, hence absent.
    assert parse_retry_after(value, lambda: now) == ONE_DAY


def test_rfc850_two_digit_year_more_than_fifty_years_ahead_is_previous_century() -> None:
    # now 2026: "-77" would be 2077 (51 years ahead), so it means 1977 (past, absent).
    assert parse_retry_after("Friday, 01-Jan-77 00:00:00 GMT", lambda: NOW_2026) is None


def test_nonexistent_date_is_absent() -> None:
    assert parse_retry_after("Sat, 31 Feb 2027 00:00:00 GMT", lambda: NOW_2026) is None


def test_mismatched_but_valid_weekday_is_tolerated() -> None:
    # 06 Nov 2027 is a Saturday; Mon is a valid name, not cross-checked.
    result = parse_retry_after("Mon, 06 Nov 2027 08:49:37 GMT", lambda: NOW_2026)
    assert result == ONE_DAY


@pytest.mark.parametrize(
    "value",
    [
        "Funday, 06 Nov 2027 08:49:37 GMT",
        "Xyz, 06-Nov-27 08:49:37 GMT",
        "Saturday, 06 Nov 2027 08:49:37 GMT",
        "Sat, 06-Nov-27 08:49:37 GMT",
        "Sat Nov  6 2027 08:49:37 GMT",
        "Funday Nov  6 08:49:37 2027",
    ],
)
def test_invalid_weekday_name_for_the_format_is_absent(value: str) -> None:
    assert parse_retry_after(value, lambda: NOW_2026) is None


@pytest.mark.parametrize(
    "value",
    [
        "06 Nov 2027 08:49:37 GMT",
        "Nov  6 08:49:37 2027",
        "Sat, 06 Nov 27 08:49:37 GMT",
        "Sat Nov  6 08:49:37 27",
        "Sat, 06 Nov 12027 08:49:37 GMT",
        "Sat Nov  6 08:49:37 12027",
        "Sat, 06 Nov 2027 08:49:37 EST",
        "Sat, 06 Nov 2027 08:49:37 +0000",
        "Sat, 06 Nov 2027 08:49 GMT",
        "Sat, 06 Nov 2027 08:49:37 UTC",
        "Sat Nov  6 08:49 2027",
    ],
    ids=[
        "no-weekday-imf",
        "no-weekday-asctime",
        "imf-2digit-year",
        "asctime-2digit-year",
        "imf-5digit-year",
        "asctime-5digit-year",
        "named-zone-est",
        "numeric-offset",
        "no-seconds",
        "utc-zone",
        "asctime-no-seconds",
    ],
)
def test_only_the_three_http_date_formats_are_accepted(value: str) -> None:
    assert parse_retry_after(value, lambda: NOW_2026) is None


def test_four_digit_year_with_leading_zeros_is_valid_and_past() -> None:
    # 0094 is a 4-digit year: it parses (year 94 AD) and is long past, so absent, not an error.
    assert parse_retry_after("Sun, 06 Nov 0094 08:49:37 GMT", lambda: NOW_2026) is None


def test_far_future_four_digit_year_is_bounded() -> None:
    assert parse_retry_after("Sat, 06 Nov 2999 08:49:37 GMT", lambda: NOW_2026) == ONE_DAY


@pytest.mark.parametrize(
    "value",
    [
        "Sat, 06 Nov +999999999 08:49:37 GMT",
        "Sat, 06 Nov 99999 08:49:37 GMT",
        "Saturday, 06-Nov-+99 08:49:37 GMT",
        "Sat Nov  6 08:49:37 +999999999",
        "Sat Nov  6 08:49:37 99999",
    ],
)
def test_hostile_years_are_absent_and_never_raise(value: str) -> None:
    assert parse_retry_after(value, lambda: NOW_2026) is None


def test_whitespace_around_delta_is_absent() -> None:
    assert parse_retry_after(" 5", lambda: NOW_2026) is None
    assert parse_retry_after("5 ", lambda: NOW_2026) is None


# --- Fix cycle 2: RFC 850 rolling window compares instants, not calendar years -------------------

NOW_2026_11_25 = float(calendar.timegm((2026, 11, 25, 0, 0, 0)))
NOW_2080_06_01 = float(calendar.timegm((2080, 6, 1, 0, 0, 0)))


@pytest.mark.parametrize(
    ("value", "now", "expected"),
    [
        # 2076-12-01 is more than 50 years after now (2076-11-25): read as 1976, past.
        ("Tuesday, 01-Dec-76 00:00:00 GMT", NOW_2026_11_25, None),
        # 2076-11-01 is less than 50 years after now: read as 2076, far future, bounded.
        ("Sunday, 01-Nov-76 00:00:00 GMT", NOW_2026_11_25, ONE_DAY),
        # 2030-01-01 is more than 50 years before now (2030-06-01): read as 2130.
        ("Tuesday, 01-Jan-30 00:00:00 GMT", NOW_2080_06_01, ONE_DAY),
        # 2030-12-01 is less than 50 years before now: read as 2030, past.
        ("Sunday, 01-Dec-30 00:00:00 GMT", NOW_2080_06_01, None),
    ],
    ids=["dec-76-prev-century", "nov-76-2076", "jan-30-next-century", "dec-30-2030-past"],
)
def test_rfc850_window_is_fifty_years_around_the_instant(
    value: str, now: float, expected: int | None
) -> None:
    assert parse_retry_after(value, lambda: now) == expected
