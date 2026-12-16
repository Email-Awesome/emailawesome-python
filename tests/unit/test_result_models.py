"""Result model completeness and the realtime outcome.

Pins, items (1) and (3) and the Python-relevant owner decisions:

* (1) ``RealtimeResult.deliverable`` and ``risk_level``, ``MxRecord.priority`` and ``exchange``, and
  ``ValidationEmailMetrics.total`` are read from the wire, never computed; absent gives ``None``.
* (3) Realtime errors carry ``outcome_unknown`` = true on a timeout, a connection error and a 5xx,
  in both modes (guard: implemented already, never pinned).
* D1: result sequences are annotated ``Sequence[...]`` and stored as tuples.
* D9: a missing metric count is ``None``, never 0.
* D13: ``raw`` is immutable all the way down, and every ``raw`` is ``compare=False``.
* D14: ``repr`` shows only ids, statuses and counts.
* D31: ``risk_level`` is an open value: unknown values are kept raw, case preserved.
"""

from __future__ import annotations

import dataclasses
import typing
from collections.abc import Mapping, MutableMapping, MutableSequence, Sequence
from typing import Any

import httpx
import pytest
import respx

import emailawesome
from emailawesome import (
    AccountStatus,
    ApiError,
    BulkValidationResult,
    ConnectionError,
    EmailAwesome,
    ListExport,
    RealtimeResult,
    ServerError,
    Subscription,
    TimeoutError,
    Validation,
    ValidationList,
    ValidationListDetails,
)

KEY = "ea_live_SECRET_0123456789"
BASE = "https://api.emailawesome.com"
DIRECT = f"{BASE}/api/validations/email_validation/realtime/direct"
EXTENDED = f"{DIRECT}/extended"
EMAIL = "jane.private@example.com"

VALIDATION_WIRE: dict[str, Any] = {
    "id": "v-1",
    "status": "PENDING",
    "email_address": "pii.person@example.com",
    "email_address_status": "PENDING",
    "creation_date": "2026-11-01T10:00:00Z",
    "last_modification_date": "2026-11-01T10:00:01Z",
}
REALTIME_WIRE: dict[str, Any] = {
    "email_address": EMAIL,
    "status": "VALID",
    "classification": "VALID",
    "mx_records": [{"pref": 10, "hostname": "mx1.private-host.example"}],
    "validator": "smtp",
    "domain": "private-domain.example",
    "root_domain": "private-domain.example",
    "inferred_email_provider": "google",
    "ips": ["203.0.113.77"],
    "deliverable": True,
    "risk_level": "LOW",
    "future_field": {"nested": [1, {"a": 2}]},
}
DETAILS_WIRE: dict[str, Any] = {
    "id": "l-1",
    "name": "Private Customer List Name",
    "status": "COMPLETE",
    "progress": 100,
    "email_metrics": {
        "valid_emails": 7,
        "invalid_emails": 1,
        "unknown_emails": 1,
        "catch_all_emails": 1,
        "pending_emails": 0,
    },
    "validation_email_metrics": {
        "pending": 0,
        "completed": 10,
        "failed": 0,
        "in_progress": 0,
        "total": 10,
    },
    "billing_debit_transaction": {"id": "tx-1", "credits": "12.5"},
    "creation_date": "2026-11-01T10:00:00Z",
    "last_modification_date": "2026-11-01T10:00:01Z",
}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMAIL_AWESOME_API_KEY", raising=False)


def make(**kw: Any) -> EmailAwesome:
    return EmailAwesome(api_key=KEY, _sleep=lambda _s: None, _random=lambda: 0.0, **kw)


def realtime(wire: dict[str, Any], extended: bool = False) -> RealtimeResult:
    with respx.mock() as router:
        router.route().mock(return_value=httpx.Response(200, json=wire))
        with make() as client:
            return client.realtime.validate(EMAIL, extended=extended)


def details(wire: dict[str, Any]) -> ValidationListDetails:
    with respx.mock() as router:
        router.route().mock(return_value=httpx.Response(200, json=wire))
        with make() as client:
            return client.lists.get("l-1")


def bulk(wire: dict[str, Any]) -> BulkValidationResult:
    with respx.mock() as router:
        router.route().mock(return_value=httpx.Response(200, json=wire))
        with make() as client:
            return client.validations.create_bulk(["a@example.com"])


def uploaded() -> ValidationList:
    wire = {
        "id": "l-1",
        "name": "Private Customer List Name",
        "status": "PENDING",
        "total_emails": 3,
        "creation_date": "c",
        "last_modification_date": "m",
    }
    with respx.mock() as router:
        router.route().mock(return_value=httpx.Response(200, json=wire))
        with make() as client:
            return client.lists.upload(b"email\na@example.com\n", "c-1")


