"""Secret and email redaction for text received from the server.

Hand-written scanner, no regular expressions on untrusted text. Normalisation, tokenising and email
redaction are single passes linear in the input, and the quoted-local-part look-back is bounded to
16 tokens. Secret matching is not linear in the input alone: each secret form is searched for
separately, so it costs O(n * sum of the form lengths) in the worst case (plus a sort of the matched
spans). ``OPS.count`` is a test hook that stays off in production; when a test turns it on it is
bumped by roughly the units of work done (characters, tokens, one per form per scan) so tests can
check growth without a clock. It is an approximation: the comparison work inside ``str.find``
and the sorts are not counted exactly.
"""

from __future__ import annotations

import bisect
import unicodedata
from collections.abc import Sequence
from typing import Any

SEPARATORS = frozenset(
    [chr(c) for c in range(0x09, 0x0E)]
    + [" ", "\u0085", " ", " "]
    + [chr(c) for c in range(0x2000, 0x200B)]
    + [" ", " ", " ", " ", "　"]
)
_EMAIL_MARKERS = ("@", "＠", "﹫", "%40")
_LEADING_KEPT = "([{<'"
_TRAILING_KEPT = ".,;:!?)]}>'"
_LOOK_BACK = 16
_MIN_SECRET_CHARS = 4
_HEX = frozenset("0123456789abcdefABCDEF")


class _Ops:
    """Operation counter (test hook): one unit per character or token visited.

    Off by default: production paths never count. A test turns it on through ``enabled``.
    """

    def __init__(self) -> None:
        self.count = 0
        self.enabled = False

    def add(self, amount: int) -> None:
        if self.enabled:
            self.count += amount


OPS = _Ops()


def _unit(text: str, i: int) -> int | None:
    """Code unit of a ``\\uXXXX`` escape starting at ``i``, or None."""
    if text[i + 1 : i + 2] != "u":
        return None
    digits = text[i + 2 : i + 6]
    if len(digits) != 4 or not all(c in _HEX for c in digits):
        return None
    return int(digits, 16)


def _decode_escapes(text: str) -> str:
    """Replace each ``\\uXXXX`` once (surrogate pairs combined, lone surrogates left literal)."""
    n = len(text)
    out: list[str] = []
    i = 0
    start = 0
    while True:
        i = text.find("\\", i)
        if i < 0:
            break
        unit = _unit(text, i)
        if unit is None:
            i += 1
            continue
        width = 6
        if 0xD800 <= unit <= 0xDBFF:
            low = _unit(text, i + 6) if text[i + 6 : i + 7] == "\\" else None
            if low is not None and 0xDC00 <= low <= 0xDFFF:
                char = chr(0x10000 + ((unit - 0xD800) << 10) + (low - 0xDC00))
                width = 12
            else:
                i += 1
                continue
        elif 0xDC00 <= unit <= 0xDFFF:
            i += 1
            continue
        else:
            char = chr(unit)
        out.append(text[start:i])
        out.append(char)
        i += width
        start = i
    OPS.add(n)
    if start == 0:
        return text
    out.append(text[start:])
    return "".join(out)


def _tokenise(text: str) -> tuple[list[str], list[str]]:
    """Split on the separator set. ``seps[i]`` precedes ``toks[i]``; ``seps[-1]`` trails."""
    toks: list[str] = []
    seps: list[str] = []
    n = len(text)
    i = 0
    while i < n:
        j = i
        while j < n and text[j] in SEPARATORS:
            j += 1
        seps.append(text[i:j])
        i = j
        if i >= n:
            break
        while j < n and text[j] not in SEPARATORS:
            j += 1
        toks.append(text[i:j])
        i = j
    if len(seps) == len(toks):
        seps.append("")
    OPS.add(n)
    return toks, seps


def _redact_emails(text: str) -> str:
    toks, seps = _tokenise(text)
    spans: list[list[int]] = []  # inclusive token ranges, merged on overlap
    for idx, tok in enumerate(toks):
        OPS.add(len(tok))
        if not any(m in tok for m in _EMAIL_MARKERS):
            continue
        start = idx
        quote_at = tok.find('"@')
        if quote_at >= 0 and tok.find('"') == quote_at:
            for back in range(1, _LOOK_BACK + 1):
                k = idx - back
                if k < 0:
                    break
                OPS.add(1)
                if toks[k].startswith('"'):
                    start = k
                    break
        end = idx
        while spans and start <= spans[-1][1]:
            prev = spans.pop()
            start = min(start, prev[0])
            end = max(end, prev[1])
        spans.append([start, end])
    if not spans:
        return text
    out: list[str] = []
    cursor = 0
    for s, e in spans:
        for t in range(cursor, s):
            out.append(seps[t])
            out.append(toks[t])
        out.append(seps[s])
        first, last = toks[s], toks[e]
        p = 0
        while p < len(first) and first[p] in _LEADING_KEPT:
            p += 1
        q = len(last)
        while q > 0 and last[q - 1] in _TRAILING_KEPT:
            q -= 1
        out.append(first[:p])
        out.append("[EMAIL]")
        out.append(last[q:])
        cursor = e + 1
    for t in range(cursor, len(toks)):
        out.append(seps[t])
        out.append(toks[t])
    out.append(seps[len(toks)])
    return "".join(out)


def _fold(text: str) -> str:
    """Length-preserving lower-casing, so indices of the folded text match the original."""
    OPS.add(len(text))
    return "".join(c.lower() if len(c.lower()) == 1 else c for c in text)


_PLACEHOLDERS = ("[EMAIL]", "[REDACTED]")


