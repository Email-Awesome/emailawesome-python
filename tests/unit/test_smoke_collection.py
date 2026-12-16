"""Guards the nightly smoke job: it must collect real tests, or CI would pass with nothing run."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

MIN_SMOKE_TESTS = 4
ROOT = Path(__file__).resolve().parents[2]


def test_smoke_suite_collects_at_least_four_tests_without_credentials() -> None:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("EMAIL_AWESOME_API_KEY", "EMAIL_AWESOME_BASE_URL")
    }
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-m", "smoke", "tests/smoke"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout[-500:]
    match = re.search(r"(\d+)(?:/\d+)? tests? (?:collected|selected)", result.stdout)
    assert match is not None, result.stdout[-500:]
    assert int(match.group(1)) >= MIN_SMOKE_TESTS
