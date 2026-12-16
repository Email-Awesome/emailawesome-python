"""No git-tracked file in this repo may mention "staging" (case-insensitive)."""

from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SELF = "tests/unit/test_no_staging.py"


def _tracked_files() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True
    ).stdout
    return [f for f in out.decode("utf-8").split("\0") if f and f != SELF]


def test_git_file_list_is_not_empty() -> None:
    assert _tracked_files(), "git ls-files returned no files"


def test_no_tracked_file_mentions_staging() -> None:
    hits: list[str] = []
    for name in _tracked_files():
        if "staging" in name.lower():
            hits.append(f"{name} (path)")
        path = ROOT / name
        if not path.is_file():  # tracked but deleted in the working tree
            continue
        for number, line in enumerate(path.read_bytes().decode("latin-1").split("\n"), 1):
            if "staging" in line.lower():
                hits.append(f"{name}:{number}")
    assert not hits, "staging hits (file:line):\n" + "\n".join(hits)
