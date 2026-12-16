"""Check that the built wheel and sdist contain every file of the package.

Usage: python scripts/check_dist.py [DIST_DIR] [--package-dir src/emailawesome]

Every file under the package directory (except bytecode caches) must be in the wheel and the
sdist, which includes `py.typed`. The sdist must also carry the OpenAPI contract, its checksum
sidecar and the project metadata files, and the wheel must carry its license under
`*.dist-info/licenses/`.
"""

from __future__ import annotations

import argparse
import re
import sys
import tarfile
import zipfile
from pathlib import Path

OPENAPI_SPEC = "openapi/public-sdk-v1.yaml"
OPENAPI_CHECKSUM = "openapi/public-sdk-v1.yaml.sha256"
SDIST_METADATA = (
    "pyproject.toml",
    "PKG-INFO",
    "README.md",
    "LICENSE",
    "CHANGELOG.md",
    "SECURITY.md",
)
WHEEL_LICENSE_PATTERN = re.compile(r"[^/]+\.dist-info/licenses/[^/]*LICEN[CS]E[^/]*")


def _package_files(package_dir: Path) -> list[str]:
    return sorted(
        path.relative_to(package_dir).as_posix()
        for path in package_dir.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc"
    )


def _only(dist_dir: Path, pattern: str) -> Path | str:
    found = sorted(dist_dir.glob(pattern))
    if len(found) != 1:
        return f"expected exactly one {pattern} in {dist_dir}, found {len(found)}"
    return found[0]


def check(dist_dir: Path, package_dir: Path) -> list[str]:
    """Return a list of problems; empty means the artifacts are complete."""
    files = _package_files(package_dir)
    if not files:
        return [f"no package files found under {package_dir}"]
    name = package_dir.name
    problems: list[str] = []

    wheel = _only(dist_dir, "*.whl")
    if isinstance(wheel, str):
        problems.append(wheel)
    else:
        with zipfile.ZipFile(wheel) as zf:
            members = set(zf.namelist())
        problems += [f"wheel is missing {name}/{f}" for f in files if f"{name}/{f}" not in members]
        if not any(WHEEL_LICENSE_PATTERN.fullmatch(m) for m in members):
            problems.append("wheel is missing a license file under *.dist-info/licenses/")

    sdist = _only(dist_dir, "*.tar.gz")
    if isinstance(sdist, str):
        problems.append(sdist)
    else:
        with tarfile.open(sdist, "r:gz") as tf:
            # Members look like "<project>-<version>/<path>"; drop the leading directory.
            members = {n.split("/", 1)[1] for n in tf.getnames() if "/" in n}
        problems += [
            f"sdist is missing src/{name}/{f}" for f in files if f"src/{name}/{f}" not in members
        ]
        problems += [
            f"sdist is missing {f}" for f in (OPENAPI_SPEC, OPENAPI_CHECKSUM) if f not in members
        ]
        problems += [f"sdist is missing {f}" for f in SDIST_METADATA if f not in members]
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dist_dir", nargs="?", default="dist", type=Path)
    parser.add_argument("--package-dir", default="src/emailawesome", type=Path)
    args = parser.parse_args(argv)
    problems = check(args.dist_dir, args.package_dir)
    for problem in problems:
        print(f"::error::{problem}")
    if not problems:
        print("wheel and sdist contain every package file")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
