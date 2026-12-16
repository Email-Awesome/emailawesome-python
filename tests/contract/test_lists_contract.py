"""createCsvList, getValidationList and createValidationListExport against Prism."""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping

from emailawesome import EmailAwesome


def test_upload_succeeds_and_parses_into_a_validation_list(prism_url: str) -> None:
    with EmailAwesome(api_key="ea_contract_test", base_url=prism_url) as client:
        out = client.lists.upload(b"email\njane@example.com\n", "c-1", filename="emails.csv")
    assert dataclasses.is_dataclass(out)
    assert isinstance(out.id, str)
    assert isinstance(out.status, str)
    assert isinstance(out.raw, Mapping)


def test_get_succeeds_and_parses_into_validation_list_details(prism_url: str) -> None:
    with EmailAwesome(api_key="ea_contract_test", base_url=prism_url) as client:
        out = client.lists.get("some-id")
    assert dataclasses.is_dataclass(out)
    assert isinstance(out.id, str)
    assert isinstance(out.raw, Mapping)
    assert isinstance(out.email_metrics.valid_emails, int)
    assert isinstance(out.validation_email_metrics.in_progress, int)
    assert isinstance(out.validation_email_metrics.total, int)


def test_export_link_succeeds_and_parses_into_a_list_export(prism_url: str) -> None:
    with EmailAwesome(api_key="ea_contract_test", base_url=prism_url) as client:
        out = client.lists.export_link("some-id", statuses=["VALID"])
    assert dataclasses.is_dataclass(out)
    assert isinstance(out.id, str)
    assert isinstance(out.download_link, str)
