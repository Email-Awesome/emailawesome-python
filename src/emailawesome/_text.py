"""Text helpers."""

from __future__ import annotations

# Unicode White_Space. Not str.isspace/strip: those also match U+001C-U+001F.
_WHITE_SPACE = frozenset(
    [*range(0x09, 0x0E), 0x20, 0x85, 0xA0, 0x1680, *range(0x2000, 0x200B)]
    + [0x2028, 0x2029, 0x202F, 0x205F, 0x3000]
)
_WHITE_SPACE_CHARS = frozenset(chr(c) for c in _WHITE_SPACE)


def is_blank(value: object) -> bool:
    """True when ``value`` is None or a string made only of Unicode White_Space."""
    if value is None:
        return True
    return isinstance(value, str) and all(ch in _WHITE_SPACE_CHARS for ch in value)
