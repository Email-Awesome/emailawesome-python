"""``client.account``: the billing account status."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ._body import json_object, malformed
from ._types import freeze, integral_in_range, is_typed

if TYPE_CHECKING:
    from .client import EmailAwesome

_PATH = "/api/billing/me"


@dataclass(frozen=True)
class Subscription:
    """The subscription of an account.

    Unhashable: ``plan`` is a frozen mapping, which is unhashable, so ``hash(subscription)``
    raises ``TypeError`` (a frozen dataclass hashes its compared fields). Compare with ``==``.
    ``raw`` (frozen, not a ``dict``, so not ``json.dumps``-able) is excluded from comparison.
    """

    id: str | None
    plan: Mapping[str, Any] | None = field(repr=False)
    next_renewal_date: str | None = field(repr=False)
    cancel_at_period_end: bool | None
    cancel_at: str | None = field(repr=False)
    raw: Mapping[str, Any] = field(compare=False, repr=False)


@dataclass(frozen=True)
class AccountStatus:
    """Account status. ``balance`` is customer-confidential and is kept out of ``repr``."""

    balance: int | None = field(repr=False)
    subscription: Subscription | None
    top_up: Mapping[str, Any] | None = field(repr=False)
    raw: Mapping[str, Any] = field(compare=False, repr=False)


_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1


def _valid_subscription(raw: dict[str, Any]) -> bool:
    return (
        is_typed(raw.get("id"), str)
        and is_typed(raw.get("plan"), dict)
        and is_typed(raw.get("next_renewal_date"), str)
        and is_typed(raw.get("cancel_at_period_end"), bool)
        and is_typed(raw.get("cancel_at"), str)
    )


def _to_subscription(raw: dict[str, Any]) -> Subscription:
    frozen = freeze(raw)
    return Subscription(
        id=frozen.get("id"),
        plan=frozen.get("plan"),
        next_renewal_date=frozen.get("next_renewal_date"),
        cancel_at_period_end=frozen.get("cancel_at_period_end"),
        cancel_at=frozen.get("cancel_at"),
        raw=frozen,
    )


class Account:
    def __init__(self, client: EmailAwesome) -> None:
        self._client = client

    def status(self) -> AccountStatus:
        """Fetch the account status (credit balance, subscription, top-up quote).

        Retried as a safe operation.
        """
        response = self._client._request("GET", _PATH, safe=True)
        raw = json_object(response)
        # Raised outside any except block so __context__ is None.
        if raw is None:
            raise malformed(response)
        balance = raw.get("balance")
        if balance is not None:
            balance = integral_in_range(balance, _INT64_MIN, _INT64_MAX)
            if balance is None:
                raise malformed(response)
        sub = raw.get("subscription")
        top_up = raw.get("top_up")
        if (
            not is_typed(sub, dict)
            or not is_typed(top_up, dict)
            or (sub is not None and not _valid_subscription(sub))
        ):
            raise malformed(response)
        return AccountStatus(
            balance=balance,
            subscription=_to_subscription(sub) if sub is not None else None,
            top_up=freeze(top_up) if top_up is not None else None,
            raw=freeze(raw),
        )
