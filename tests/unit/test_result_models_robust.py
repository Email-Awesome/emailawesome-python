"""Bounded freeze depth and copy/pickle/asdict-safe frozen results.

* B1: a body that ``json.loads`` accepts but is nested deeper than ``freeze`` can recurse must be
  the documented malformed error, never a bare ``RecursionError``.
* B2: ``dataclasses.asdict``, ``copy.deepcopy`` and ``pickle`` keep working on every result model
  while ``raw`` (and ``Subscription.plan`` / ``AccountStatus.top_up``) stay deep-frozen mappings.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import pickle
from collections.abc import Mapping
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
)

from emailawesome import CallbackParseError, parse_callback

DEPTHS = [600, 900]


def _nest(depth: int) -> str:
    text = "[" * depth + "]" * depth
    try:
        json.loads(text)
    except RecursionError:
        pytest.skip(f"json.loads itself rejects depth {depth}")
    return text


def _deep_body(op: str, depth: int) -> bytes:
    base = json.dumps(OPS[op][2])
    return (base[:-1] + ',"x":' + _nest(depth) + "}").encode()


# -- B1 -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("depth", DEPTHS)
def test_callback_deeply_nested_is_callback_parse_error(depth: int) -> None:
    body = '{"id":"a","status":"COMPLETE","x":' + _nest(depth) + "}"
    with pytest.raises(CallbackParseError) as info:
        parse_callback(body)
    assert info.value.__cause__ is None
    assert info.value.__context__ is None


@pytest.mark.parametrize("depth", DEPTHS)
@pytest.mark.parametrize("op", list(OPS))
def test_deeply_nested_2xx_body_is_base_api_error(op: str, depth: int) -> None:
    _assert_malformed(op, _deep_body(op, depth))


# -- B2 -------------------------------------------------------------------------------------------

WIRES: dict[str, tuple[str, dict[str, Any]]] = {
    "validation-get": ("get", VALIDATION),
    "bulk": ("create_bulk", BULK),
    "realtime": ("realtime", REALTIME),
    "list": ("lists_upload", LIST_WIRE),
    "list-details": ("lists_get", DETAILS),
    "export": ("lists_export_link", EXPORT),
    "account": ("account_status", ACCOUNT),
}


def _result(name: str) -> Any:
    if name == "callback":
        return parse_callback(json.dumps(VALIDATION))
    op, wire = WIRES[name]
    return _call(op, json.dumps(wire).encode())


def _wire(name: str) -> dict[str, Any]:
    return VALIDATION if name == "callback" else WIRES[name][1]


NAMES = ["callback", *WIRES]


def _has_nested_mapping(raw: Any) -> bool:
    return any(isinstance(v, Mapping) for v in raw.values())


@pytest.mark.parametrize("name", NAMES)
def test_asdict_works_and_raw_equals_wire(name: str) -> None:
    out = dataclasses.asdict(_result(name))
    assert out["raw"] == _wire(name)


def test_asdict_account_plan_and_top_up() -> None:
    out = dataclasses.asdict(_result("account"))
    assert out["top_up"] == ACCOUNT["top_up"]
    assert out["subscription"]["plan"] == ACCOUNT["subscription"]["plan"]


@pytest.mark.parametrize("name", NAMES)
def test_deepcopy_returns_equal_object(name: str) -> None:
    original = _result(name)
    assert copy.deepcopy(original) == original


@pytest.mark.parametrize("name", NAMES)
def test_pickle_round_trip_is_equal_and_still_frozen(name: str) -> None:
    original = _result(name)
    again = pickle.loads(pickle.dumps(original))  # noqa: S301
    assert again == original
    assert isinstance(again.raw, Mapping)
    with pytest.raises(TypeError):
        again.raw["injected"] = 1
    nested = [v for v in again.raw.values() if isinstance(v, Mapping)]
    for inner in nested:
        with pytest.raises(TypeError):
            inner["injected"] = 1


def test_pickle_account_keeps_plan_and_top_up_frozen() -> None:
    again = pickle.loads(pickle.dumps(_result("account")))  # noqa: S301
    assert isinstance(again.top_up, Mapping)
    assert isinstance(again.subscription.plan, Mapping)
    with pytest.raises(TypeError):
        again.top_up["x"] = 1
    with pytest.raises(TypeError):
        again.subscription.plan["x"] = 1
    with pytest.raises(TypeError):
        again.raw["subscription"]["plan"]["x"] = 1


def test_pickle_realtime_mx_records_round_trip() -> None:
    original = _result("realtime")
    again = pickle.loads(pickle.dumps(original))  # noqa: S301
    assert again.mx_records == original.mx_records
    assert again.mx_records  # non-empty


# -- fix cycle 2: exact nesting boundary ----------------------------------------------------------
# depth = containers (objects and arrays together) on the longest path, the top-level body = 1.
# An empty container counts; scalars add nothing. depth <= 100 is accepted, >= 101 is malformed.

LIMIT = 100
SHAPES = ["arrays", "objects", "mixed"]
BOTTOMS = ["empty", "scalar"]


def _depth_of(value: Any) -> int:
    """Independent iterative depth computation (no recursion, shared nodes visited per path)."""
    best = 0
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        node, level = stack.pop()
        if isinstance(node, Mapping):
            best = max(best, level + 1)
            stack.extend((v, level + 1) for v in node.values())
        elif isinstance(node, list | tuple):
            best = max(best, level + 1)
            stack.extend((v, level + 1) for v in node)
    return best


def _nested_value(shape: str, bottom: str, levels: int) -> Any:
    """A value with exactly ``levels`` nested containers; asserts its own computed depth."""

    def wrap(kind_index: int, inner: Any) -> Any:
        as_object = shape == "objects" or (shape == "mixed" and kind_index % 2 == 0)
        return {"y": inner} if as_object else [inner]

    def innermost(kind_index: int) -> Any:
        as_object = shape == "objects" or (shape == "mixed" and kind_index % 2 == 0)
        if as_object:
            return {} if bottom == "empty" else {"y": 1}
        return [] if bottom == "empty" else [1]

    value = innermost(levels - 1)
    for index in range(levels - 2, -1, -1):
        value = wrap(index, value)
    assert _depth_of(value) == levels
    return value


def _body_with_total_depth(base: dict[str, Any], shape: str, bottom: str, total: int) -> str:
    wire = {**base, "x": _nested_value(shape, bottom, total - 1)}
    assert _depth_of(wire) == total
    return json.dumps(wire)


def test_depth_helper_is_self_checking() -> None:
    assert _depth_of({}) == 1
    assert _depth_of({"a": [1]}) == 2
    assert _depth_of({"a": []}) == 2
    assert _depth_of({"a": [], "b": [[{}]]}) == 4


BOUNDARY = [
    pytest.param(shape, bottom, id=f"{shape}-{bottom}") for shape in SHAPES for bottom in BOTTOMS
]


@pytest.mark.parametrize(("shape", "bottom"), BOUNDARY)
def test_callback_depth_100_accepted(shape: str, bottom: str) -> None:
    body = _body_with_total_depth(VALIDATION, shape, bottom, LIMIT)
    result = parse_callback(body)
    assert result.raw["x"] is not None
    assert _depth_of(dataclasses.asdict(result)["raw"]) == LIMIT


@pytest.mark.parametrize(("shape", "bottom"), BOUNDARY)
def test_callback_depth_101_is_callback_parse_error(shape: str, bottom: str) -> None:
    body = _body_with_total_depth(VALIDATION, shape, bottom, LIMIT + 1)
    with pytest.raises(CallbackParseError) as info:
        parse_callback(body)
    assert info.value.__cause__ is None
    assert info.value.__context__ is None


@pytest.mark.parametrize(("shape", "bottom"), BOUNDARY)
@pytest.mark.parametrize("op", list(OPS))
def test_2xx_depth_100_accepted(op: str, shape: str, bottom: str) -> None:
    body = _body_with_total_depth(OPS[op][2], shape, bottom, LIMIT)
    result = _call(op, body.encode())
    assert result.raw["x"] is not None


@pytest.mark.parametrize(("shape", "bottom"), BOUNDARY)
@pytest.mark.parametrize("op", list(OPS))
def test_2xx_depth_101_is_base_api_error(op: str, shape: str, bottom: str) -> None:
    body = _body_with_total_depth(OPS[op][2], shape, bottom, LIMIT + 1)
    _assert_malformed(op, body.encode())


# -- shared references must not make the depth check exponential ----------------------------------


def _shared_tree(levels: int) -> dict[str, Any]:
    node: dict[str, Any] = {}
    for _ in range(levels):
        node = {"a": node, "b": node}
    return node


@pytest.mark.timeout(5)
def test_callback_shared_reference_dag_is_fast() -> None:
    caller = {"id": "a", "status": "COMPLETE", "x": _shared_tree(60)}
    result = parse_callback(caller)  # type: ignore[arg-type]
    node: Any = result.raw["x"]
    for _ in range(60):
        assert set(node) == {"a", "b"}
        node = node["a"]
    assert dict(node) == {}
    assert result.raw["id"] == "a"


def test_callback_shared_reference_small_dag_equals_fresh_dict() -> None:
    caller = {"id": "a", "status": "COMPLETE", "x": _shared_tree(8)}
    result = parse_callback(caller)  # type: ignore[arg-type]
    assert result.raw == {"id": "a", "status": "COMPLETE", "x": _shared_tree(8)}


# -- frozen raw cannot be mutated -----------------------------------------------------------------


@pytest.mark.parametrize("name", NAMES)
def test_raw_rejects_mutation(name: str) -> None:
    raw = _result(name).raw
    key = next(iter(raw))
    with pytest.raises(TypeError):
        raw["injected"] = 1
    with pytest.raises(TypeError):
        raw[key] = 1
    with pytest.raises(TypeError):
        del raw[key]
    with pytest.raises((TypeError, AttributeError)):
        raw.foo = 1
    with pytest.raises((TypeError, AttributeError)):
        raw._data = {}
    for inner in (v for v in raw.values() if isinstance(v, Mapping)):
        with pytest.raises(TypeError):
            inner["injected"] = 1
        with pytest.raises((TypeError, AttributeError)):
            inner._data = {}
