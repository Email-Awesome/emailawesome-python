"""Release artifact check: the built wheel and sdist must contain every package module."""

from __future__ import annotations

import importlib.util
import io
import tarfile
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check_dist.py"
FILES = ["__init__.py", "client.py", "py.typed"]


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_dist", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_package(root: Path) -> Path:
    package = root / "src" / "emailawesome"
    (package / "__pycache__").mkdir(parents=True)
    for name in FILES:
        (package / name).write_text("")
    (package / "__pycache__" / "client.cpython-312.pyc").write_bytes(b"x")
    return package


def _make_dist(
    dist: Path,
    wheel_names: list[str],
    sdist_names: list[str],
) -> None:
    dist.mkdir()
    with zipfile.ZipFile(dist / "emailawesome-1.0.0-py3-none-any.whl", "w") as zf:
        for name in wheel_names:
            zf.writestr(name, "")
    with tarfile.open(dist / "emailawesome-1.0.0.tar.gz", "w:gz") as tf:
        for name in sdist_names:
            info = tarfile.TarInfo(f"emailawesome-1.0.0/{name}")
            tf.addfile(info, io.BytesIO(b""))


SDIST_METADATA = [
    "pyproject.toml",
    "PKG-INFO",
    "README.md",
    "LICENSE",
    "CHANGELOG.md",
    "SECURITY.md",
]
WHEEL_LICENSE = "emailawesome-1.0.0.dist-info/licenses/LICENSE"


def _full_wheel() -> list[str]:
    return [f"emailawesome/{n}" for n in FILES] + [WHEEL_LICENSE]


def _full_sdist() -> list[str]:
    return (
        [f"src/emailawesome/{n}" for n in FILES]
        + ["openapi/public-sdk-v1.yaml", "openapi/public-sdk-v1.yaml.sha256"]
        + SDIST_METADATA
    )


def test_complete_artifacts_have_no_problems(tmp_path: Path) -> None:
    package = _make_package(tmp_path)
    _make_dist(tmp_path / "dist", _full_wheel(), _full_sdist())
    assert _load().check(tmp_path / "dist", package) == []


@pytest.mark.parametrize("missing", ["py.typed", "client.py", "__init__.py"])
def test_wheel_missing_a_package_file_is_reported(tmp_path: Path, missing: str) -> None:
    package = _make_package(tmp_path)
    wheel = [n for n in _full_wheel() if not n.endswith(missing)]
    _make_dist(tmp_path / "dist", wheel, _full_sdist())
    problems = _load().check(tmp_path / "dist", package)
    assert problems == [f"wheel is missing emailawesome/{missing}"]


@pytest.mark.parametrize("missing", ["py.typed", "client.py"])
def test_sdist_missing_a_package_file_is_reported(tmp_path: Path, missing: str) -> None:
    package = _make_package(tmp_path)
    sdist = [n for n in _full_sdist() if not n.endswith(missing)]
    _make_dist(tmp_path / "dist", _full_wheel(), sdist)
    problems = _load().check(tmp_path / "dist", package)
    assert problems == [f"sdist is missing src/emailawesome/{missing}"]


def test_sdist_missing_openapi_spec_is_reported(tmp_path: Path) -> None:
    package = _make_package(tmp_path)
    sdist = [n for n in _full_sdist() if n != "openapi/public-sdk-v1.yaml"]
    _make_dist(tmp_path / "dist", _full_wheel(), sdist)
    assert _load().check(tmp_path / "dist", package) == [
        "sdist is missing openapi/public-sdk-v1.yaml"
    ]


def test_sdist_missing_the_checksum_sidecar_is_reported(tmp_path: Path) -> None:
    package = _make_package(tmp_path)
    sdist = [n for n in _full_sdist() if n != "openapi/public-sdk-v1.yaml.sha256"]
    _make_dist(tmp_path / "dist", _full_wheel(), sdist)
    assert _load().check(tmp_path / "dist", package) == [
        "sdist is missing openapi/public-sdk-v1.yaml.sha256"
    ]


@pytest.mark.parametrize("missing", SDIST_METADATA)
def test_sdist_missing_a_metadata_file_is_reported(tmp_path: Path, missing: str) -> None:
    package = _make_package(tmp_path)
    sdist = [n for n in _full_sdist() if n != missing]
    _make_dist(tmp_path / "dist", _full_wheel(), sdist)
    assert _load().check(tmp_path / "dist", package) == [f"sdist is missing {missing}"]


def test_wheel_without_the_license_is_reported(tmp_path: Path) -> None:
    package = _make_package(tmp_path)
    wheel = [n for n in _full_wheel() if n != WHEEL_LICENSE]
    _make_dist(tmp_path / "dist", wheel, _full_sdist())
    assert _load().check(tmp_path / "dist", package) == [
        "wheel is missing a license file under *.dist-info/licenses/"
    ]


def test_a_nested_lookalike_license_does_not_satisfy_the_sdist(tmp_path: Path) -> None:
    package = _make_package(tmp_path)
    sdist = [n for n in _full_sdist() if n != "LICENSE"] + ["src/emailawesome/LICENSE"]
    _make_dist(tmp_path / "dist", _full_wheel(), sdist)
    assert _load().check(tmp_path / "dist", package) == ["sdist is missing LICENSE"]


def test_bytecode_in_source_tree_is_not_required(tmp_path: Path) -> None:
    package = _make_package(tmp_path)
    _make_dist(tmp_path / "dist", _full_wheel(), _full_sdist())
    problems = _load().check(tmp_path / "dist", package)
    assert not any("pyc" in p for p in problems)


def test_empty_package_directory_is_an_error(tmp_path: Path) -> None:
    package = tmp_path / "src" / "emailawesome"
    package.mkdir(parents=True)
    _make_dist(tmp_path / "dist", [], [])
    assert _load().check(tmp_path / "dist", package) == [f"no package files found under {package}"]


@pytest.mark.parametrize("which", ["whl", "tar.gz"])
def test_missing_artifact_file_is_reported(tmp_path: Path, which: str) -> None:
    package = _make_package(tmp_path)
    _make_dist(tmp_path / "dist", _full_wheel(), _full_sdist())
    for path in (tmp_path / "dist").glob(f"*.{which}"):
        path.unlink()
    problems = _load().check(tmp_path / "dist", package)
    assert len(problems) == 1
    assert problems[0].startswith("expected exactly one ")


def test_main_returns_nonzero_on_problems(tmp_path: Path) -> None:
    package = _make_package(tmp_path)
    _make_dist(tmp_path / "dist", [], _full_sdist())
    module = _load()
    assert module.main([str(tmp_path / "dist"), "--package-dir", str(package)]) == 1
    ok = tmp_path / "ok"
    ok.mkdir()
    _make_dist(ok / "dist", _full_wheel(), _full_sdist())
    assert module.main([str(ok / "dist"), "--package-dir", str(package)]) == 0
