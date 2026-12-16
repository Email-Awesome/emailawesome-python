"""Error hierarchy. Errors never hold the request, its headers or the API key."""

from __future__ import annotations

import calendar
import math
import re
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx

from ._redact import SEPARATORS as _SEPARATOR_SET
from ._redact import redact_json, redact_text
from ._types import EarlierList

_MAX_TEXT_CHARS = 65_536
_MAX_JSON_DEPTH = 1_000
TRUNCATED_EXTENSION = "emailawesome_truncated"
_SEPARATORS = _SEPARATOR_SET


def _too_deep(content: bytes) -> bool:
    """True when the JSON text nests arrays/objects deeper than 1,000 levels (iterative, linear)."""
    if content.count(b"[") + content.count(b"{") <= _MAX_JSON_DEPTH:
        return False
    depth = 0
    in_string = False
    escaped = False
    for byte in content:
        if in_string:
            if escaped:
                escaped = False
            elif byte == 0x5C:
                escaped = True
            elif byte == 0x22:
                in_string = False
        elif byte == 0x22:
            in_string = True
        elif byte in (0x5B, 0x7B):
            depth += 1
            if depth > _MAX_JSON_DEPTH:
                return True
        elif byte in (0x5D, 0x7D):
            depth -= 1
    return False


def _drop_partial_token(text: str) -> str:
    """After a cut body: drop the final partial token (from the last separator); keep a
    separator-less body as is."""
    for i in range(len(text) - 1, -1, -1):
        if text[i] in _SEPARATORS:
            return text[: i + 1]
    return text


def _secret_values(api_key: str | None, secrets: Sequence[str]) -> list[str]:
    values = [x for x in secrets if x]
    if api_key:
        values.append(api_key)
        values.append(quote(api_key, safe="-_.!~*'()"))
    return values


class EmailAwesomeError(Exception):
    """Base class of every error raised by this SDK."""


class ConfigurationError(EmailAwesomeError):
    """Missing API key or invalid base URL; raised before any request is sent."""


class CallbackParseError(EmailAwesomeError):
    """A callback body could not be parsed."""


class ConnectionError(EmailAwesomeError):
    """Network failure. ``outcome_unknown`` is true when the operation is never retried."""

    def __init__(self, message: str, *, outcome_unknown: bool = False) -> None:
        super().__init__(message)
        self.outcome_unknown = outcome_unknown


class TimeoutError(EmailAwesomeError):
    """Client timeout. ``outcome_unknown`` is true when the operation is never retried."""

    def __init__(self, message: str, *, outcome_unknown: bool = False) -> None:
        super().__init__(message)
        self.outcome_unknown = outcome_unknown


class ApiError(EmailAwesomeError):
    """The API answered with a non-2xx status."""

    def __init__(
        self,
        message: str,
        *,
        http_status: int,
        codes: list[str] | None = None,
        messages: list[str] | None = None,
        request_id: str | None = None,
        body: Any = None,
    ) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.codes = codes or []
        self.messages = messages or []
        self.request_id = request_id
        self.body = body


class BadRequestError(ApiError):
    """HTTP 400."""


class AuthenticationError(ApiError):
    """HTTP 401 or 403."""


class NotFoundError(ApiError):
    """HTTP 404."""


class DuplicateListUploadError(ApiError):
    """HTTP 409; ``earlier_list`` is set when the body identifies the earlier list."""

    def __init__(self, message: str, *, earlier_list: EarlierList | None = None, **kw: Any) -> None:
        super().__init__(message, **kw)
        self.earlier_list = earlier_list


class RateLimitedError(ApiError):
    """HTTP 429; ``retry_after`` (seconds) is set when the header is present and valid."""

    def __init__(self, message: str, *, retry_after: int | None = None, **kw: Any) -> None:
        super().__init__(message, **kw)
        self.retry_after = retry_after


class ServerError(ApiError):
    """HTTP 5xx. ``outcome_unknown`` is true when the request was a create or upload."""

    def __init__(self, message: str, *, outcome_unknown: bool = False, **kw: Any) -> None:
        super().__init__(message, **kw)
        self.outcome_unknown = outcome_unknown


_MAX_RETRY_AFTER = 86_400
_SHORT_DAYS = "Mon|Tue|Wed|Thu|Fri|Sat|Sun"
_LONG_DAYS = "Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday"
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_MONTH_RE = "|".join(_MONTHS)
_TIME_RE = r"([0-9]{2}):([0-9]{2}):([0-9]{2})"
_IMF = re.compile(rf"(?:{_SHORT_DAYS}), ([0-9]{{2}}) ({_MONTH_RE}) ([0-9]{{4}}) {_TIME_RE} GMT")
_RFC850 = re.compile(rf"(?:{_LONG_DAYS}), ([0-9]{{2}})-({_MONTH_RE})-([0-9]{{2}}) {_TIME_RE} GMT")
_ASCTIME = re.compile(rf"(?:{_SHORT_DAYS}) ({_MONTH_RE}) ([ 0-9][0-9]) {_TIME_RE} ([0-9]{{4}})")


def _shift_years(moment: datetime, years: int) -> datetime:
    """Add calendar years, clamping 29 Feb to 28 Feb (like Java ``plusYears``)."""
    try:
        return moment.replace(year=moment.year + years)
    except ValueError:
        return moment.replace(year=moment.year + years, day=28)


