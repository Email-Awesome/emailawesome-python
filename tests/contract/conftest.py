"""Contract-test harness: starts Prism on the public OpenAPI spec when PRISM=1."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

SPEC = Path(__file__).resolve().parents[2] / "openapi" / "public-sdk-v1.yaml"
PRISM_PACKAGE = "@stoplight/prism-cli@5.16.0"
STARTUP_TIMEOUT_S = 90.0


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if os.environ.get("PRISM") == "1":
        return
    skip = pytest.mark.skip(reason="contract tests need Prism: set PRISM=1 (requires node and npx)")
    for item in items:
        if "contract" in Path(str(item.fspath)).parts:
            item.add_marker(skip)


@pytest.fixture(scope="session")
def prism_url() -> Iterator[str]:
    if os.environ.get("PRISM") != "1":
        pytest.skip("contract tests need Prism: set PRISM=1 (requires node and npx)")
    npx = shutil.which("npx")
    if npx is None:
        pytest.fail("PRISM=1 but npx was not found on PATH")
    port = _free_port()
    proc = subprocess.Popen(
        [npx, "--yes", PRISM_PACKAGE, "mock", str(SPEC), "-p", str(port), "-h", "127.0.0.1"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + STARTUP_TIMEOUT_S
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                pytest.fail(f"Prism exited early with code {proc.returncode}")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    break
            except OSError:
                time.sleep(0.5)
        else:
            pytest.fail("Prism did not start in time")
        yield f"http://127.0.0.1:{port}"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
