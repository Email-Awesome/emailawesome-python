"""Malformed 2xx bodies raise the base ``ApiError`` in every operation.

Table-driven, one row per (operation, body). Pinned for each row:

* the exception class is exactly ``ApiError`` (not a subclass such as ``ServerError``);
* ``http_status`` is the real 2xx status of the response;
* ``codes`` and ``messages`` are empty, and the error carries no ``__cause__`` / ``__context__``
  (no parse error, KeyError or TypeError leaks);
* the message text is NOT asserted: it waits for D11.

Decisions folded in: D10 (an explicit JSON ``null`` list means empty; a Validation missing ``id`` or
``status``, or with a non-string one, is malformed) and D24 (one leading UTF-8 BOM is stripped from
a callback body). Rows that already pass are guards and are named ``guard`` in their ids.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
import respx

from emailawesome import ApiError, CallbackParseError, EmailAwesome, parse_callback

KEY = "ea_live_SECRET_0123456789"

VALIDATION: dict[str, Any] = {
    "id": "v-1",
    "status": "COMPLETE",
    "email_address": "jane@example.com",
    "email_address_status": "VALID",
    "creation_date": "2026-11-01T10:00:00Z",
    "last_modification_date": "2026-11-01T10:00:05Z",
}
BULK: dict[str, Any] = {"accepted_validations": [VALIDATION], "rejected_validations": []}
LIST_WIRE: dict[str, Any] = {
    "id": "l-1",
    "name": "emails.csv",
    "status": "PENDING",
    "total_emails": 3,
    "creation_date": "2026-11-01T10:00:00Z",
    "last_modification_date": "2026-11-01T10:00:01Z",
}
DETAILS: dict[str, Any] = {
    **LIST_WIRE,
    "progress": 0.5,
    "email_metrics": {
        "valid_emails": 1,
        "invalid_emails": 1,
        "unknown_emails": 0,
        "catch_all_emails": 0,
        "pending_emails": 1,
    },
    "validation_email_metrics": {"pending": 1, "completed": 2, "failed": 0, "in_progress": 0},
    "billing_debit_transaction": None,
}
EXPORT: dict[str, Any] = {"id": "e-1", "download_link": "https://files.example.com/x?sig=abc"}
REALTIME: dict[str, Any] = {
    "email_address": "jane@example.com",
    "status": "VALID",
    "classification": "DELIVERABLE",
    "mx_records": [{"pref": 10, "hostname": "mx.example.com"}],
    "validator": "smtp",
    "domain": "example.com",
    "root_domain": "example.com",
    "inferred_email_provider": "other",
    "ips": ["192.0.2.1"],
}
ACCOUNT: dict[str, Any] = {
    "id": "w1",
    "balance": 1250,
    "subscription": {
        "id": "sub_1",
        "plan": {"name": "pro"},
        "next_renewal_date": "2026-12-01T00:00:00Z",
        "cancel_at_period_end": False,
        "cancel_at": None,
    },
    "top_up": {"enabled": True},
}

Op = Callable[[EmailAwesome], Any]

# name -> (call, wire status of a good response, good body)
OPS: dict[str, tuple[Op, int, dict[str, Any]]] = {
    "create": (lambda c: c.validations.create("jane@example.com"), 201, VALIDATION),
    "create_bulk": (lambda c: c.validations.create_bulk(["jane@example.com"]), 201, BULK),
    "get": (lambda c: c.validations.get("v-1"), 200, VALIDATION),
    "lists_upload": (lambda c: c.lists.upload(b"email\njane@example.com\n"), 201, LIST_WIRE),
    "lists_get": (lambda c: c.lists.get("l-1"), 200, DETAILS),
    "lists_export_link": (lambda c: c.lists.export_link("l-1"), 201, EXPORT),
    "realtime": (lambda c: c.realtime.validate("jane@example.com"), 200, REALTIME),
    "realtime_extended": (
        lambda c: c.realtime.validate("jane@example.com", extended=True),
        200,
        REALTIME,
    ),
    "account_status": (lambda c: c.account.status(), 200, ACCOUNT),
}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMAIL_AWESOME_API_KEY", raising=False)


def _call(op: str, body: bytes) -> Any:
    call, status, _ = OPS[op]
    with respx.mock() as router:
        router.route().mock(return_value=httpx.Response(status, content=body))
        with EmailAwesome(api_key=KEY, _sleep=lambda _s: None, _random=lambda: 0.0) as client:
            return call(client)


def _mut(op: str, change: Callable[[dict[str, Any]], None]) -> bytes:
    body = copy.deepcopy(OPS[op][2])
    change(body)
    return json.dumps(body).encode()


def _assert_malformed(op: str, body: bytes) -> None:
    with pytest.raises(ApiError) as info:
        _call(op, body)
    err = info.value
    assert type(err) is ApiError
    assert err.http_status == OPS[op][1]
    assert err.codes == []
    assert err.messages == []
    assert err.__cause__ is None
    assert err.__context__ is None


# -- (1) empty 2xx body and (2) non-object JSON body, every operation ---------------------------

NOT_AN_OBJECT = [
    pytest.param(b"", id="empty"),
    pytest.param(b"[]", id="array"),
    pytest.param(b'[{"id": "v-1"}]', id="array-of-objects"),
    pytest.param(b'"text"', id="string"),
    pytest.param(b"5", id="number"),
    pytest.param(b"true", id="true"),
    pytest.param(b"null", id="null"),
    pytest.param(b"{", id="truncated-guard"),
    pytest.param(b"not json at all", id="plain-text-guard"),
]


@pytest.mark.parametrize("body", NOT_AN_OBJECT)
@pytest.mark.parametrize("op", list(OPS))
def test_non_object_body_is_base_api_error(op: str, body: bytes) -> None:
    _assert_malformed(op, body)


# -- good bodies still pass (guard) ---------------------------------------------------------------


@pytest.mark.parametrize("op", list(OPS))
def test_guard_well_formed_body_is_accepted(op: str) -> None:
    assert _call(op, json.dumps(OPS[op][2]).encode()) is not None


# -- D10: a Validation needs a string id and status (create, get, bulk accepted) -----------------


def _drop(key: str) -> Callable[[dict[str, Any]], None]:
    return lambda d: d.pop(key)


def _set(key: str, value: Any) -> Callable[[dict[str, Any]], None]:
    return lambda d: d.__setitem__(key, value)


def _in_accepted(change: Callable[[dict[str, Any]], None]) -> Callable[[dict[str, Any]], None]:
    return lambda d: change(d["accepted_validations"][0])


VALIDATION_FIELD_CASES: list[tuple[str, Callable[[dict[str, Any]], None]]] = [
    ("id-missing", _drop("id")),
    ("id-null", _set("id", None)),
    ("id-number", _set("id", 5)),
    ("id-object", _set("id", {"a": 1})),
    ("status-missing", _drop("status")),
    ("status-null", _set("status", None)),
    ("status-number", _set("status", 7)),
    ("status-list", _set("status", ["COMPLETE"])),
]


@pytest.mark.parametrize(
    ("label", "change"), VALIDATION_FIELD_CASES, ids=[c[0] for c in VALIDATION_FIELD_CASES]
)
@pytest.mark.parametrize("op", ["create", "get"])
def test_d10_validation_without_string_id_or_status(
    op: str, label: str, change: Callable[[dict[str, Any]], None]
) -> None:
    _assert_malformed(op, _mut(op, change))


@pytest.mark.parametrize(
    ("label", "change"), VALIDATION_FIELD_CASES, ids=[c[0] for c in VALIDATION_FIELD_CASES]
)
def test_d10_bulk_accepted_validation_without_string_id_or_status(
    label: str, change: Callable[[dict[str, Any]], None]
) -> None:
    _assert_malformed("create_bulk", _mut("create_bulk", _in_accepted(change)))


# -- (3) create_bulk lists -------------------------------------------------------------------------

BULK_BAD_LISTS = [
    ("accepted-string", _set("accepted_validations", "x")),
    ("accepted-object", _set("accepted_validations", {"id": "v-1"})),
    ("accepted-number", _set("accepted_validations", 3)),
    ("accepted-element-string", _set("accepted_validations", ["x"])),
    ("accepted-element-null", _set("accepted_validations", [None])),
    ("accepted-element-array", _set("accepted_validations", [[1]])),
    ("rejected-string", _set("rejected_validations", "x")),
    ("rejected-object", _set("rejected_validations", {"a": 1})),
    ("rejected-number", _set("rejected_validations", 3)),
    ("rejected-element-string", _set("rejected_validations", ["x"])),
    ("rejected-element-null", _set("rejected_validations", [None])),
    ("rejected-element-number", _set("rejected_validations", [4])),
]


@pytest.mark.parametrize(("label", "change"), BULK_BAD_LISTS, ids=[c[0] for c in BULK_BAD_LISTS])
def test_bulk_list_not_an_array_of_objects(
    label: str, change: Callable[[dict[str, Any]], None]
) -> None:
    _assert_malformed("create_bulk", _mut("create_bulk", change))


@pytest.mark.parametrize("key", ["accepted_validations", "rejected_validations"])
def test_bulk_missing_list_is_empty(key: str) -> None:
    out = _call("create_bulk", _mut("create_bulk", _drop(key)))
    assert getattr(out, key) == ()


@pytest.mark.parametrize("key", ["accepted_validations", "rejected_validations"])
def test_d10_bulk_null_list_is_empty(key: str) -> None:
    out = _call("create_bulk", _mut("create_bulk", _set(key, None)))
    assert getattr(out, key) == ()


# -- (4) account scalars and objects --------------------------------------------------------------


def _sub(key: str, value: Any) -> Callable[[dict[str, Any]], None]:
    return lambda d: d["subscription"].__setitem__(key, value)


ACCOUNT_BAD = [
    ("balance-fraction", _set("balance", 1.5)),
    ("balance-true", _set("balance", True)),
    ("balance-false", _set("balance", False)),
    ("balance-string", _set("balance", "5")),
    ("balance-object", _set("balance", {})),
    ("balance-beyond-long", _set("balance", 2**63)),
    ("balance-below-long", _set("balance", -(2**63) - 1)),
    ("subscription-string", _set("subscription", "x")),
    ("subscription-array", _set("subscription", [])),
    ("subscription-number", _set("subscription", 5)),
    ("subscription-true", _set("subscription", True)),
    ("top_up-string", _set("top_up", "x")),
    ("top_up-array", _set("top_up", [])),
    ("top_up-number", _set("top_up", 5)),
    ("plan-string", _sub("plan", "pro")),
    ("plan-array", _sub("plan", [])),
    ("plan-number", _sub("plan", 5)),
    ("subscription-id-number", _sub("id", 5)),
    ("subscription-next_renewal_date-number", _sub("next_renewal_date", 5)),
    ("subscription-cancel_at-number", _sub("cancel_at", 5)),
    ("subscription-cancel_at_period_end-string", _sub("cancel_at_period_end", "yes")),
    ("subscription-cancel_at_period_end-number", _sub("cancel_at_period_end", 1)),
]


@pytest.mark.parametrize(("label", "change"), ACCOUNT_BAD, ids=[c[0] for c in ACCOUNT_BAD])
def test_account_wrong_typed_field(label: str, change: Callable[[dict[str, Any]], None]) -> None:
    _assert_malformed("account_status", _mut("account_status", change))


@pytest.mark.parametrize(
    "change",
    [
        _set("balance", None),
        _drop("balance"),
        _set("subscription", None),
        _drop("subscription"),
        _set("top_up", None),
        _drop("top_up"),
        _sub("plan", None),
        _sub("cancel_at", None),
        _set("balance", 2**53 - 1),
        _set("balance", 2**53 + 1),
        _set("balance", 2**63 - 1),
    ],
    ids=[
        "balance-null",
        "balance-missing",
        "subscription-null",
        "subscription-missing",
        "top_up-null",
        "top_up-missing",
        "plan-null",
        "cancel_at-null",
        "balance-max-safe-int",
        "balance-above-2-53-guard",
        "balance-max-long-guard",
    ],
)
def test_guard_account_null_or_missing_is_accepted(
    change: Callable[[dict[str, Any]], None],
) -> None:
    assert _call("account_status", _mut("account_status", change)) is not None


# -- (5) realtime, standard and extended ----------------------------------------------------------

REALTIME_BAD = [
    ("email_address-number", _set("email_address", 5)),
    ("status-number", _set("status", 5)),
    ("status-object", _set("status", {})),
    ("classification-number", _set("classification", 5)),
    ("classification-list", _set("classification", ["x"])),
    ("validator-number", _set("validator", 5)),
    ("domain-number", _set("domain", 5)),
    ("root_domain-bool", _set("root_domain", True)),
    ("inferred_email_provider-number", _set("inferred_email_provider", 5)),
    ("mx_records-string", _set("mx_records", "x")),
    ("mx_records-object", _set("mx_records", {"pref": 1})),
    ("mx_records-element-string", _set("mx_records", ["x"])),
    ("mx_records-element-null", _set("mx_records", [None])),
    ("mx_pref-fraction", _set("mx_records", [{"pref": 1.5, "hostname": "mx"}])),
    ("mx_pref-string", _set("mx_records", [{"pref": "10", "hostname": "mx"}])),
    ("mx_pref-true", _set("mx_records", [{"pref": True, "hostname": "mx"}])),
    ("mx_pref-beyond-long", _set("mx_records", [{"pref": 2**63, "hostname": "mx"}])),
    ("mx_pref-beyond-int32", _set("mx_records", [{"pref": 2**31, "hostname": "mx"}])),
    ("mx_pref-below-int32", _set("mx_records", [{"pref": -(2**31) - 1, "hostname": "mx"}])),
    ("mx_hostname-number", _set("mx_records", [{"pref": 10, "hostname": 5}])),
    ("ips-string", _set("ips", "192.0.2.1")),
    ("ips-object", _set("ips", {"a": "b"})),
    ("ips-number", _set("ips", 5)),
    ("ips-element-number", _set("ips", ["192.0.2.1", 5])),
    ("ips-element-null", _set("ips", [None])),
    ("ips-element-list", _set("ips", [["x"]])),
]


@pytest.mark.parametrize(("label", "change"), REALTIME_BAD, ids=[c[0] for c in REALTIME_BAD])
@pytest.mark.parametrize("op", ["realtime", "realtime_extended"])
def test_realtime_wrong_typed_field(
    op: str, label: str, change: Callable[[dict[str, Any]], None]
) -> None:
    _assert_malformed(op, _mut(op, change))


@pytest.mark.parametrize(
    "change",
    [
        _set("ips", None),
        _drop("ips"),
        _set("mx_records", None),
        _drop("mx_records"),
        _set("status", None),
        _drop("status"),
        _set("domain", None),
    ],
    ids=[
        "ips-null",
        "ips-missing",
        "mx_records-null",
        "mx_records-missing",
        "status-null",
        "status-missing",
        "domain-null",
    ],
)
@pytest.mark.parametrize("op", ["realtime", "realtime_extended"])
def test_guard_realtime_null_or_missing_is_accepted_and_lists_empty(
    op: str, change: Callable[[dict[str, Any]], None]
) -> None:
    out = _call(op, _mut(op, change))
    assert out.ips in ((), tuple(REALTIME["ips"]))
    assert isinstance(out.mx_records, tuple)


@pytest.mark.parametrize("key", ["ips", "mx_records"])
@pytest.mark.parametrize("op", ["realtime", "realtime_extended"])
def test_d10_realtime_null_list_is_empty(op: str, key: str) -> None:
    out = _call(op, _mut(op, _set(key, None)))
    assert getattr(out, key) == ()


# -- D24: one leading UTF-8 BOM is stripped from a callback body ----------------------------------

BOM = "﻿"
CALLBACK_JSON = json.dumps(VALIDATION)


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(BOM + CALLBACK_JSON, id="str"),
        pytest.param((BOM + CALLBACK_JSON).encode("utf-8"), id="bytes"),
        pytest.param(bytearray((BOM + CALLBACK_JSON).encode("utf-8")), id="bytearray"),
        pytest.param(memoryview((BOM + CALLBACK_JSON).encode("utf-8")), id="memoryview"),
    ],
)
def test_d24_one_leading_bom_is_stripped(body: Any) -> None:
    out = parse_callback(body)
    assert out.id == "v-1"
    assert out.status == "COMPLETE"


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(BOM + BOM + CALLBACK_JSON, id="double-bom-str"),
        pytest.param((BOM + BOM + CALLBACK_JSON).encode("utf-8"), id="double-bom-bytes"),
        pytest.param(CALLBACK_JSON[:1] + BOM + CALLBACK_JSON[1:], id="inner-bom-guard"),
        pytest.param(BOM, id="bom-only-guard"),
        pytest.param(BOM + "[]", id="bom-then-array-guard"),
        pytest.param(BOM + json.dumps({**VALIDATION, "id": 5}), id="bom-then-bad-id-guard"),
    ],
)
def test_d24_only_one_bom_and_the_rest_is_still_validated(body: Any) -> None:
    with pytest.raises(CallbackParseError) as info:
        parse_callback(body)
    assert info.value.__cause__ is None
    assert info.value.__context__ is None


# -- int32 pref bounds, exponent balance, trailing content ---------------------


@pytest.mark.parametrize("pref", [2**31 - 1, -(2**31)], ids=["int32-max-guard", "int32-min-guard"])
@pytest.mark.parametrize("op", ["realtime", "realtime_extended"])
def test_guard_mx_pref_int32_bounds_are_accepted(op: str, pref: int) -> None:
    out = _call(op, _mut(op, _set("mx_records", [{"pref": pref, "hostname": "mx"}])))
    assert out.mx_records[0].pref == pref


def test_balance_exponent_form_is_malformed() -> None:
    raw = json.dumps(ACCOUNT).replace('"balance": 1250', '"balance": 1e30').encode()
    assert b"1e30" in raw
    _assert_malformed("account_status", raw)


@pytest.mark.parametrize("trailing", [b" x", b"{}", b" {}", b",", b"\x00"], ids=repr)
@pytest.mark.parametrize("op", list(OPS))
def test_trailing_content_after_object_is_malformed(op: str, trailing: bytes) -> None:
    _assert_malformed(op, json.dumps(OPS[op][2]).encode() + trailing)
