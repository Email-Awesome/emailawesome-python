"""The release publishes exactly the files the build job produced.

The build job records the SHA-256 of every dist file as a job output; the publish job recomputes
the digests of what it downloaded in the step right before the PyPI upload and refuses on any
mismatch, missing file or extra file.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
RELEASE = ROOT / ".github" / "workflows" / "release.yml"
UPLOAD_ACTION = "pypa/gh-action-pypi-publish"
OUTPUT = "dist_sha256"
SCRIPT_NAME = "verify-dist-digests.sh"
SCRIPT = ROOT / ".github" / "scripts" / SCRIPT_NAME


def _jobs() -> dict[str, Any]:
    return yaml.safe_load(RELEASE.read_text(encoding="utf-8"))["jobs"]  # type: ignore[no-any-return]


def _digest_step(job: dict[str, Any]) -> dict[str, Any]:
    steps = [s for s in job["steps"] if "sha256sum" in str(s.get("run", ""))]
    assert len(steps) == 1
    return steps[0]


def test_build_job_exposes_the_dist_digests_as_an_output() -> None:
    build = _jobs()["build"]
    assert OUTPUT in build["outputs"]
    step = _digest_step(build)
    assert f"steps.{step['id']}.outputs.{OUTPUT}" in build["outputs"][OUTPUT]
    run = step["run"]
    assert "dist" in run
    assert f"{OUTPUT}<<" in run
    assert "$GITHUB_OUTPUT" in run


def test_build_digests_are_taken_after_the_dist_is_verified_and_before_upload() -> None:
    steps = _jobs()["build"]["steps"]
    index = steps.index(_digest_step(_jobs()["build"]))
    verify = next(i for i, s in enumerate(steps) if "check_dist.py" in str(s.get("run", "")))
    upload = next(i for i, s in enumerate(steps) if "upload-artifact" in str(s.get("uses", "")))
    assert verify < index < upload


def _publish_verify_step() -> dict[str, Any]:
    steps = _jobs()["publish"]["steps"]
    upload = next(i for i, s in enumerate(steps) if UPLOAD_ACTION in str(s.get("uses", "")))
    return steps[upload - 1]  # type: ignore[no-any-return]


def test_publish_verifies_in_the_step_right_before_the_pypi_upload() -> None:
    verify = _publish_verify_step()
    assert SCRIPT_NAME in verify["run"]
    assert verify["env"]["EXPECTED"] == f"${{{{ needs.build.outputs.{OUTPUT} }}}}"
    assert SCRIPT.is_file()


def test_digest_steps_run_under_bash_with_a_locale_independent_sort() -> None:
    for step in (_digest_step(_jobs()["build"]), _publish_verify_step()):
        assert step["shell"] == "bash"
        assert step["env"]["LC_ALL"] == "C"


def test_build_digest_uses_a_random_output_delimiter() -> None:
    run = _digest_step(_jobs()["build"])["run"]
    assert "/dev/urandom" in run or "uuidgen" in run
    assert "DIST_SHA256_EOF" not in run
    assert re.search(r"<<\s*\"?\$\{?\w+", run)


def test_no_run_step_interpolates_expressions() -> None:
    for job in _jobs().values():
        for step in job["steps"]:
            if "run" in step:
                assert "${{" not in step["run"], step.get("name")


def _listing(dist: Path) -> str:
    out = subprocess.run(
        ["bash", "-c", 'cd "$1" && sha256sum -- * | sort -k2', "_", str(dist)],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "LC_ALL": "C"},
    )
    return out.stdout.rstrip("\n")


def _run(dist: Path, expected: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT)],
        capture_output=True,
        text=True,
        env={**os.environ, "LC_ALL": "C", "DIST_DIR": str(dist), "EXPECTED": expected},
    )


def _dist(tmp_path: Path) -> Path:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "pkg-1.0-py3-none-any.whl").write_bytes(b"wheel-bytes")
    (dist / "pkg-1.0.tar.gz").write_bytes(b"sdist-bytes")
    return dist


def _assert_refused(result: subprocess.CompletedProcess[str]) -> None:
    assert result.returncode != 0
    assert "::error::" in result.stdout + result.stderr


def test_script_accepts_a_matching_dist(tmp_path: Path) -> None:
    dist = _dist(tmp_path)
    assert _run(dist, _listing(dist)).returncode == 0


def test_script_refuses_a_changed_byte(tmp_path: Path) -> None:
    dist = _dist(tmp_path)
    expected = _listing(dist)
    (dist / "pkg-1.0.tar.gz").write_bytes(b"sdist-bytez")
    _assert_refused(_run(dist, expected))


def test_script_refuses_a_missing_file(tmp_path: Path) -> None:
    dist = _dist(tmp_path)
    expected = _listing(dist)
    (dist / "pkg-1.0.tar.gz").unlink()
    _assert_refused(_run(dist, expected))


def test_script_refuses_an_extra_file(tmp_path: Path) -> None:
    dist = _dist(tmp_path)
    expected = _listing(dist)
    (dist / "extra.whl").write_bytes(b"x")
    _assert_refused(_run(dist, expected))


def test_script_refuses_empty_expected_digests(tmp_path: Path) -> None:
    _assert_refused(_run(_dist(tmp_path), ""))
