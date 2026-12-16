"""(SC-007) A 100 MB upload and download keep SDK memory growth under 50 MB.

Why tracemalloc and not RSS. Instantaneous RSS depends on allocator arenas, glibc trimming and
GC timing, so it is not repeatable. ``tracemalloc`` hooks Python's own allocator, which backs
every ``bytes``, ``bytearray``, ``BytesIO`` and ``list`` of chunks, and it is exact: a
whole-file buffer (or a copy of the caller's bytes) shows up as >= 100 MB in the peak whatever
the OS does. httpx, httpcore and h11 are pure Python, so the SDK's buffers are in its domain.
The in-process server is traced too, so it streams with bounded memory (64 KiB). Data is
generated on the fly. Two numbers are asserted per variant, after a 1 MB warm-up that puts
one-time allocations in the baseline:

* peak growth over the baseline < 50 MB (``reset_peak`` before the call);
* retained memory after a full GC < 10 MB over the baseline (no leaks or caches).

Every upload also checks the SHA-256 and length of the received ``file`` part; the download
sinks check the SHA-256 of what they received.
"""

from __future__ import annotations

import gc
import hashlib
import io
import tracemalloc
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from _lists_server import (
    StubServer,
    csv_chunks,
    reply_json,
    sha256_of,
)

from emailawesome import EmailAwesome

SIZE = 100 * 1024 * 1024
LIMIT = 50 * 1024 * 1024
RETAINED_LIMIT = 10 * 1024 * 1024
WARM = 1024 * 1024
LIST_WIRE = {"id": "l-1", "name": "big.csv", "status": "PENDING", "total_emails": 1}

pytestmark = [pytest.mark.memory, pytest.mark.timeout(300)]


class Sink(io.RawIOBase):
    """A writable binary file object that only counts and hashes (holds nothing)."""

    def __init__(self) -> None:
        self.length = 0
        self.digest = hashlib.sha256()

    def writable(self) -> bool:
        return True

    def write(self, b: Any) -> int:
        data = bytes(b)
        self.length += len(data)
        self.digest.update(data)
        return len(data)


class Env:
    def __init__(self, api: StubServer, link: StubServer, source: Path) -> None:
        self.api = api
        self.link = link
        self.source = source
        self.expected_sha = sha256_of(csv_chunks(SIZE))
        self.download_size = SIZE
        api.behavior = self._api

    def _api(self, seen: Any, h: Any) -> None:
        if seen.path.endswith("/export"):
            reply_json(201, {"id": "e-1", "download_link": self.link.url + "/big.csv"})(seen, h)
        else:
            reply_json(201, LIST_WIRE)(seen, h)

    def serve_download(self) -> None:
        size = self.download_size
        self.link.behavior = lambda seen, h: h.stream(csv_chunks(size), size)


@pytest.fixture
def env(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Env]:
    api, link = StubServer(), StubServer()
    source = tmp_path_factory.mktemp("lists-memory") / "upload-100mb.csv"
    with open(source, "wb") as out:
        for chunk in csv_chunks(SIZE):
            out.write(chunk)
    assert source.stat().st_size == SIZE
    try:
        yield Env(api, link, source)
    finally:
        api.close()
        link.close()
        source.unlink(missing_ok=True)


def measured(work: Callable[[], None]) -> tuple[int, int]:
    """Return (peak growth, retained growth) in bytes of Python allocations while ``work`` runs."""
    gc.collect()
    tracemalloc.reset_peak()
    baseline = tracemalloc.get_traced_memory()[0]
    work()
    _, peak = tracemalloc.get_traced_memory()
    gc.collect()
    retained = tracemalloc.get_traced_memory()[0]
    return peak - baseline, retained - baseline


@pytest.fixture
def traced() -> Iterator[None]:
    tracemalloc.start()
    try:
        yield
    finally:
        tracemalloc.stop()


def assert_received_upload(env: Env, expected_sha: str, length: int) -> None:
    req = env.api.seen[-1]
    assert req.error is None
    (part,) = req.part_named("file")
    assert part.length == length
    assert part.sha256 == expected_sha
    assert part.data is None  # the test server never held it either


def assert_bounded(growth: int, retained: int) -> None:
    assert growth < LIMIT, f"peak growth {growth / 1e6:.1f} MB"
    assert retained < RETAINED_LIMIT, f"retained {retained / 1e6:.1f} MB"


def client_for(env: Env) -> EmailAwesome:
    return EmailAwesome(api_key="ea_test_memory_key", base_url=env.api.url, timeout=300.0)


def warm_up(client: EmailAwesome, env: Env) -> None:
    client.lists.upload(b"email\n" * (WARM // 6), filename="warm.csv")
    env.download_size = WARM
    env.serve_download()
    client.lists.download("l-1", Sink())
    env.download_size = SIZE
    env.serve_download()


def test_upload_100mb_from_a_path(env: Env, traced: None) -> None:
    with client_for(env) as client:
        warm_up(client, env)
        growth, retained = measured(lambda: client.lists.upload(env.source))
    assert_received_upload(env, env.expected_sha, SIZE)
    assert_bounded(growth, retained)


def test_upload_100mb_from_a_binary_file_object(env: Env, traced: None) -> None:
    with client_for(env) as client, open(env.source, "rb") as source:
        warm_up(client, env)
        growth, retained = measured(lambda: client.lists.upload(source, filename="big.csv"))
        assert not source.closed
    assert_received_upload(env, env.expected_sha, SIZE)
    assert_bounded(growth, retained)


def test_upload_100mb_from_bytes_makes_no_copy(env: Env, traced: None) -> None:
    data = b"".join(csv_chunks(SIZE))  # the caller's own 100 MB is part of the baseline
    with client_for(env) as client:
        warm_up(client, env)
        growth, retained = measured(lambda: client.lists.upload(data, filename="big.csv"))
    assert_received_upload(env, env.expected_sha, SIZE)
    assert_bounded(growth, retained)


def test_download_100mb_to_a_path(env: Env, traced: None, tmp_path: Path) -> None:
    dest = tmp_path / "download-100mb.csv"
    with client_for(env) as client:
        warm_up(client, env)
        growth, retained = measured(lambda: client.lists.download("l-1", dest))
    assert dest.stat().st_size == SIZE
    digest = hashlib.sha256()
    with open(dest, "rb") as written:
        while block := written.read(1 << 20):
            digest.update(block)
    assert digest.hexdigest() == env.expected_sha
    assert_bounded(growth, retained)


def test_download_100mb_to_a_binary_file_object(env: Env, traced: None) -> None:
    sink = Sink()
    with client_for(env) as client:
        warm_up(client, env)
        growth, retained = measured(lambda: client.lists.download("l-1", sink))
        assert not sink.closed
    assert sink.length == SIZE
    assert sink.digest.hexdigest() == env.expected_sha
    assert_bounded(growth, retained)
