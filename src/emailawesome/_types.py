"""Small value types shared by the SDK."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, TypeVar, overload

T = TypeVar("T")
U = TypeVar("U")


class _FrozenDict(Mapping[str, Any]):
    """Immutable mapping backed by a private dict.

    Unlike ``MappingProxyType`` it supports ``copy``, ``deepcopy`` and ``pickle``. It is immutable
    and holds only frozen values, so copying returns ``self``. Unhashable (``__hash__`` is None),
    like the dict it mirrors.

    It is a ``Mapping``, not a ``dict``: ``json.dumps(result.raw)`` raises ``TypeError``, and so
    does a shallow ``dict(result.raw)`` (nested objects are frozen the same way, and lists are
    tuples). Serialise with a ``default=`` hook that maps a ``Mapping`` to ``dict``.
    """

    __slots__ = ("_data",)
    _data: dict[str, Any]
    __hash__ = None  # type: ignore[assignment]

    def __init__(self, data: dict[str, Any]) -> None:
        object.__setattr__(self, "_data", data)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("_FrozenDict is read-only")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("_FrozenDict is read-only")

    def __getitem__(self, key: Any) -> Any:
        return self._data[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Mapping):
            return bool(_thaw(self) == _thaw(other))
        return NotImplemented

    def __repr__(self) -> str:
        return repr(self._data)

    def __copy__(self) -> _FrozenDict:
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> _FrozenDict:
        return self

    def __reduce__(self) -> tuple[Any, ...]:
        return (_rebuild_frozen, (self._data,))


def _rebuild_frozen(data: dict[str, Any]) -> Any:
    return freeze(data)


def _is_container(value: Any) -> bool:
    return isinstance(value, Mapping | list | tuple)


def _children(value: Any) -> Iterator[tuple[Any, Any]]:
    if isinstance(value, Mapping):
        return iter(list(value.items()))
    return ((None, v) for v in value)


MAX_NESTING = 100


def within_depth(value: Any, limit: int = MAX_NESTING) -> bool:
    """True when the container nesting depth is at most ``limit``.

    Depth counts containers (mappings, lists, tuples) on the longest path, top level = 1; an empty
    container is a level, scalars add nothing. Iterative by level with per-level dedup on ``id``,
    so work is linear in distinct containers per level even on shared references.
    """
    level: list[Any] = [value] if _is_container(value) else []
    depth = 0
    while level:
        depth += 1
        if depth > limit:
            return False
        seen: set[int] = set()
        nxt: list[Any] = []
        for item in level:
            for _, child in _children(item):
                if _is_container(child) and id(child) not in seen:
                    seen.add(id(child))
                    nxt.append(child)
        level = nxt
    return True


def freeze(value: Any) -> Any:
    """Deep-freeze decoded JSON: mappings become read-only, lists become tuples.

    Iterative (explicit stack), so any nesting depth ``json.loads`` produced is safe.
    """
    return _convert(value, _FrozenDict, tuple)


def _thaw(value: Any) -> Any:
    """Inverse of ``freeze`` (plain dicts and lists), iterative; used for equality only."""
    return _convert(value, dict, list)


def _convert(
    value: Any, make_map: Callable[[dict[Any, Any]], Any], make_seq: Callable[[list[Any]], Any]
) -> Any:
    if not _is_container(value):
        return value
    # Frame: [source container, children iterator, collected results, pending mapping key]
    stack: list[list[Any]] = [[value, _children(value), [], None]]
    memo: dict[int, Any] = {}  # id(source container) -> converted result (shared refs convert once)
    while True:
        frame = stack[-1]
        src, children, out = frame[0], frame[1], frame[2]
        is_map = isinstance(src, Mapping)
        step = next(children, None)
        if step is None:
            result: Any = make_map(dict(out)) if is_map else make_seq(out)
            memo[id(src)] = result
            stack.pop()
            if not stack:
                return result
            parent = stack[-1]
            if isinstance(parent[0], Mapping):
                parent[2].append((parent[3], result))
            else:
                parent[2].append(result)
            continue
        key, child = step
        if _is_container(child) and id(child) in memo:
            out.append((key, memo[id(child)]) if is_map else memo[id(child)])
        elif _is_container(child):
            frame[3] = key
            stack.append([child, _children(child), [], None])
        else:
            out.append((key, child) if is_map else child)


class WireTypeError(Exception):
    """A wire field is present with the wrong type. Internal: callers turn it into their error."""


def is_typed(value: Any, *kinds: type) -> bool:
    """True for None or an instance of one of ``kinds``; a bool is only ever a bool."""
    if value is None:
        return True
    if isinstance(value, bool):
        return bool in kinds
    return isinstance(value, kinds)


@overload
def strict(value: Any, kind: type[T], /) -> T | None: ...


@overload
def strict(value: Any, kind: type[T], other: type[U], /) -> T | U | None: ...


def strict(value: Any, /, *kinds: type) -> Any:
    """Return ``value`` (None when absent or null) or raise ``WireTypeError`` on a wrong type.

    The overloads give callers the checked type (``strict(v, str)`` is ``str | None``).
    """
    if not is_typed(value, *kinds):
        raise WireTypeError
    return value


def build_or_none(build: Callable[[dict[str, Any]], T], raw: dict[str, Any]) -> T | None:
    """Run a strict mapper; None when it found a wrong-typed field (callers raise outside)."""
    try:
        return build(raw)
    except WireTypeError:
        return None


@dataclass(frozen=True)
class EarlierList:
    """The earlier list reported by a duplicate-upload (409) response."""

    id: str
    name: str
    creation_date: str


@dataclass(frozen=True, repr=False)
class Callback:
    """Where Email Awesome delivers the result. ``headers`` are passed unchanged."""

    url: str
    method: str = "POST"
    headers: Mapping[str, str] | None = None

    def __repr__(self) -> str:
        # The URL and header values are secrets: show only the method and the header count.
        count = len(self.headers) if self.headers is not None else 0
        return f"Callback(method={self.method!r}, headers={count} (values hidden))"


@dataclass(frozen=True)
class Validation:
    """A validation. Unknown wire fields stay reachable through ``raw``."""

    id: str
    status: str
    email_address: str | None = field(repr=False)
    email_address_status: str | None
    creation_date: str | None = field(repr=False)
    last_modification_date: str | None = field(repr=False)
    raw: Mapping[str, Any] = field(compare=False, repr=False)


@dataclass(frozen=True, repr=False)
class BulkValidationResult:
    """Result of a bulk create. ``rejected_validations`` are frozen wire objects."""

    accepted_validations: Sequence[Validation]
    rejected_validations: Sequence[Mapping[str, Any]] = field(compare=False)
    raw: Mapping[str, Any] = field(compare=False)

    def __repr__(self) -> str:
        return (
            f"BulkValidationResult(accepted={len(self.accepted_validations)}, "
            f"rejected={len(self.rejected_validations)})"
        )


@dataclass(frozen=True)
class ValidationList:
    """A list created by an upload. Unknown wire fields stay reachable through ``raw``."""

    id: str | None
    name: str | None = field(repr=False)
    status: str | None
    total_emails: int | None
    creation_date: str | None = field(repr=False)
    last_modification_date: str | None = field(repr=False)
    raw: Mapping[str, Any] = field(compare=False, repr=False)


@dataclass(frozen=True)
class EmailMetrics:
    """Per-status email counts of a list."""

    valid_emails: int | None
    invalid_emails: int | None
    unknown_emails: int | None
    catch_all_emails: int | None
    pending_emails: int | None


@dataclass(frozen=True)
class ValidationEmailMetrics:
    """Per-state validation counts of a list."""

    pending: int | None
    completed: int | None
    failed: int | None
    in_progress: int | None
    total: int | None = None


@dataclass(frozen=True)
class BillingDebitTransaction:
    """The debit that paid for a list. ``credits`` is a decimal string."""

    id: str | None = field(repr=False)
    credits: str | None = field(repr=False)


@dataclass(frozen=True)
class ValidationListDetails:
    """A list with progress and metrics. Unknown wire fields stay reachable through ``raw``."""

    id: str | None
    name: str | None = field(repr=False)
    status: str | None
    progress: float | None
    email_metrics: EmailMetrics
    validation_email_metrics: ValidationEmailMetrics
    billing_debit_transaction: BillingDebitTransaction | None = field(repr=False)
    creation_date: str | None = field(repr=False)
    last_modification_date: str | None = field(repr=False)
    raw: Mapping[str, Any] = field(compare=False, repr=False)


@dataclass(frozen=True)
class ListExport:
    """A signed, short-lived download link for a list export."""

    id: str | None
    download_link: str | None = field(repr=False)
    raw: Mapping[str, Any] = field(compare=False, repr=False)


def integral_in_range(value: Any, low: int, high: int) -> int | None:
    """Return ``value`` as an int when it is an integral number within ``[low, high]``.

    An integral value written as ``10.0`` or ``1e1`` is judged by its value, not its spelling. A
    bool, a non-integral float, nan, inf, an out-of-range value and any non-number give None.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, float):
        if not value.is_integer():
            return None
        value = int(value)
    if not isinstance(value, int) or not low <= value <= high:
        return None
    return value
