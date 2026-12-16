"""Validation create/get against the Prism mock of the public spec."""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping

from emailawesome import Callback, EmailAwesome, Validation, parse_callback


def test_create_succeeds_and_parses_into_validation(prism_url: str) -> None:
    with EmailAwesome(api_key="ea_contract_test", base_url=prism_url) as client:
        out = client.validations.create(
            "jane@example.com",
            callback=Callback(
                url="https://hooks.example.com/cb", method="PUT", headers={"X-A": "b"}
            ),
        )
    assert isinstance(out, Validation)
    assert isinstance(out.status, str)


def test_get_succeeds_and_parses_into_validation(prism_url: str) -> None:
    with EmailAwesome(api_key="ea_contract_test", base_url=prism_url) as client:
        out = client.validations.get("some-id")
    assert isinstance(out, Validation)
    assert isinstance(out.id, str)


def test_prism_validation_round_trips_through_parse_callback(prism_url: str) -> None:
    with EmailAwesome(api_key="ea_contract_test", base_url=prism_url) as client:
        out = client.validations.get("some-id")
    assert parse_callback(dict(out.raw)).id == out.id
    assert dataclasses.is_dataclass(out)


def test_create_bulk_succeeds_and_parses_into_result(prism_url: str) -> None:
    with EmailAwesome(api_key="ea_contract_test", base_url=prism_url) as client:
        out = client.validations.create_bulk(
            ["jane@example.com"],
            callback=Callback(
                url="https://hooks.example.com/cb", method="PUT", headers={"X-A": "b"}
            ),
        )
    assert isinstance(out.accepted_validations, tuple)
    assert all(isinstance(v, Validation) for v in out.accepted_validations)
    assert isinstance(out.rejected_validations, tuple)
    assert isinstance(out.raw, Mapping)
