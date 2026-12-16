"""Atomic list download (decisions D6, D5 and D25).

D6: ``lists.download`` to a file path writes an exclusively created 0600 temp file
``.ea-<random>.tmp`` in the destination's directory, gives it the final mode (the replaced file's
mode, else 0666 & ~umask) and renames it over the destination on success. On any failure the
pre-existing destination is unchanged and no temp file is left behind. A temp-name collision (a
planted file or symlink) is never followed or overwritten. Stream destinations are unaffected.
D5: local filesystem errors surface as the platform's native ``OSError`` subclass, unwrapped.
D25: a link-host 401/403 keeps its status class and ``http_status`` but reads exactly
"download link rejected (expired or invalid)" and carries no part of the link; API-host messages
are unchanged.

The random source of the temp name is forced by patching every candidate the implementation may
use (``secrets.token_hex``, ``secrets.token_urlsafe``, ``tempfile``'s name sequence); the planted
name therefore matches whichever one is used.
"""

from __future__ import annotations

import errno
import io
import itertools
import json
import os
import re
import secrets
import socket
import stat
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from test_lists_transfer import (
    RawServer,
    client_for,
    export_api,
    head_only,
    respond,
    serving,
)

from emailawesome import (
    ApiError,
    AuthenticationError,
    ConnectionError,
    EmailAwesome,
)

pytestmark = [pytest.mark.timeout(60)]

OLD = b"old,content\nkept@example.com,VALID\n"
FRESH = b"jane@example.com,VALID\nbob@example.com,INVALID\n"
PART = b"partial,row\n" * 700
SECRET = "SigSecretValue123"
D25_TEXT = "download link rejected (expired or invalid)"
TEMP_RE = re.compile(r"^\.ea-[0-9A-Za-z_-]+\.tmp$")
FIXED = "abababababababab"
TEMP_NAME = f".ea-{FIXED}.tmp"

Req = tuple[RawServer, socket.socket, str, str, dict[str, str], bytes]


def _ok(srv: RawServer, conn: socket.socket, *_: Any) -> None:
    head_only(conn, len(FRESH))
    conn.sendall(FRESH)


def _mid(srv: RawServer, conn: socket.socket, *_: Any) -> None:
    head_only(conn, len(PART) * 4)
    conn.sendall(PART)
    time.sleep(0.05)  # then the connection closes short of Content-Length


def _stall(srv: RawServer, conn: socket.socket, *_: Any) -> None:
    head_only(conn, len(PART) * 4)
    conn.sendall(PART)
    srv.stop.wait(5)


def _status(code: int, body: bytes) -> Callable[..., None]:
    def handler(srv: RawServer, conn: socket.socket, *_: Any) -> None:
        respond(conn, code, body)

    return handler


def _echo401(srv: RawServer, conn: socket.socket, *_: Any) -> None:
    respond(
        conn,
        401,
        json.dumps(
            {"uuid": f"req-{SECRET}", "errors": [{"message": f"bad sig={SECRET}"}]}
        ).encode(),
    )


