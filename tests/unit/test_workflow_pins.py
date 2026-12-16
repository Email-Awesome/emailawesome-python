"""Workflow pins: ACTIONS-LOCK.md matches the workflows, and every install on the release path
and in the smoke job is hash-pinned (FR-022 to FR-027)."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
TOOLS = ROOT / ".github" / "release-tools"
USES = re.compile(
    r"^\s*(?:-\s*)?uses:\s*(?P<action>[^@\s]+)@(?P<ref>\S+)(?:\s+#\s*(?P<tag>\S+))?", re.M
)
ROW = re.compile(
    r"^\|\s*`(?P<action>[^`]+)`\s*\|\s*`(?P<sha>[0-9a-f]{40})`\s*\|\s*(?P<tag>\S+)\s*\|\s*(?P<used>[^|]+)\|",
    re.M,
)


def _workflow_steps(path: Path) -> list[dict[str, Any]]:
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    return [step for job in workflow["jobs"].values() for step in job["steps"]]


def _workflow_pins() -> dict[str, dict[str, Any]]:
    pins: dict[str, dict[str, Any]] = {}
    for path in sorted(WORKFLOWS.glob("*.yml")):
        text = path.read_text(encoding="utf-8")
        tags = {(m["action"], m["ref"]): m["tag"] for m in USES.finditer(text)}
        for step in _workflow_steps(path):
            uses = step.get("uses")
            if uses is None or uses.startswith("./"):
                continue
            action, _, ref = uses.partition("@")
            entry = pins.setdefault(action, {"refs": set(), "tags": set(), "files": set()})
            entry["refs"].add(ref)
            entry["tags"].add(tags.get((action, ref)))
            entry["files"].add(path.name)
    return pins


def _lock_rows() -> dict[str, dict[str, Any]]:
    text = (ROOT / "ACTIONS-LOCK.md").read_text(encoding="utf-8")
    return {
        m["action"]: {
            "sha": m["sha"],
            "tag": m["tag"],
            "files": {f.strip() for f in m["used"].split(",")},
        }
        for m in ROW.finditer(text)
    }


def test_every_step_uses_is_a_full_sha_pin() -> None:
    bad: list[str] = []
    for path in sorted(WORKFLOWS.glob("*.yml")):
        for step in _workflow_steps(path):
            uses = step.get("uses")
            if uses is None or uses.startswith("./"):
                continue
            if not re.fullmatch(r"[^@\s]+@[0-9a-f]{40}", uses):
                bad.append(f"{path.name}: {uses}")
    assert not bad, bad


def test_every_workflow_action_is_pinned_to_a_full_sha() -> None:
    pins = _workflow_pins()
    assert pins
    for action, entry in pins.items():
        assert all(re.fullmatch(r"[0-9a-f]{40}", ref) for ref in entry["refs"]), (action, entry)
        assert len(entry["refs"]) == 1, (action, entry)


def test_actions_lock_lists_exactly_the_workflow_actions_with_their_pins() -> None:
    pins, rows = _workflow_pins(), _lock_rows()
    assert set(rows) == set(pins)
    for action, entry in pins.items():
        assert {rows[action]["sha"]} == entry["refs"], action
        assert {rows[action]["tag"]} == entry["tags"], action
        assert rows[action]["files"] == entry["files"], action


def _run_lines(name: str) -> list[str]:
    workflow = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    lines: list[str] = []
    for job in workflow["jobs"].values():
        for step in job["steps"]:
            run = str(step.get("run", "")).replace("\\\n", " ")
            lines += [ln.strip() for ln in run.splitlines()]
    return lines


@pytest.mark.parametrize("name", ["ci.yml", "release.yml"])
def test_pip_audit_is_installed_from_a_hash_locked_file(name: str) -> None:
    installs = [ln for ln in _run_lines(name) if "pip" in ln and "install" in ln and "audit" in ln]
    assert installs, name
    for line in installs:
        assert "--require-hashes" in line, line
        assert "-r .github/release-tools/audit-requirements.txt" in line, line
        assert "pip-audit==" not in line, line


@pytest.mark.parametrize("name", ["release.yml", "smoke.yml"])
def test_dev_extras_are_installed_from_a_hash_locked_file(name: str) -> None:
    lines = _run_lines(name)
    assert not any("'.[dev]'" in ln or ".[dev]" in ln for ln in lines), name
    installs = [ln for ln in lines if "pip install" in ln and "dev-requirements" in ln]
    assert installs, name
    assert all("--require-hashes" in ln for ln in installs), installs


@pytest.mark.parametrize(
    "file", ["requirements.txt", "audit-requirements.txt", "dev-requirements.txt"]
)
def test_every_locked_requirement_carries_a_hash(file: str) -> None:
    text = (TOOLS / file).read_text(encoding="utf-8").replace("\\\n", " ")
    reqs = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    assert reqs, file
    for line in reqs:
        assert re.match(r"^[A-Za-z0-9_.\-]+==[^\s]+ ", line), line
        assert "--hash=sha256:" in line, line


def test_the_lock_files_cover_what_they_name() -> None:
    audit = (TOOLS / "audit-requirements.txt").read_text(encoding="utf-8")
    dev = (TOOLS / "dev-requirements.txt").read_text(encoding="utf-8")
    assert re.search(r"^pip-audit==2\.10\.1 ", audit, re.M)
    for name in ("pytest", "pytest-timeout", "respx", "mypy", "ruff", "build", "httpx", "pyyaml"):
        assert re.search(rf"^{name}==", dev, re.M | re.I), name


def test_the_relock_procedure_is_documented_next_to_the_locks() -> None:
    text = (TOOLS / "README.md").read_text(encoding="utf-8")
    assert "--generate-hashes" in text
    assert "Dependabot" in text


def test_actions_lock_no_longer_says_pip_audit_is_unhashed() -> None:
    text = (ROOT / "ACTIONS-LOCK.md").read_text(encoding="utf-8")
    assert "hashes not recorded" not in text
    assert "audit-requirements.txt" in text


def test_codeql_has_a_concurrency_group_that_cancels_superseded_runs() -> None:
    workflow = yaml.safe_load((WORKFLOWS / "codeql.yml").read_text(encoding="utf-8"))
    concurrency = workflow["concurrency"]
    assert "github.ref" in concurrency["group"]
    assert concurrency["cancel-in-progress"] is True


def _pip_installs(path: Path, job: str | None = None) -> list[list[str]]:
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    jobs = [workflow["jobs"][job]] if job else list(workflow["jobs"].values())
    installs: list[list[str]] = []
    for j in jobs:
        for step in j["steps"]:
            run = str(step.get("run", "")).replace("\\\n", " ")
            for line in run.splitlines():
                tokens = shlex.split(line, comments=True)
                for i, tok in enumerate(tokens):
                    if tok.rsplit("/", 1)[-1] == "pip" and tokens[i + 1 : i + 2] == ["install"]:
                        installs.append(tokens[i + 2 :])
    return installs


def _is_local(arg: str) -> bool:
    return arg in {".", "-e"} or arg.startswith(("dist/", "./")) and arg.endswith(".whl")


def _assert_install_is_closed(args: list[str]) -> None:
    if "--require-hashes" in args:
        assert "-r" in args, args
        return
    assert "--no-deps" in args, args
    positional = [a for a in args if not a.startswith("-")]
    assert positional and all(_is_local(a) for a in positional), args


@pytest.mark.parametrize(
    ("name", "job"), [("release.yml", None), ("smoke.yml", None), ("ci.yml", "package")]
)
def test_every_pip_install_is_hash_locked_or_local_without_deps(name: str, job: str | None) -> None:
    installs = _pip_installs(WORKFLOWS / name, job)
    assert installs, name
    for args in installs:
        _assert_install_is_closed(args)


def test_the_built_wheel_is_never_installed_with_its_dependencies_resolved() -> None:
    for name, job in [("release.yml", None), ("ci.yml", "package")]:
        wheel_installs = [a for a in _pip_installs(WORKFLOWS / name, job) if "dist/*.whl" in a]
        assert wheel_installs, name
        for args in wheel_installs:
            assert "--no-deps" in args, (name, args)


def test_release_installs_the_runtime_closure_from_a_hash_locked_file() -> None:
    installs = _pip_installs(WORKFLOWS / "release.yml")
    locked = [a for a in installs if "--require-hashes" in a and "--only-binary" in a]
    assert any(".github/release-tools/runtime-requirements.txt" in a for a in locked), (
        "runtime closure lock missing"
    )
    assert (TOOLS / "runtime-requirements.txt").is_file()


def test_lock_files_hold_no_absolute_local_paths() -> None:
    forbidden = ("/" + "home" + "/", "/" + "Users" + "/", "/tmp/", "C:\\")
    for path in sorted(TOOLS.iterdir()):
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in text, (path.name, token)
        for line in text.splitlines():
            m = re.search(r"#\s*via\s+-r\s+(\S+)", line)
            if m:
                assert not m[1].startswith("/") and ".." not in m[1], (path.name, line)


def test_relock_never_truncates_a_lock_when_the_resolver_fails(tmp_path: Path) -> None:
    work = tmp_path / "repo"
    (work / "scripts").mkdir(parents=True)
    (work / ".github" / "release-tools").mkdir(parents=True)
    shutil.copy(ROOT / "scripts" / "relock.sh", work / "scripts" / "relock.sh")
    (work / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    locks = sorted((ROOT / ".github" / "release-tools").glob("*requirements.txt"))
    for lock in locks:
        (work / ".github" / "release-tools" / lock.name).write_text("KEEP\n", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "uv"
    fake.write_text("#!/usr/bin/env bash\nexit 3\n", encoding="utf-8")
    fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    result = subprocess.run(
        ["bash", str(work / "scripts" / "relock.sh")], env=env, capture_output=True, check=False
    )
    assert result.returncode != 0
    for lock in locks:
        text = (work / ".github" / "release-tools" / lock.name).read_text(encoding="utf-8")
        assert text == "KEEP\n", lock.name


@pytest.mark.parametrize("workflow", ["release.yml", "smoke.yml"])
def test_hash_locked_jobs_install_the_project_without_editable_mode(workflow: str) -> None:
    # With --no-build-isolation only the hash-locked tools are present, and hatchling's editable
    # build needs the `editables` package, which is not in them: `pip install -e .` fails there.
    text = (WORKFLOWS / workflow).read_text(encoding="utf-8")
    installs = [ln for ln in text.splitlines() if "--no-build-isolation" in ln]
    assert installs, workflow
    for line in installs:
        assert " -e " not in f"{line} " and "--editable" not in line, line
