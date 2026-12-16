"""Account status (GET /api/billing/me) against the Prism mock of the public spec."""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping

import emailawesome
from emailawesome import EmailAwesome


def test_status_succeeds_and_parses_into_an_account_status(prism_url: str) -> None:
    with EmailAwesome(api_key="ea_contract_test", base_url=prism_url) as client:
        out = client.account.status()
    assert isinstance(out, emailawesome.AccountStatus)
    assert dataclasses.is_dataclass(out)
    assert isinstance(out.raw, Mapping)
    assert isinstance(out.balance, int)
    assert not isinstance(out.balance, bool)
    assert out.subscription is None or isinstance(out.subscription, emailawesome.Subscription)
    assert out.top_up is None or isinstance(out.top_up, Mapping)
