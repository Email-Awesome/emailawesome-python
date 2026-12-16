"""Realtime validation (standard and extended) against the Prism mock of the spec."""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping

import emailawesome
from emailawesome import EmailAwesome


def test_standard_succeeds_and_parses_into_a_realtime_result(prism_url: str) -> None:
    with EmailAwesome(api_key="ea_contract_test", base_url=prism_url) as client:
        out = client.realtime.validate("jane@example.com")
    assert isinstance(out, emailawesome.RealtimeResult)
    assert dataclasses.is_dataclass(out)
    assert isinstance(out.raw, Mapping)
    assert isinstance(out.mx_records, tuple)
    assert isinstance(out.ips, tuple)
    # The bundle example carries both read-only fields; they are read from the wire.
    assert isinstance(out.deliverable, bool)  # type: ignore[attr-defined]
    assert isinstance(out.risk_level, str)  # type: ignore[attr-defined]
    for record in out.mx_records:
        assert isinstance(record.priority, int)  # type: ignore[attr-defined]
        assert isinstance(record.exchange, str)  # type: ignore[attr-defined]


def test_extended_succeeds_and_parses_into_a_realtime_result(prism_url: str) -> None:
    with EmailAwesome(api_key="ea_contract_test", base_url=prism_url) as client:
        out = client.realtime.validate("jane@example.com", extended=True)
    assert isinstance(out, emailawesome.RealtimeResult)
    assert isinstance(out.raw, Mapping)
    assert isinstance(out.mx_records, tuple)
    assert isinstance(out.ips, tuple)
    # The same fields as the standard case.
    assert isinstance(out.deliverable, bool)  # type: ignore[attr-defined]
    assert isinstance(out.risk_level, str)  # type: ignore[attr-defined]
    for record in out.mx_records:
        assert isinstance(record.priority, int)  # type: ignore[attr-defined]
        assert isinstance(record.exchange, str)  # type: ignore[attr-defined]
