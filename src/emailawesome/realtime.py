"""``client.realtime``: synchronous single-email validation."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ._body import json_object, list_or_empty, malformed
from ._text import is_blank
from ._types import freeze, integral_in_range
from .errors import BadRequestError

if TYPE_CHECKING:
    from .client import EmailAwesome

_PATH = "/api/validations/email_validation/realtime/direct"
_STANDARD_TIMEOUT = 15.0
_EXTENDED_TIMEOUT = 40.0


@dataclass(frozen=True)
class MxRecord:
    pref: int | None
    hostname: str | None = field(repr=False)
    priority: int | None = None
    exchange: str | None = field(default=None, repr=False)


@dataclass(frozen=True, repr=False)
class RealtimeResult:
    email_address: str | None
    status: str | None
    classification: str | None
    mx_records: Sequence[MxRecord]
    validator: str | None
    domain: str | None
    root_domain: str | None
    inferred_email_provider: str | None
    ips: Sequence[str]
    raw: Mapping[str, Any] = field(compare=False)
    deliverable: bool | None = None
    risk_level: str | None = None

    def __repr__(self) -> str:
        return (
            f"RealtimeResult(status={self.status!r}, classification={self.classification!r}, "
            f"deliverable={self.deliverable!r}, risk_level={self.risk_level!r}, "
            f"mx_records={len(self.mx_records)}, ips={len(self.ips)})"
        )


_INT32_MIN = -(2**31)
_INT32_MAX = 2**31 - 1
_SCALARS = (
    "email_address",
    "status",
    "classification",
    "validator",
    "domain",
    "root_domain",
    "inferred_email_provider",
    "risk_level",
)


def _mx(item: Any) -> MxRecord | None:
    """Map one wire MX record, or None when malformed (``pref`` must fit a signed 32-bit int)."""
    if not isinstance(item, dict):
        return None
    pref = item.get("pref")
    hostname = item.get("hostname")
    priority = item.get("priority")
    exchange = item.get("exchange")
    if priority is not None:
        priority = integral_in_range(priority, _INT32_MIN, _INT32_MAX)
        if priority is None:
            return None
    if exchange is not None and not isinstance(exchange, str):
        return None
    if pref is not None:
        pref = integral_in_range(pref, _INT32_MIN, _INT32_MAX)
        if pref is None:
            return None
    if hostname is not None and not isinstance(hostname, str):
        return None
    return MxRecord(pref=pref, hostname=hostname, priority=priority, exchange=exchange)


def _to_result(raw: dict[str, Any]) -> RealtimeResult | None:
    """Map the wire object, or None when a field has the wrong type. A null list is empty."""
    if any(raw.get(k) is not None and not isinstance(raw[k], str) for k in _SCALARS):
        return None
    deliverable = raw.get("deliverable")
    if deliverable is not None and not isinstance(deliverable, bool):
        return None
    mx = list_or_empty(raw.get("mx_records"))
    ips = list_or_empty(raw.get("ips"))
    if not isinstance(mx, list) or not isinstance(ips, list):
        return None
    records = [_mx(m) for m in mx]
    if any(r is None for r in records) or not all(isinstance(ip, str) for ip in ips):
        return None
    return RealtimeResult(
        email_address=raw.get("email_address"),
        status=raw.get("status"),
        classification=raw.get("classification"),
        mx_records=tuple(r for r in records if r is not None),
        validator=raw.get("validator"),
        domain=raw.get("domain"),
        root_domain=raw.get("root_domain"),
        inferred_email_provider=raw.get("inferred_email_provider"),
        ips=tuple(ips),
        raw=freeze(raw),
        deliverable=deliverable,
        risk_level=raw.get("risk_level"),
    )


class Realtime:
    """Realtime single-email validation.

    Faster, but may be less conclusive than async validation. Use async validation when accuracy
    matters.

    Never retried. Uses its own timeout (15 s standard, 40 s extended), independent of the
    client default.
    """

    def __init__(self, client: EmailAwesome) -> None:
        self._client = client

    def validate(self, email: str, extended: bool = False) -> RealtimeResult:
        """Validate one email synchronously.

        Faster, but may be less conclusive than async validation. Use async validation when
        accuracy matters.

        ``extended=True`` uses the extended endpoint with a 40 s timeout (standard: 15 s). Never
        retried: on a timeout or network failure the error has ``outcome_unknown`` set to true.
        """
        if not isinstance(email, str) or is_blank(email):
            raise BadRequestError("Invalid email: a non-blank string is required", http_status=400)
        if not isinstance(extended, bool):
            raise BadRequestError("Invalid extended: a bool is required", http_status=400)
        response = self._client._request(
            "POST",
            _PATH + ("/extended" if extended else ""),
            safe=False,
            json={"email_address": email},
            secrets=[email],
            timeout=_EXTENDED_TIMEOUT if extended else _STANDARD_TIMEOUT,
        )
        raw = json_object(response)
        # Raised outside the except block so __context__ is None.
        result = None if raw is None else _to_result(raw)
        if result is None:
            raise malformed(response)
        return result
