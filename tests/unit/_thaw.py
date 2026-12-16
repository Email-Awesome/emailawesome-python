"""Test helper: turn frozen results back into plain JSON data (works on plain data too)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def thaw(value: Any) -> Any:
    """Return ``value`` with every mapping as a dict and every tuple or list as a list."""
    if isinstance(value, Mapping):
        return {k: thaw(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [thaw(v) for v in value]
    return value
