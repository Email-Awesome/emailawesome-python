"""The ~600 MB memory tests sit behind a ``memory`` marker.

The default ``pytest -q`` must not run them (they write large files), and CI runs them in
their own step with ``-m memory``, on one matrix leg.
"""

from __future__ import annotations

import ast
import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
MEMORY_TESTS = ROOT / "tests" / "unit" / "test_lists_memory.py"


def _pytest_options() -> dict[str, Any]:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return data["tool"]["pytest"]["ini_options"]  # type: ignore[no-any-return]


def test_the_memory_marker_is_registered() -> None:
    assert any(m.split(":")[0].strip() == "memory" for m in _pytest_options()["markers"])


def test_the_default_addopts_exclude_memory_tests() -> None:
    addopts = _pytest_options()["addopts"]
    assert "not smoke and not memory" in addopts.replace('"', "")


def test_every_memory_test_module_is_marked_memory() -> None:
    tree = ast.parse(MEMORY_TESTS.read_text(encoding="utf-8"))
    marks = [
        ast.unparse(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets)
    ]
    assert len(marks) == 1
    assert "pytest.mark.memory" in marks[0]
    assert "pytest.mark.timeout" in marks[0]


def _workflow(name: str) -> dict[str, Any]:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def _pytest_steps(name: str) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    """Every (command line, step, job) that runs pytest, whatever the ``run:`` block style."""
    found = []
    for job in _workflow(name)["jobs"].values():
        for step in job["steps"]:
            for line in str(step.get("run", "")).splitlines():
                if re.match(r"\s*(python -m )?pytest\b", line):
                    found.append((line.strip(), step, job))
    return found


@pytest.mark.parametrize("name", ["ci.yml", "release.yml", "smoke.yml"])
def test_every_pytest_command_excludes_memory_or_selects_it(name: str) -> None:
    steps = _pytest_steps(name)
    assert steps, name
    for line, _, _ in steps:
        # A command-line ``-m`` replaces the one in addopts, so each must say what it excludes.
        assert "-m memory" in line or "not memory" in line or "-m smoke" in line, (name, line)


def test_ci_runs_the_memory_tests_in_a_separate_step_on_one_matrix_leg() -> None:
    memory = [(ln, st, job) for ln, st, job in _pytest_steps("ci.yml") if "-m memory" in ln]
    assert len(memory) == 1, memory
    _, step, job = memory[0]
    assert "matrix" in job["strategy"], job
    # Run once, not in every Python leg.
    assert "matrix.python" in str(step.get("if", "")), step


def test_the_memory_step_has_its_own_timeout_below_the_job_limit() -> None:
    ((_, step, job),) = [x for x in _pytest_steps("ci.yml") if "-m memory" in x[0]]
    assert 0 < step["timeout-minutes"] < job["timeout-minutes"], (step, job["timeout-minutes"])


def test_the_release_job_runs_the_memory_tests_as_a_gate() -> None:
    memory = [(ln, st, job) for ln, st, job in _pytest_steps("release.yml") if "-m memory" in ln]
    assert len(memory) == 1, memory
    _, step, job = memory[0]
    assert 0 < step["timeout-minutes"] < job["timeout-minutes"], (step, job["timeout-minutes"])
    assert "if" not in step
    assert not step.get("continue-on-error")
    # The default suite still runs, without the memory tests.
    assert any("not memory" in ln for ln, _, _ in _pytest_steps("release.yml"))