def account() -> AccountStatus:
    wire = {
        "balance": 987654,
        "subscription": {
            "id": "sub-1",
            "plan": {"name": "Secret Plan"},
            "cancel_at_period_end": False,
        },
        "top_up": {"secret_top_up": 1},
    }
    with respx.mock() as router:
        router.route().mock(return_value=httpx.Response(200, json=wire))
        with make() as client:
            return client.account.status()


# -- (1) new fields, read from the wire ----------------------------------------------------------


def test_realtime_deliverable_and_risk_level_are_read_from_the_wire() -> None:
    out = realtime(REALTIME_WIRE)
    assert out.deliverable is True
    assert out.risk_level == "LOW"


def test_realtime_deliverable_is_not_computed_from_status() -> None:
    wire = {**REALTIME_WIRE, "status": "VALID", "deliverable": False, "risk_level": "HIGH"}
    out = realtime(wire)
    assert out.deliverable is False
    assert out.risk_level == "HIGH"


def test_realtime_deliverable_and_risk_level_absent_give_none() -> None:
    wire = {k: v for k, v in REALTIME_WIRE.items() if k not in ("deliverable", "risk_level")}
    out = realtime(wire)  # status is VALID, so a computed value would not be None
    assert out.deliverable is None
    assert out.risk_level is None


@pytest.mark.parametrize("extended", [False, True])
def test_realtime_fields_are_the_same_in_both_modes(extended: bool) -> None:
    out = realtime(REALTIME_WIRE, extended=extended)
    assert out.deliverable is True


@pytest.mark.parametrize("level", ["MEDIUM", "low", "Mixed-Case_Level", ""])
def test_risk_level_is_an_open_value_kept_raw_with_case_preserved(level: str) -> None:
    out = realtime({**REALTIME_WIRE, "risk_level": level})
    assert out.risk_level == level


def test_mx_priority_and_exchange_are_read_from_the_wire_not_computed() -> None:
    wire = {
        **REALTIME_WIRE,
        "mx_records": [
            {"pref": 10, "hostname": "h.example", "priority": 5, "exchange": "x.example"},
            {"pref": 20, "hostname": "only-legacy.example"},
        ],
    }
    first, second = realtime(wire).mx_records
    assert first.priority == 5
    assert first.exchange == "x.example"
    assert (first.pref, first.hostname) == (10, "h.example")
    assert second.priority is None
    assert second.exchange is None


def test_validation_email_metrics_total_is_read_from_the_wire_not_summed() -> None:
    wire = {
        **DETAILS_WIRE,
        "validation_email_metrics": {**DETAILS_WIRE["validation_email_metrics"], "total": 99},
    }
    assert details(wire).validation_email_metrics.total == 99


def test_validation_email_metrics_total_absent_is_none() -> None:
    metrics = {k: v for k, v in DETAILS_WIRE["validation_email_metrics"].items() if k != "total"}
    out = details({**DETAILS_WIRE, "validation_email_metrics": {**metrics, "completed": 4}})
    assert out.validation_email_metrics.total is None


def test_malformed_deliverable_is_an_api_error() -> None:
    with respx.mock() as router:
        router.route().mock(
            return_value=httpx.Response(200, json={**REALTIME_WIRE, "deliverable": "yes"})
        )
        with make() as client, pytest.raises(ApiError):
            client.realtime.validate(EMAIL)


@pytest.mark.parametrize(
    "wire",
    [
        pytest.param({**REALTIME_WIRE, "risk_level": 5}, id="risk_level"),
        pytest.param(
            {**REALTIME_WIRE, "mx_records": [{"pref": 1, "hostname": "h", "exchange": 5}]},
            id="exchange",
        ),
        pytest.param(
            {**REALTIME_WIRE, "mx_records": [{"pref": 1, "hostname": "h", "priority": "1"}]},
            id="priority",
        ),
    ],
)
def test_malformed_new_realtime_fields_are_an_api_error(wire: dict[str, Any]) -> None:
    with respx.mock() as router:
        router.route().mock(return_value=httpx.Response(200, json=wire))
        with make() as client, pytest.raises(ApiError):
            client.realtime.validate(EMAIL)


def test_malformed_total_is_an_api_error() -> None:
    metrics = {**DETAILS_WIRE["validation_email_metrics"], "total": "9"}
    with respx.mock() as router:
        router.route().mock(
            return_value=httpx.Response(
                200, json={**DETAILS_WIRE, "validation_email_metrics": metrics}
            )
        )
        with make() as client, pytest.raises(ApiError):
            client.lists.get("l-1")


def test_rejected_validation_elements_are_deep_frozen() -> None:
    out = bulk(
        {
            "accepted_validations": [],
            "rejected_validations": [
                {"validation": {"email_address": "b@example.com"}, "error": "no"}
            ],
        }
    )
    element = out.rejected_validations[0]
    assert not isinstance(element, MutableMapping)
    assert not isinstance(element["validation"], MutableMapping)
    assert element["validation"]["email_address"] == "b@example.com"
    with pytest.raises(TypeError):
        element["error"] = "x"  # type: ignore[index]
    with pytest.raises(TypeError):
        element["validation"]["email_address"] = "x"


