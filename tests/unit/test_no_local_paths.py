"""No git-tracked text file may contain a generic local home-directory path."""

from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# Assembled from parts so that this file does not match itself.
FORBIDDEN = (
    "/" + "home" + "/",
    "/" + "Users" + "/",
    "C:" + "\\" + "Users" + "\\",
)


def _tracked_text_files() -> list[Path]:
    out = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, check=True, capture_output=True
    ).stdout.decode()
    return [ROOT / name for name in out.split("\0") if name]


def test_tracked_text_files_hold_no_home_directory_paths() -> None:
    files = _tracked_text_files()
    assert files
    scanned = 0
    offenders: list[tuple[str, str]] = []
    for path in files:
        data = path.read_bytes()
        if b"\0" in data:
            continue
        text = data.decode("utf-8", errors="replace")
        scanned += 1
        offenders += [(path.relative_to(ROOT).as_posix(), t) for t in FORBIDDEN if t in text]
    assert scanned > 10
    assert offenders == []
