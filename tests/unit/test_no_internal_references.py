"""Shipped files carry no internal tracker or decision tags.

Scanned: everything in the sdist include list (derived from pyproject.toml), the vendored
contracts, and the actions lock note.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EXTRA = ("contracts", "ACTIONS-LOCK.md")
PATTERNS = (
    re.compile(r"EMA-\d"),
    re.compile(r"PublicSdkContractBundleTest"),
    re.compile(r"\bD\d+\b"),
    re.compile(r"\bT0\d\d\b"),
)


def _sdist_include() -> list[str]:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return list(data["tool"]["hatch"]["build"]["targets"]["sdist"]["include"])


def _shipped_files() -> list[Path]:
    found: set[Path] = set()
    for entry in (*_sdist_include(), *EXTRA):
        target = ROOT / entry
        candidates = target.rglob("*") if target.is_dir() else [target]
        found.update(p for p in candidates if p.is_file() and "__pycache__" not in p.parts)
    return sorted(found)


def _hits(text: str) -> list[int]:
    return [
        number
        for number, line in enumerate(text.split("\n"), 1)
        if any(p.search(line) for p in PATTERNS)
    ]


def test_shipped_file_set_is_not_empty() -> None:
    names = {p.relative_to(ROOT).as_posix() for p in _shipped_files()}
    for expected in (
        "openapi/public-sdk-v1.yaml",
        "contracts/redaction-cases.json",
        "src/emailawesome/_redact.py",
        "README.md",
        "CHANGELOG.md",
        "SECURITY.md",
        "LICENSE",
        "ACTIONS-LOCK.md",
    ):
        assert expected in names


def test_patterns_match_tagged_samples() -> None:
    for sample in ("see EMA-883", "PublicSdkContractBundleTest", "rule (D18) here", "task T063"):
        assert _hits(sample), sample


def test_patterns_ignore_untagged_text() -> None:
    assert not _hits("d3adbeef0123 semiconductor")


def test_shipped_files_hold_no_internal_references() -> None:
    hits: list[str] = []
    for path in _shipped_files():
        text = path.read_text(encoding="utf-8")
        hits.extend(f"{path.relative_to(ROOT).as_posix()}:{n}" for n in _hits(text))
    assert not hits, "internal references (file:line):\n" + "\n".join(hits)
