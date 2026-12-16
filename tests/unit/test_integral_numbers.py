"""Data-model "Integer range": an integral number written as ``10.0`` or ``1e1``
is judged by its value (valid in range, held as an ``int``) for every count, as it already is for
``balance`` and ``pref``. Booleans, fractions and out-of-range values stay malformed.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from test_malformed_body import (
    DETAILS,
    LIST_WIRE,
    _assert_malformed,
    _call,
)

SENTINEL = "__NUMBER__"
INTEGRAL = ["10.0", "1e1", "1E1", "100e-1", "10.00", "0.0", "-0.0"]
VALUE = {"10.0": 10, "1e1": 10, "1E1": 10, "100e-1": 10, "10.00": 10, "0.0": 0, "-0.0": 0}
BAD = ["10.5", "1e30", "-1e30", "true", "false", '"10"', "9223372036854775808.0", "NaN"]

EMAIL_COUNTS = [
    "valid_emails",
    "invalid_emails",
    "unknown_emails",
    "catch_all_emails",
    "pending_emails",
]
VALIDATION_COUNTS = ["pending", "completed", "failed", "in_progress", "total"]


def _details_body(parent: str, key: str, spelling: str) -> bytes:
    body = json.loads(json.dumps(DETAILS))
    body[parent][key] = SENTINEL
    return json.dumps(body).replace(f'"{SENTINEL}"', spelling).encode()


def _upload_body(spelling: str) -> bytes:
    body = {**LIST_WIRE, "total_emails": SENTINEL}
    return json.dumps(body).replace(f'"{SENTINEL}"', spelling).encode()


def _cases() -> list[Any]:
    out: list[Any] = []
    for key in EMAIL_COUNTS:
        out.append(("email_metrics", key))
    for key in VALIDATION_COUNTS:
        out.append(("validation_email_metrics", key))
    return out


@pytest.mark.parametrize("spelling", INTEGRAL)
@pytest.mark.parametrize(("parent", "key"), _cases())
def test_integral_float_metric_count_is_valid_by_value(
    parent: str, key: str, spelling: str
) -> None:
    out = _call("lists_get", _details_body(parent, key, spelling))
    value = getattr(getattr(out, parent), key)
    assert value == VALUE[spelling]
    assert type(value) is int


@pytest.mark.parametrize("spelling", BAD)
@pytest.mark.parametrize(("parent", "key"), _cases())
def test_non_integral_bool_or_out_of_range_metric_count_is_malformed(
    parent: str, key: str, spelling: str
) -> None:
    _assert_malformed("lists_get", _details_body(parent, key, spelling))


@pytest.mark.parametrize("spelling", INTEGRAL)
def test_integral_float_total_emails_is_valid_by_value(spelling: str) -> None:
    out = _call("lists_upload", _upload_body(spelling))
    assert out.total_emails == VALUE[spelling]
    assert type(out.total_emails) is int


@pytest.mark.parametrize("spelling", BAD)
def test_non_integral_bool_or_out_of_range_total_emails_is_malformed(spelling: str) -> None:
    _assert_malformed("lists_upload", _upload_body(spelling))


@pytest.mark.parametrize("spelling", ["0.5", "12.5", "1e-1"])
def test_progress_keeps_fractions(spelling: str) -> None:
    body = json.dumps({**DETAILS, "progress": SENTINEL}).replace(f'"{SENTINEL}"', spelling)
    out = _call("lists_get", body.encode())
    assert out.progress == float(spelling)