class Held:
    """A link host that sends one chunk and then holds the body open until released."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.started = threading.Event()

    def __call__(self, srv: RawServer, conn: socket.socket, *_: Any) -> None:
        head_only(conn, len(FRESH))
        conn.sendall(FRESH[:10])
        self.started.set()
        self.release.wait(10)
        conn.sendall(FRESH[10:])


def _download(
    link_handler: Callable[..., None], dest: Any, *, api_status: int = 201
) -> BaseException | None:
    with serving(link_handler) as link_host, serving(lambda *a: None) as api:
        api.handler = export_api(f"{link_host.url}/dl?sig={SECRET}", api_status)
        try:
            with EmailAwesome(
                api_key="test-key-0123456789", base_url=api.url, timeout=0.3, max_retries=0
            ) as client:
                client.lists.download("L1", dest)
        except BaseException as error:  # noqa: BLE001 - the test inspects it
            return error
    return None


def _seed(tmp_path: Path, name: str = "results.csv") -> Path:
    dest = tmp_path / name
    dest.write_bytes(OLD)
    return dest


def _untouched(tmp_path: Path, dest: Path, name: str = "results.csv") -> None:
    assert dest.read_bytes() == OLD
    assert sorted(os.listdir(tmp_path)) == [name]


@pytest.fixture
def fixed_random(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(secrets, "token_hex", lambda *a, **k: FIXED)
    monkeypatch.setattr(secrets, "token_urlsafe", lambda *a, **k: FIXED)
    monkeypatch.setattr(tempfile, "_get_candidate_names", lambda: itertools.repeat(FIXED))


# --- D6: atomic replace -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "link_handler", [_mid, _stall, _status(500, b"boom")], ids=["mid-body", "stall", "link-500"]
)
def test_failed_download_leaves_existing_file_unchanged_and_no_temp(
    tmp_path: Path, link_handler: Callable[..., None]
) -> None:
    dest = _seed(tmp_path)
    error = _download(link_handler, dest)
    assert error is not None
    _untouched(tmp_path, dest)


def test_successful_download_replaces_content_and_leaves_no_temp(tmp_path: Path) -> None:
    dest = _seed(tmp_path)
    assert _download(_ok, dest) is None
    assert dest.read_bytes() == FRESH
    assert os.listdir(tmp_path) == ["results.csv"]


def test_250_byte_basename_downloads(tmp_path: Path) -> None:
    name = "a" * 250
    assert _download(_ok, tmp_path / name) is None
    assert (tmp_path / name).read_bytes() == FRESH
    assert os.listdir(tmp_path) == [name]


def test_existing_destination_keeps_its_mode(tmp_path: Path) -> None:
    dest = _seed(tmp_path)
    dest.chmod(0o640)
    assert _download(_ok, dest) is None
    assert stat.S_IMODE(dest.stat().st_mode) == 0o640


def _proc_umask() -> int | None:
    try:
        with open("/proc/self/status") as status:
            for line in status:
                if line.startswith("Umask:"):
                    return int(line.split()[1], 8)
    except OSError:
        return None
    return None


@pytest.fixture
def pinned_umask() -> Iterator[int]:
    """Pin the process umask to 027 for the test (a non-vacuous value), restoring it after."""
    previous = os.umask(0o027)
    try:
        yield 0o027
    finally:
        os.umask(previous)


def test_new_destination_gets_umask_default_mode(tmp_path: Path, pinned_umask: int) -> None:
    dest = tmp_path / "fresh.csv"
    seen = _proc_umask()
    if seen is not None:
        assert seen == pinned_umask
    assert _download(_ok, dest) is None
    assert stat.S_IMODE(dest.stat().st_mode) == 0o666 & ~pinned_umask == 0o640


def test_download_never_calls_os_umask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pinned_umask: int
) -> None:
    calls: list[Any] = []
    real = os.umask

    def spy(mask: int) -> int:
        calls.append(mask)
        return real(mask)

    monkeypatch.setattr(os, "umask", spy)
    assert _download(_ok, tmp_path / "fresh.csv") is None
    assert calls == []


@pytest.mark.skipif(_proc_umask() is None, reason="/proc/self/status has no Umask line")
def test_concurrent_downloads_to_new_paths_keep_umask_and_default_mode(
    tmp_path: Path, pinned_umask: int
) -> None:
    results: list[BaseException | None] = []
    threads = [
        threading.Thread(target=lambda i=i: results.append(_download(_ok, tmp_path / f"n{i}.csv")))
        for i in range(8)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert results == [None] * 8, results
    assert _proc_umask() == pinned_umask
    for i in range(8):
        assert stat.S_IMODE((tmp_path / f"n{i}.csv").stat().st_mode) == 0o666 & ~pinned_umask


def test_temp_file_open_includes_o_binary_bit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "O_BINARY", 0x8000, raising=False)
    real = os.open
    flags_seen: list[int] = []

    def spy(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if os.path.basename(os.fsdecode(path)).startswith(".ea-") and flags & os.O_EXCL:
            flags_seen.append(flags)
        return real(path, flags & ~0x8000, *args, **kwargs)

    monkeypatch.setattr(os, "open", spy)
    assert _download(_ok, tmp_path / "fresh.csv") is None
    assert flags_seen, "no exclusive temp-file open was seen"
    assert all(f & 0x8000 for f in flags_seen), flags_seen
    assert all(f & os.O_EXCL and f & os.O_CREAT and f & os.O_WRONLY for f in flags_seen)


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode handling")
def test_final_mode_is_set_with_fchmod_never_chmod_by_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = _seed(tmp_path)
    dest.chmod(0o640)
    chmod_paths: list[str] = []
    fchmod_modes: list[int] = []
    real_chmod, real_fchmod = os.chmod, os.fchmod

    def chmod_spy(path: Any, mode: int, *args: Any, **kwargs: Any) -> None:
        chmod_paths.append(os.fsdecode(path) if not isinstance(path, int) else str(path))
        real_chmod(path, mode, *args, **kwargs)

    def fchmod_spy(fd: int, mode: int) -> None:
        fchmod_modes.append(mode)
        real_fchmod(fd, mode)

    monkeypatch.setattr(os, "chmod", chmod_spy)
    monkeypatch.setattr(os, "fchmod", fchmod_spy)
    assert _download(_ok, dest) is None
    assert not [p for p in chmod_paths if os.path.basename(p).startswith(".ea-")], chmod_paths
    assert fchmod_modes == [0o640], fchmod_modes
    assert stat.S_IMODE(dest.stat().st_mode) == 0o640


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode handling")
def test_replaced_file_with_setuid_setgid_gets_only_permission_bits(tmp_path: Path) -> None:
    dest = _seed(tmp_path)
    try:
        dest.chmod(0o6755)
    except PermissionError:
        pytest.skip("setuid/setgid bits cannot be set here")
    if not stat.S_IMODE(dest.stat().st_mode) & 0o6000:
        pytest.skip("setuid/setgid bits are not kept here")
    assert _download(_ok, dest) is None
    assert stat.S_IMODE(dest.stat().st_mode) == 0o755


def test_fd_is_closed_and_no_temp_left_when_wrapping_it_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import emailawesome.lists as lists_module

    real = os.open
    fds: list[int] = []

    def spy(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        fd = real(path, flags, *args, **kwargs)
        if os.path.basename(os.fsdecode(path)).startswith(".ea-"):
            fds.append(fd)
        return fd

    def broken_open(*args: Any, **kwargs: Any) -> Any:
        raise OSError(errno.EMFILE, "cannot wrap")

    monkeypatch.setattr(os, "open", spy)
    monkeypatch.setattr(lists_module, "open", broken_open, raising=False)
    dest = _seed(tmp_path)
    error = _download(_ok, dest)
    assert isinstance(error, OSError), repr(error)
    assert len(fds) == 1, fds
    with pytest.raises(OSError) as closed:
        os.fstat(fds[0])
    assert closed.value.errno == errno.EBADF
    _untouched(tmp_path, dest)


def _temp_names_while_held(tmp_path: Path, dest: Path) -> tuple[list[str], list[int]]:
    held = Held()
    names: list[str] = []
    modes: list[int] = []
    result: list[BaseException | None] = []
    worker = threading.Thread(target=lambda: result.append(_download(held, dest)))
    worker.start()
    try:
        assert held.started.wait(5)
        time.sleep(0.1)
        names = [n for n in os.listdir(tmp_path) if n != dest.name]
        modes = [stat.S_IMODE(os.stat(tmp_path / n).st_mode) for n in names]
    finally:
        held.release.set()
        worker.join(10)
    assert result == [None], result
    return names, modes


def test_in_flight_temp_file_name_pattern(tmp_path: Path) -> None:
    names, _ = _temp_names_while_held(tmp_path, _seed(tmp_path))
    assert len(names) == 1, names
    assert TEMP_RE.match(names[0]), names[0]


def test_in_flight_temp_file_mode_is_0600(tmp_path: Path) -> None:
    dest = _seed(tmp_path)
    dest.chmod(0o644)
    _, modes = _temp_names_while_held(tmp_path, dest)
    assert modes == [0o600], modes


def test_planted_file_at_temp_name_raises_file_exists_and_is_untouched(
    tmp_path: Path, fixed_random: None
) -> None:
    dest = _seed(tmp_path)
    (tmp_path / TEMP_NAME).write_bytes(b"planted")
    error = _download(_ok, dest)
    assert isinstance(error, FileExistsError), repr(error)
    assert not isinstance(error, ConnectionError)
    assert (tmp_path / TEMP_NAME).read_bytes() == b"planted"
    assert dest.read_bytes() == OLD
    assert sorted(os.listdir(tmp_path)) == [TEMP_NAME, "results.csv"]


def test_planted_symlink_at_temp_name_is_not_followed(tmp_path: Path, fixed_random: None) -> None:
    dest = _seed(tmp_path)
    victim = tmp_path / "victim.txt"
    victim.write_bytes(b"victim-content")
    os.symlink(victim, tmp_path / TEMP_NAME)
    error = _download(_ok, dest)
    assert isinstance(error, FileExistsError), repr(error)
    assert victim.read_bytes() == b"victim-content"
    assert dest.read_bytes() == OLD


def test_two_downloads_use_different_temp_names(tmp_path: Path) -> None:
    first_all, _ = _temp_names_while_held(tmp_path, tmp_path / "r0.csv")
    second_all, _ = _temp_names_while_held(tmp_path, tmp_path / "r1.csv")
    first = [n for n in first_all if TEMP_RE.match(n)]
    second = [n for n in second_all if TEMP_RE.match(n)]
    assert len(first) == 1 and len(second) == 1, (first, second)
    assert first[0] != second[0]


def test_symlink_destination_is_replaced_by_regular_file_and_target_unchanged(
    tmp_path: Path,
) -> None:
    target = tmp_path / "target.csv"
    target.write_bytes(OLD)
    dest = tmp_path / "link.csv"
    os.symlink(target, dest)
    assert _download(_ok, dest) is None
    assert not dest.is_symlink()
    assert dest.read_bytes() == FRESH
    assert target.read_bytes() == OLD


# --- D5: native local errors ------------------------------------------------------------------


def test_missing_parent_directory_raises_native_file_not_found(tmp_path: Path) -> None:
    error = _download(_ok, tmp_path / "nope" / "results.csv")
    assert isinstance(error, FileNotFoundError), repr(error)
    assert not isinstance(error, ConnectionError)
    assert os.listdir(tmp_path) == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_unwritable_directory_raises_native_permission_error(tmp_path: Path) -> None:
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o500)
    try:
        error = _download(_ok, ro / "results.csv")
    finally:
        ro.chmod(0o700)
    assert isinstance(error, PermissionError), repr(error)
    assert not isinstance(error, ConnectionError)


# --- D25: link-host rejection wording ---------------------------------------------------------


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("to_stream", [False, True], ids=["path", "stream"])
def test_link_host_401_403_exact_message_and_no_link_leak(
    tmp_path: Path, status: int, to_stream: bool
) -> None:
    dest: Any = io.BytesIO() if to_stream else tmp_path / "x.csv"
    error = _download(_status(status, b"denied"), dest)
    assert isinstance(error, AuthenticationError), repr(error)
    assert error.http_status == status
    assert str(error) == D25_TEXT
    for part in (SECRET, "sig=", "/dl", "127.0.0.1", "http://"):
        assert part not in str(error)
        assert part not in repr(error.body)


def test_link_host_error_body_echoing_the_secret_does_not_leak(tmp_path: Path) -> None:
    error = _download(_echo401, tmp_path / "x.csv")
    assert isinstance(error, AuthenticationError), repr(error)
    assert str(error) == D25_TEXT
    assert SECRET not in (error.request_id or "")
    assert SECRET not in repr(error.body)
    assert SECRET not in repr(error.messages)


def test_api_host_401_keeps_its_current_message(tmp_path: Path) -> None:
    with (
        serving(_status(401, b'{"message": "Invalid credentials"}')) as api,
        client_for(api.url) as client,
        pytest.raises(AuthenticationError) as caught,
    ):
        client.lists.download("L1", tmp_path / "x.csv")
    assert not isinstance(caught.value, ConnectionError)
    assert caught.value.http_status == 401
    assert str(caught.value) == "HTTP 401: Invalid credentials"
    assert isinstance(caught.value, ApiError)


# --- guard: stream destinations behave as before ----------------------------------------------


def test_stream_destination_receives_the_bytes(tmp_path: Path) -> None:
    sink = io.BytesIO()
    assert _download(_ok, sink) is None
    assert sink.getvalue() == FRESH
    assert not sink.closed