def _rfc850_year(yy: int, now: float, mon: str, day: int, hh: int, mm: int, ss: int) -> int:
    """Resolve a two-digit year: within 50 years of ``now`` (RFC 9110), compared by instant."""
    current = datetime.fromtimestamp(now, UTC).replace(tzinfo=None)
    month = _MONTHS.index(mon) + 1
    year = current.year // 100 * 100 + yy
    candidate = datetime(year, month, day, hh, mm, ss)
    if candidate > _shift_years(current, 50):
        year -= 100
    elif candidate < _shift_years(current, -50):
        year += 100
    return year


def _http_date_epoch(value: str, now: float) -> float | None:
    """Epoch seconds for an IMF-fixdate, RFC 850 or asctime date (all UTC); else None."""
    try:
        if m := _IMF.fullmatch(value):
            day, mon, year = int(m[1]), m[2], int(m[3])
            hh, mm, ss = m[4], m[5], m[6]
        elif m := _RFC850.fullmatch(value):
            day, mon, yy = int(m[1]), m[2], int(m[3])
            hh, mm, ss = m[4], m[5], m[6]
            year = _rfc850_year(yy, now, mon, day, int(hh), int(mm), int(ss))
        elif m := _ASCTIME.fullmatch(value):
            mon, day = m[1], int(m[2])
            hh, mm, ss, year = m[3], m[4], m[5], int(m[6])
        else:
            return None
        when = datetime(year, _MONTHS.index(mon) + 1, day, int(hh), int(mm), int(ss))
        return float(calendar.timegm(when.timetuple()))
    except (ValueError, OverflowError, OSError):
        return None


def parse_retry_after(value: str | None, now: Callable[[], float] = time.time) -> int | None:
    """Parse ``Retry-After`` into whole seconds (capped at one day); invalid or past is None."""
    if value is None:
        return None
    if value.isascii() and value.isdigit():
        digits = value.lstrip("0")
        if len(digits) > 6:
            return _MAX_RETRY_AFTER
        return min(int(digits or "0"), _MAX_RETRY_AFTER)
    try:
        current = now()
        epoch = _http_date_epoch(value, current)
        if epoch is None:
            return None
        delta = epoch - current
        if delta <= 0:
            return None
        return min(math.ceil(delta), _MAX_RETRY_AFTER)
    except (ValueError, OverflowError, OSError):
        return None


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _non_empty(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def error_from_response(
    response: httpx.Response,
    api_key: str | None = None,
    now: Callable[[], float] = time.time,
    *,
    secrets: Sequence[str] = (),
    outcome_unknown: bool = False,
) -> ApiError:
    """Map a non-2xx response to an ``ApiError``. The class depends on the status alone."""
    status = response.status_code
    values = _secret_values(api_key, secrets)
    codes: list[str] = []
    messages: list[str] = []
    request_id: str | None = None
    first: dict[str, Any] = {}
    body: Any
    is_json = True
    truncated = bool(response.extensions.get(TRUNCATED_EXTENSION))
    try:
        if truncated:
            raise ValueError("cut body is trimmed before any parsing")
        if _too_deep(response.content):
            raise ValueError("nested too deeply")
        body = response.json()
    except (ValueError, RecursionError):
        is_json = False
        body = response.text
        if truncated:
            body = _drop_partial_token(body)
    text: str | None = None
    listed: list[str] = []
    if is_json:
        body = redact_json(body, values)
        if isinstance(body, dict):
            errors = body.get("errors")
            if isinstance(errors, list) and errors:
                request_id = _str_or_none(body.get("uuid"))
                for item in errors:
                    if isinstance(item, dict):
                        code = _str_or_none(item.get("code"))
                        if code is not None:
                            codes.append(code)
                        extra = _non_empty(item.get("message"))
                        if extra is not None:
                            listed.append(extra[:_MAX_TEXT_CHARS])
                if isinstance(errors[0], dict):
                    first = errors[0]
                    text = _non_empty(first.get("message"))
            if text is None:
                text = _non_empty(body.get("message"))
    else:
        body = redact_text(body, values)[:_MAX_TEXT_CHARS]
        text = _non_empty(body)
    if text is not None:
        text = text[:_MAX_TEXT_CHARS]
    if listed:
        messages.extend(listed)
    elif text is not None:
        messages.append(text)
    message = f"HTTP {status}: {text}" if text is not None else f"HTTP {status}"
    common: dict[str, Any] = {
        "http_status": status,
        "codes": codes,
        "messages": messages,
        "request_id": request_id,
        "body": body,
    }
    return _build_error(status, message, common, first, response, now, outcome_unknown)


def _build_error(
    status: int,
    message: str,
    common: dict[str, Any],
    first: dict[str, Any],
    response: httpx.Response,
    now: Callable[[], float],
    outcome_unknown: bool,
) -> ApiError:
    if status == 409:
        earlier = None
        fields = [_str_or_none(first.get(k)) for k in ("id", "name", "creation_date")]
        if fields[0] is not None and fields[1] is not None and fields[2] is not None:
            earlier = EarlierList(id=fields[0], name=fields[1], creation_date=fields[2])
        return DuplicateListUploadError(message, earlier_list=earlier, **common)
    if status == 429:
        return RateLimitedError(
            message,
            retry_after=parse_retry_after(response.headers.get("retry-after"), now),
            **common,
        )
    if status in (401, 403):
        return AuthenticationError(message, **common)
    if status == 404:
        return NotFoundError(message, **common)
    if status >= 500:
        return ServerError(message, outcome_unknown=outcome_unknown, **common)
    if status == 400:
        return BadRequestError(message, **common)
    return ApiError(message, **common)
