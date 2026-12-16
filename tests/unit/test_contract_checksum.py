"""The vendored OpenAPI bundle must match its recorded SHA-256 (strict sha256sum sidecar).

The sidecar grammar is shared with the Node SDK: ``^[0-9a-f]{64}  public-sdk-v1\\.yaml\\n$``.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = ROOT / "openapi" / "public-sdk-v1.yaml"
CHECKSUM = ROOT / "openapi" / "public-sdk-v1.yaml.sha256"
SIDECAR = re.compile(r"[0-9a-f]{64}  public-sdk-v1\.yaml\n")


def check(bundle: Path, sidecar: Path) -> list[str]:
    """Return the problems found; empty means the sidecar is well formed and matches."""
    if not sidecar.is_file():
        return [f"sidecar {sidecar.name} is missing"]
    if not bundle.is_file():
        return [f"bundle {bundle.name} is missing"]
    try:
        text = sidecar.read_bytes().decode("ascii")
    except UnicodeDecodeError:
        return ["sidecar is not ASCII"]
    if SIDECAR.fullmatch(text) is None:
        return ["sidecar is malformed"]
    if hashlib.sha256(bundle.read_bytes()).hexdigest() != text[:64]:
        return ["hash mismatch"]
    return []


def _sidecar(tmp_path: Path, content: str | bytes) -> Path:
    path = tmp_path / "public-sdk-v1.yaml.sha256"
    path.write_bytes(content.encode() if isinstance(content, str) else content)
    return path


def _good_line() -> str:
    return f"{hashlib.sha256(SPEC.read_bytes()).hexdigest()}  public-sdk-v1.yaml\n"


def test_vendored_bundle_matches_its_committed_sidecar() -> None:
    assert check(SPEC, CHECKSUM) == []


def test_a_well_formed_sidecar_for_the_bundle_has_no_problems(tmp_path: Path) -> None:
    assert check(SPEC, _sidecar(tmp_path, _good_line())) == []


def test_missing_sidecar_is_reported(tmp_path: Path) -> None:
    assert check(SPEC, tmp_path / "public-sdk-v1.yaml.sha256") == [
        "sidecar public-sdk-v1.yaml.sha256 is missing"
    ]


def _variants() -> dict[str, str]:
    good = _good_line()
    digest = good[:64]
    return {
        "wrong-filename": f"{digest}  other.yaml\n",
        "single-space": f"{digest} public-sdk-v1.yaml\n",
        "no-trailing-newline": good.rstrip("\n"),
        "uppercase-hex": f"{digest.upper()}  public-sdk-v1.yaml\n",
        "extra-line": good + good,
        "extra-blank-line": good + "\n",
        "crlf": good.replace("\n", "\r\n"),
        "short-digest": f"{digest[:63]}  public-sdk-v1.yaml\n",
        "binary-marker": f"{digest} *public-sdk-v1.yaml\n",
        "empty-file": "",
    }


@pytest.mark.parametrize("variant", sorted(_variants()))
def test_malformed_sidecar_is_reported(tmp_path: Path, variant: str) -> None:
    assert check(SPEC, _sidecar(tmp_path, _variants()[variant])) == ["sidecar is malformed"]


def test_non_ascii_sidecar_is_reported(tmp_path: Path) -> None:
    assert check(SPEC, _sidecar(tmp_path, b"\xff\xfe")) == ["sidecar is not ASCII"]


def test_one_byte_flip_is_reported_as_a_hash_mismatch(tmp_path: Path) -> None:
    sidecar = _sidecar(tmp_path, _good_line())
    copy = tmp_path / "public-sdk-v1.yaml"
    copy.write_bytes(SPEC.read_bytes())
    assert check(copy, sidecar) == []
    data = bytearray(copy.read_bytes())
    data[len(data) // 2] ^= 0x01
    copy.write_bytes(bytes(data))
    assert check(copy, sidecar) == ["hash mismatch"]
