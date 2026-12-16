"""Cross-SDK parity for strict field typing and deep-frozen ``raw`` (D1, D9, D13).

A present field of the wrong type is a malformed body (a bare ``ApiError``); absent is ``None``.
``parse_callback`` keeps raising its fixed ``CallbackParseError`` for malformed callbacks.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from typing import Any

import pytest
from test_malformed_body import (
    ACCOUNT,
    BULK,
    DETAILS,
    EXPORT,
    LIST_WIRE,
    OPS,
    REALTIME,
    VALIDATION,
    _assert_malformed,
    _call,
    _mut,
)

from emailawesome import CallbackParseError, parse_callback

Change = Callable[[dict[str, Any]], None]


def _set(key: str, value: Any) -> Change:
    def change(body: dict[str, Any]) -> None:
        body[key] = value

    return change


def _in(parent: str, key: str, value: Any) -> Change:
    def change(body: dict[str, Any]) -> None:
        body[parent][key] = value

    return change


def _drop(key: str) -> Change:
    def change(body: dict[str, Any]) -> None:
        body.pop(key, None)

    return change


# -- (1) lists ------------------------------------------------------------------------------------

LIST_KEYS = ["id", "name", "status", "creation_date", "last_modification_date"]
LIST_BAD = [5, True, ["x"], {"a": 1}]
EMAIL_COUNTS = [
    "valid_emails",
    "invalid_emails",
    "unknown_emails",
    "catch_all_emails",
    "pending_emails",
]
VALIDATION_COUNTS = ["pending", "completed", "failed", "in_progress", "total"]
NOT_AN_OBJECT = ["x", 5, True, [1], [{"a": 1}]]


def _list_cases() -> list[Any]:
    cases: list[Any] = []
    for op in ("lists_upload", "lists_get"):
        for key in [*LIST_KEYS, *(["total_emails"] if op == "lists_upload" else [])]:
            bad = ["5", True, 1.5] if key == "total_emails" else LIST_BAD
            cases += [pytest.param(op, _set(key, v), id=f"{op}-{key}-{v!r}") for v in bad]
    for key in ("id", "download_link"):
        cases += [
            pytest.param("lists_export_link", _set(key, v), id=f"export-{key}-{v!r}")
            for v in LIST_BAD
        ]
    for v in ["x", True, ["x"], {"a": 1}]:
        cases.append(pytest.param("lists_get", _set("progress", v), id=f"get-progress-{v!r}"))
    for v in NOT_AN_OBJECT:
        cases.append(pytest.param("lists_get", _set("email_metrics", v), id=f"em-obj-{v!r}"))
        cases.append(
            pytest.param("lists_get", _set("validation_email_metrics", v), id=f"vem-obj-{v!r}")
        )
        cases.append(
            pytest.param("lists_get", _set("billing_debit_transaction", v), id=f"bdt-obj-{v!r}")
        )
    for key in EMAIL_COUNTS:
        for v in ("5", True, 1.5):
            cases.append(
                pytest.param("lists_get", _in("email_metrics", key, v), id=f"em-{key}-{v!r}")
            )
    for key in VALIDATION_COUNTS:
        for v in ("5", True, 1.5):
            cases.append(
                pytest.param(
                    "lists_get", _in("validation_email_metrics", key, v), id=f"vem-{key}-{v!r}"
                )
            )
    for v in (5, True, ["x"], {"a": 1}):
        cases.append(
            pytest.param(
                "lists_get",
                _set("billing_debit_transaction", {"id": v, "credits": "10"}),
                id=f"bdt-id-{v!r}",
            )
        )
    for v in (5, True, 1.5, ["x"], {"a": 1}):
        cases.append(
            pytest.param(
                "lists_get",
                _set("billing_debit_transaction", {"id": "t-1", "credits": v}),
                id=f"bdt-credits-{v!r}",
            )
        )
    return cases


@pytest.mark.parametrize(("op", "change"), _list_cases())
def test_list_wrong_typed_present_field_is_malformed(op: str, change: Change) -> None:
    _assert_malformed(op, _mut(op, change))


@pytest.mark.parametrize("key", LIST_KEYS)
@pytest.mark.parametrize("op", ["lists_upload", "lists_get"])
def test_list_absent_field_is_none(op: str, key: str) -> None:
    out = _call(op, _mut(op, _drop(key)))
    assert getattr(out, key) is None


def test_upload_absent_total_emails_is_none() -> None:
    out = _call("lists_upload", _mut("lists_upload", _drop("total_emails")))
    assert out.total_emails is None


@pytest.mark.parametrize("key", ["id", "download_link"])
def test_export_link_absent_field_is_none(key: str) -> None:
    out = _call("lists_export_link", _mut("lists_export_link", _drop(key)))
    assert getattr(out, key) is None


@pytest.mark.parametrize(
    "key", ["progress", "email_metrics", "validation_email_metrics", "billing_debit_transaction"]
)
def test_details_absent_field_is_none(key: str) -> None:
    out = _call("lists_get", _mut("lists_get", _drop(key)))
    value = getattr(out, key)
    if key.endswith("metrics"):
        assert value is None or all(v is None for v in vars(value).values())
    else:
        assert value is None


@pytest.mark.parametrize("key", EMAIL_COUNTS)
def test_details_absent_email_count_is_none(key: str) -> None:
    def change(body: dict[str, Any]) -> None:
        del body["email_metrics"][key]

    assert getattr(_call("lists_get", _mut("lists_get", change)).email_metrics, key) is None


@pytest.mark.parametrize("key", VALIDATION_COUNTS)
def test_details_absent_validation_count_is_none(key: str) -> None:
    def change(body: dict[str, Any]) -> None:
        body["validation_email_metrics"].pop(key, None)

    out = _call("lists_get", _mut("lists_get", change))
    assert getattr(out.validation_email_metrics, key) is None


def test_details_absent_debit_fields_are_none() -> None:
    out = _call("lists_get", _mut("lists_get", _set("billing_debit_transaction", {})))
    assert out.billing_debit_transaction is not None
    assert out.billing_debit_transaction.id is None
    assert out.billing_debit_transaction.credits is None


# -- (2) validations and callbacks ----------------------------------------------------------------

VALIDATION_STRINGS = [
    "email_address",
    "email_address_status",
    "creation_date",
    "last_modification_date",
]


def _in_accepted(change: Change) -> Change:
    def wrapped(body: dict[str, Any]) -> None:
        change(body["accepted_validations"][0])

    return wrapped


@pytest.mark.parametrize("key", VALIDATION_STRINGS)
@pytest.mark.parametrize("op", ["create", "get"])
def test_validation_wrong_typed_field_is_malformed(op: str, key: str) -> None:
    _assert_malformed(op, _mut(op, _set(key, 5)))


@pytest.mark.parametrize("key", VALIDATION_STRINGS)
def test_bulk_accepted_wrong_typed_field_is_malformed(key: str) -> None:
    _assert_malformed("create_bulk", _mut("create_bulk", _in_accepted(_set(key, 5))))


@pytest.mark.parametrize("key", VALIDATION_STRINGS)
def test_parse_callback_wrong_typed_field_is_rejected(key: str) -> None:
    body = {**VALIDATION, key: 5}
    for payload in (json.dumps(body), json.dumps(body).encode(), body):
        with pytest.raises(CallbackParseError) as info:
            parse_callback(payload)
        assert str(info.value) == "malformed callback body"
        assert info.value.__cause__ is None
        assert info.value.__context__ is None


# -- (3) account ----------------------------------------------------------------------------------

ACCOUNT_CASES = [
    ("id", 5),
    ("next_renewal_date", 5),
    ("cancel_at", 5),
    ("cancel_at_period_end", "yes"),
]


@pytest.mark.parametrize(("key", "value"), ACCOUNT_CASES)
def test_account_subscription_wrong_typed_field_is_malformed(key: str, value: Any) -> None:
    _assert_malformed("account_status", _mut("account_status", _in("subscription", key, value)))


# -- (4) D13: parse_callback deep-freezes raw -----------------------------------------------------

NESTED: dict[str, Any] = {**VALIDATION, "extra": {"inner": [1, {"deep": "x"}]}}


def _payloads() -> list[Any]:
    return [
        pytest.param(lambda: json.dumps(NESTED), id="str"),
        pytest.param(lambda: json.dumps(NESTED).encode(), id="bytes"),
        pytest.param(lambda: copy.deepcopy(NESTED), id="dict"),
    ]


@pytest.mark.parametrize("make", _payloads())
def test_parse_callback_raw_is_deep_frozen(make: Callable[[], Any]) -> None:
    raw = parse_callback(make()).raw
    with pytest.raises(TypeError):
        raw["id"] = "other"  # type: ignore[index]
    with pytest.raises(TypeError):
        raw["extra"]["inner"] = []
    assert isinstance(raw["extra"]["inner"], tuple)
    with pytest.raises(TypeError):
        raw["extra"]["inner"][1]["deep"] = "y"
    with pytest.raises(TypeError):
        raw["extra"]["inner"][0] = 2  # type: ignore[index]


def test_parse_callback_dict_input_stays_mutable_and_is_decoupled() -> None:
    body = copy.deepcopy(NESTED)
    out = parse_callback(body)
    body["extra"]["inner"].append(9)
    body["extra"]["inner"][1]["deep"] = "changed"
    body["id"] = "mutated"
    body["new"] = 1
    assert out.raw["extra"]["inner"] == (1, {"deep": "x"})
    assert out.raw["id"] == VALIDATION["id"]
    assert "new" not in out.raw
    assert out.id == VALIDATION["id"]
    assert isinstance(body, dict)
    assert isinstance(body["extra"]["inner"], list)


# -- (5) tuples and absent lists ------------------------------------------------------------------


def test_bulk_accepted_and_rejected_are_tuples() -> None:
    out = _call("create_bulk", json.dumps({**BULK, "rejected_validations": [{"e": 1}]}).encode())
    assert isinstance(out.accepted_validations, tuple)
    assert isinstance(out.rejected_validations, tuple)
    assert len(out.accepted_validations) == 1


@pytest.mark.parametrize("op", ["realtime", "realtime_extended"])
def test_realtime_absent_ips_is_empty_tuple(op: str) -> None:
    out = _call(op, _mut(op, _drop("ips")))
    assert out.ips == ()
    assert isinstance(out.ips, tuple)
    assert isinstance(out.mx_records, tuple)


# keep imported fixtures referenced for readers and linters
_ = (ACCOUNT, DETAILS, EXPORT, LIST_WIRE, OPS, REALTIME)