# -- D9: a missing metric count is None (guard) --------------------------------------------------


def test_missing_metric_counts_are_none_never_zero() -> None:
    wire = {
        k: v
        for k, v in DETAILS_WIRE.items()
        if k not in ("email_metrics", "validation_email_metrics")
    }
    out = details(wire)
    for metrics in (out.email_metrics, out.validation_email_metrics):
        for f in dataclasses.fields(metrics):
            assert getattr(metrics, f.name) is None, f.name


def test_present_zero_stays_zero_and_a_missing_sibling_is_none() -> None:
    wire = {**DETAILS_WIRE, "email_metrics": {"valid_emails": 0}}
    out = details(wire)
    assert out.email_metrics.valid_emails == 0
    assert out.email_metrics.invalid_emails is None


# -- (3) realtime outcome_unknown (guard: implemented, never pinned) ------------------------------


@pytest.mark.parametrize("url", [DIRECT, EXTENDED], ids=["standard", "extended"])
@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(httpx.ReadTimeout("t"), id="timeout"),
        pytest.param(httpx.ConnectError("c"), id="connection"),
        pytest.param(httpx.Response(500, json={}), id="500"),
        pytest.param(httpx.Response(502, json={}), id="502"),
        pytest.param(httpx.Response(503, json={}), id="503"),
        pytest.param(httpx.Response(504, json={}), id="504"),
    ],
)
def test_realtime_errors_carry_outcome_unknown(url: str, failure: Any) -> None:
    with respx.mock() as router:
        route = router.route(url=url).mock(
            side_effect=[failure, httpx.Response(200, json=REALTIME_WIRE)]
        )
        with (
            make(max_retries=3) as client,
            pytest.raises((TimeoutError, ConnectionError, ServerError)) as info,
        ):
            client.realtime.validate(EMAIL, extended=url == EXTENDED)
        assert route.call_count == 1
    assert info.value.outcome_unknown is True


# -- D1: Sequence annotations, tuple storage -----------------------------------------------------


def _is_sequence_annotation(cls: type, name: str) -> bool:
    hint = typing.get_type_hints(cls)[name]
    return typing.get_origin(hint) is Sequence or typing.get_origin(hint) is typing.Sequence


@pytest.mark.parametrize(
    ("cls", "name"),
    [
        (BulkValidationResult, "accepted_validations"),
        (BulkValidationResult, "rejected_validations"),
        (RealtimeResult, "mx_records"),
        (RealtimeResult, "ips"),
    ],
)
def test_result_sequences_are_annotated_as_sequence(cls: type, name: str) -> None:
    assert _is_sequence_annotation(cls, name)


def test_realtime_sequences_are_stored_as_tuples() -> None:
    out = realtime(REALTIME_WIRE)
    assert isinstance(out.mx_records, tuple)
    assert isinstance(out.ips, tuple)
    assert out.ips == ("203.0.113.77",)


def test_realtime_absent_sequences_are_empty_tuples() -> None:
    wire = {k: v for k, v in REALTIME_WIRE.items() if k not in ("mx_records", "ips")}
    out = realtime(wire)
    assert out.mx_records == ()
    assert out.ips == ()


def test_bulk_sequences_are_stored_as_tuples() -> None:
    out = bulk(
        {
            "accepted_validations": [VALIDATION_WIRE],
            "rejected_validations": [
                {"validation": {"email_address": "b@example.com"}, "error": "no"}
            ],
        }
    )
    assert isinstance(out.accepted_validations, tuple)
    assert isinstance(out.rejected_validations, tuple)
    assert out.accepted_validations[0].id == "v-1"


def test_bulk_tuples_compare_and_empty_rejected_is_an_empty_tuple() -> None:
    out = bulk({"accepted_validations": [VALIDATION_WIRE], "rejected_validations": []})
    assert out.accepted_validations == (out.accepted_validations[0],)
    assert out.rejected_validations == ()


# -- D13: raw is deep-frozen and never compared --------------------------------------------------


def _all_results() -> list[Any]:
    with respx.mock() as router:
        router.route().mock(return_value=httpx.Response(200, json=VALIDATION_WIRE))
        with make() as client:
            validation = client.validations.get("v-1")
    export_wire = {"id": "e-1", "download_link": "https://dl.example/x?sig=SECRET"}
    with respx.mock() as router:
        router.route().mock(return_value=httpx.Response(200, json=export_wire))
        with make() as client:
            export = client.lists.export_link("l-1")
    acct = account()
    return [
        validation,
        bulk({"accepted_validations": [VALIDATION_WIRE], "rejected_validations": []}),
        uploaded(),
        details(DETAILS_WIRE),
        export,
        realtime(REALTIME_WIRE),
        acct,
        acct.subscription,
    ]


