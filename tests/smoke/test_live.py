"""Live smoke suite (quickstart Q3). Run with ``pytest -m smoke`` and EMAIL_AWESOME_API_KEY and
EMAIL_AWESOME_BASE_URL set. Synthetic @example.com addresses only; async completion is not awaited.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from emailawesome import Callback, EmailAwesome

pytestmark = pytest.mark.smoke

RUN = uuid.uuid4().hex[:8]


def test_account_status_returns_a_balance(client: EmailAwesome) -> None:
    balance = client.account.status().balance
    assert isinstance(balance, (int, type(None)))


def test_realtime_returns_a_status(client: EmailAwesome) -> None:
    result = client.realtime.validate(f"smoke-{RUN}@example.com")
    assert isinstance(result.status, str)
    assert result.status != ""


def test_async_create_returns_an_id(client: EmailAwesome) -> None:
    validation = client.validations.create(
        f"smoke-async-{RUN}@example.com",
        callback=Callback(url="https://example.com/hooks/emailawesome-smoke"),
    )
    assert isinstance(validation.id, str)
    assert validation.id != ""


def test_upload_a_three_row_csv_and_create_an_export_link(
    client: EmailAwesome, tmp_path: Path
) -> None:
    csv = tmp_path / f"smoke-{RUN}.csv"
    rows = "\n".join(f"smoke-{RUN}-{n}@example.com" for n in (1, 2, 3))
    csv.write_text(f"email\n{rows}\n", encoding="utf-8")

    uploaded = client.lists.upload(csv)
    assert isinstance(uploaded.id, str)
    assert uploaded.id != ""

    export = client.lists.export_link(uploaded.id)
    # do not echo the signed link into logs on failure
    assert export.download_link.startswith("https://"), "export link is not https"