def _placeholder_spans(text: str) -> list[tuple[int, int]]:
    """Sorted spans of placeholders (inserted or literal) in the text, exact case only.

    ``_fold`` preserves length, so these indices are also valid in the folded text."""
    spans: list[tuple[int, int]] = []
    for mark in _PLACEHOLDERS:
        OPS.add(len(text))
        pos = 0
        while True:
            at = text.find(mark, pos)
            if at < 0:
                break
            spans.append((at, at + len(mark)))
            pos = at + len(mark)
    spans.sort()
    return spans


def _match_spans(
    folded: str, needle: str, placeholders: list[tuple[int, int]], starts: list[int]
) -> list[tuple[int, int]]:
    """Every (possibly overlapping) occurrence of ``needle`` outside a placeholder."""
    spans: list[tuple[int, int]] = []
    search = 0
    while True:
        hit = folded.find(needle, search)
        if hit < 0:
            return spans
        stop = hit + len(needle)
        clash = False
        k = max(bisect.bisect_right(starts, hit) - 1, 0)
        for j in range(k, len(placeholders)):
            ps, pe = placeholders[j]
            if ps >= stop:
                break
            if pe > hit:
                clash = True
                search = pe if hit >= ps else hit + 1
                break
        if clash:
            continue
        OPS.add(len(needle))
        spans.append((hit, stop))
        search = hit + 1


def _redact_secrets(text: str, needles: list[str]) -> str:
    folded = _fold(text)
    raw: list[tuple[int, int]] = []
    found = False
    for needle in needles:
        OPS.add(len(text))
        if needle in folded:
            found = True
            break
    if not found:
        return text
    placeholders = _placeholder_spans(text)
    starts = [p[0] for p in placeholders]
    for needle in needles:
        OPS.add(len(text))
        raw.extend(_match_spans(folded, needle, placeholders, starts))
    if not raw:
        return text
    raw.sort()
    parts: list[str] = []
    pos = 0
    cur_s, cur_e = raw[0]
    for s, e in raw[1:]:
        if s < cur_e:  # overlap by at least one character; touching spans stay separate
            cur_e = max(cur_e, e)
            continue
        parts.append(text[pos:cur_s])
        parts.append("[REDACTED]")
        pos = cur_e
        cur_s, cur_e = s, e
    parts.append(text[pos:cur_s])
    parts.append("[REDACTED]")
    parts.append(text[cur_e:])
    OPS.add(len(text))
    return "".join(parts)


def _normalise(text: str) -> str:
    """Step 1: single-pass ``\\uXXXX`` decoding, then NFC."""
    text = _decode_escapes(text)
    OPS.add(len(text))
    return unicodedata.normalize("NFC", text)


_SHORT_ESCAPES = {
    '"': '\\"',
    "\\": "\\\\",
    "\b": "\\b",
    "\f": "\\f",
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
}


def _json_escape(value: str) -> str:
    """Equal to Node's ``JSON.stringify(v).slice(1, -1)``: lone surrogates become ``\\udxxx``."""
    out: list[str] = []
    for ch in value:
        short = _SHORT_ESCAPES.get(ch)
        if short is not None:
            out.append(short)
        elif ch < " " or "\ud800" <= ch <= "\udfff":
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    OPS.add(len(value))
    return "".join(out)


def _secret_forms(secrets: Sequence[str]) -> list[str]:
    """Folded needles: raw, normalised and normalised JSON-escaped form of each secret; unique,
    at least 4 code points. Python strings hold no UTF-16 pairs, so a lone surrogate is any
    surrogate code point (a valid pair is already one astral character)."""
    forms: set[str] = set()
    for secret in secrets:
        if not secret:
            continue
        forms.add(secret)
        forms.add(_normalise(secret))
        forms.add(_normalise(_json_escape(secret)))
    return sorted({_fold(f) for f in forms if len(f) >= _MIN_SECRET_CHARS})


def redact_text(text: str, secrets: Sequence[str] = ()) -> str:
    """Normalise (step 1), redact email tokens, then every secret form span (merged)."""
    text = _normalise(text)
    text = _redact_emails(text)
    needles = _secret_forms(secrets)
    if needles:
        text = _redact_secrets(text, needles)
    return text


def redact_json(value: Any, secrets: Sequence[str] = ()) -> Any:
    """Return a redacted copy of decoded JSON: string values and keys; later colliding key wins.

    Traversed iteratively with an explicit stack, so depth is bounded by memory only.
    """
    if isinstance(value, str):
        return redact_text(value, secrets)
    root = _empty_like(value)
    if root is None:
        return value
    stack: list[tuple[Any, Any]] = [(value, root)]
    while stack:
        src, dst = stack.pop()
        if isinstance(src, list):
            for item in src:
                dst.append(_convert(item, secrets, stack))
        else:
            keyed = [
                (redact_text(k, secrets) if isinstance(k, str) else k, v) for k, v in src.items()
            ]
            last = {key: at for at, (key, _) in enumerate(keyed)}
            for at, (key, v) in enumerate(keyed):
                if last[key] != at:
                    # Discarded by a later colliding key: reserve the first position and
                    # skip the subtree instead of converting it.
                    dst.setdefault(key, None)
                    continue
                # later value wins; a repeated key keeps its first position
                dst[key] = _convert(v, secrets, stack)
    return root


def _empty_like(value: Any) -> Any:
    if isinstance(value, list):
        return []
    if isinstance(value, dict):
        return {}
    return None


def _convert(item: Any, secrets: Sequence[str], stack: list[tuple[Any, Any]]) -> Any:
    if isinstance(item, str):
        return redact_text(item, secrets)
    child = _empty_like(item)
    if child is None:
        return item
    stack.append((item, child))
    return child