@pytest.mark.parametrize(
    "cls",
    [
        Validation,
        BulkValidationResult,
        ValidationList,
        ValidationListDetails,
        ListExport,
        RealtimeResult,
        AccountStatus,
        Subscription,
    ],
)
def test_every_raw_field_is_excluded_from_comparison(cls: type) -> None:
    by_name = {f.name: f for f in dataclasses.fields(cls)}
    assert by_name["raw"].compare is False


def test_two_results_differing_only_in_raw_are_equal() -> None:
    a = realtime(REALTIME_WIRE)
    b = realtime({**REALTIME_WIRE, "future_field": "other"})
    assert a == b


def test_raw_is_not_a_mutable_mapping_on_any_result() -> None:
    for result in _all_results():
        assert isinstance(result.raw, Mapping), type(result).__name__
        assert not isinstance(result.raw, MutableMapping), type(result).__name__
        with pytest.raises(TypeError):
            result.raw["injected"] = 1


def test_raw_is_frozen_all_the_way_down() -> None:
    out = realtime(REALTIME_WIRE)
    nested = out.raw["future_field"]
    assert not isinstance(nested, MutableMapping)
    items = nested["nested"]
    assert not isinstance(items, MutableSequence)
    assert not isinstance(items[1], MutableMapping)
    assert items[1]["a"] == 2  # unknown fields stay reachable
    with pytest.raises(TypeError):
        items[1]["a"] = 3


def test_account_plan_and_top_up_are_frozen_views_of_raw() -> None:
    out = account()
    assert out.subscription is not None
    assert out.subscription.plan is not None
    assert not isinstance(out.subscription.plan, MutableMapping)
    assert not isinstance(out.top_up, MutableMapping)
    with pytest.raises(TypeError):
        out.top_up["x"] = 1  # type: ignore[index]


# -- D14: repr shows only ids, statuses and counts -----------------------------------------------


def _assert_clean(text: str, *forbidden: str) -> None:
    for item in forbidden:
        assert item not in text, f"{item!r} leaked into {text}"


def test_realtime_repr_has_no_email_domain_hosts_or_ips() -> None:
    text = repr(realtime(REALTIME_WIRE))
    _assert_clean(
        text,
        EMAIL,
        "jane.private",
        "private-domain",
        "private-host",
        "203.0.113.77",
        "google",
        "smtp",
    )
    assert "VALID" in text
    assert "deliverable=True" in text
    assert "risk_level='LOW'" in text


def test_mx_record_repr_has_no_hostname() -> None:
    record = realtime(REALTIME_WIRE).mx_records[0]
    _assert_clean(repr(record), "private-host")


def test_validation_repr_has_no_email_address() -> None:
    with respx.mock() as router:
        router.route().mock(return_value=httpx.Response(200, json=VALIDATION_WIRE))
        with make() as client:
            out = client.validations.get("v-1")
    text = repr(out)
    _assert_clean(text, "pii.person")
    assert "v-1" in text
    assert "PENDING" in text


def test_bulk_repr_has_no_email_address_and_shows_counts() -> None:
    out = bulk(
        {
            "accepted_validations": [VALIDATION_WIRE],
            "rejected_validations": [
                {"validation": {"email_address": "b.private@example.com"}, "error": "e"}
            ],
        }
    )
    text = repr(out)
    _assert_clean(text, "pii.person", "b.private")


def test_list_repr_has_no_name() -> None:
    _assert_clean(repr(uploaded()), "Private Customer List Name")
    assert "l-1" in repr(uploaded())


def test_list_details_repr_has_no_name_and_no_billing() -> None:
    text = repr(details(DETAILS_WIRE))
    _assert_clean(text, "Private Customer List Name", "12.5", "tx-1")
    assert "l-1" in text
    assert "COMPLETE" in text


def test_account_repr_has_no_balance_plan_or_top_up() -> None:
    out = account()
    _assert_clean(repr(out), "987654", "Secret Plan", "secret_top_up")
    assert out.subscription is not None
    _assert_clean(repr(out.subscription), "Secret Plan")
    assert "sub-1" in repr(out.subscription)


def test_export_repr_has_no_download_link() -> None:
    export_wire = {"id": "e-1", "download_link": "https://dl.example/x?sig=SECRET"}
    with respx.mock() as router:
        router.route().mock(return_value=httpx.Response(200, json=export_wire))
        with make() as client:
            out = client.lists.export_link("l-1")
    _assert_clean(repr(out), "SECRET", "dl.example")
    assert "e-1" in repr(out)


def test_public_names_are_exported() -> None:
    assert emailawesome.MxRecord is not None
