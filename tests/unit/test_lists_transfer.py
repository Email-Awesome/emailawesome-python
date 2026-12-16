"""Streamed-transfer timeouts and download-link hardening.

Every timing case runs against a real local server on raw sockets (no respx): the behaviour
under test is when bytes arrive, which a mock transport cannot express. Timeouts are 300 ms, so
each case finishes in about a second, with bounded tolerances on the elapsed time.

Items:

* (1) download: a body that stalls raises the SDK ``TimeoutError`` about one timeout after the
  last chunk; a body that trickles a chunk every 0.5 x timeout and runs longer than the timeout
  completes (the timeout is an idle timeout between chunks).
* (2) the same two cases for a streamed upload whose server stops reading / reads slowly.
* (4) an ``http`` download link on a non-loopback host raises ``ApiError`` and sends no request
  to that host; ``http`` on localhost, 127.0.0.1 and [::1] is accepted. 127.0.0.2 is used as the
  non-loopback name: Linux routes it to this machine, so a request that wrongly goes out is seen.
* (5) a gzip link-host error body that inflates to 10 MB is read with at most 64 KiB plus one
  chunk of raw bytes (measured as the raw bytes the server managed to send).
* (6) a download response without a ``download_link`` raises ``ApiError`` carrying the export
  response's real status.
* (7) non-streamed calls (``account.status``, ``validations.get`` and realtime, whose fixed
  15 s / 40 s are overridden through the module constants) are bounded by a whole-call
  deadline: a server that trickles one byte per interval past the timeout raises ``TimeoutError``
  at about the timeout.
"""

from __future__ import annotations

import gzip
import io
import json
import random
import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from typing import Any

import pytest

from emailawesome import ApiError, EmailAwesome, TimeoutError

TIMEOUT = 0.3
CHUNK = 64 * 1024
KEY = "test-key-0123456789"
EXPORT_PATH = "/api/validations/lists/L1/export"

pytestmark = pytest.mark.timeout(60)

Handler = Callable[["RawServer", socket.socket, str, str, dict[str, str], bytes], None]


class RawServer:
    """A one-request-per-connection HTTP server on raw sockets, running ``handler`` per request."""

    def __init__(self, handler: Handler, host: str = "127.0.0.1") -> None:
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        self._listener = socket.socket(family, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind((host, 0))
        self._listener.listen(16)
        self._listener.settimeout(0.1)
        self.port: int = self._listener.getsockname()[1]
        self.handler = handler
        self.stop = threading.Event()
        self.paths: list[str] = []
        self.answered = 0
        self.headers_seen: dict[str, str] = {}
        self.sent = 0
        self.facts: dict[str, int] = {}
        self.done = threading.Event()
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _accept(self) -> None:
        while not self.stop.is_set():
            try:
                conn, _ = self._listener.accept()
            except OSError:  # accept timeout (poll the stop flag) or closed listener
                continue
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(10)
            raw = b""
            while b"\r\n\r\n" not in raw:
                piece = conn.recv(65536)
                if not piece:
                    return
                raw += piece
            head, _, rest = raw.partition(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            method, target, _ = lines[0].split(" ", 2)
            headers = {
                k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:])
            }
            path = target.split("?", 1)[0]
            self.paths.append(path)
            self.headers_seen = headers
            self.handler(self, conn, method, path, headers, rest)
            self.answered += 1
        except OSError:
            pass
        finally:
            self.done.set()
            with suppress(OSError):
                conn.close()

    def close(self) -> None:
        self.stop.set()
        self._listener.close()
        self._thread.join(timeout=2)


@contextmanager
def serving(handler: Handler, host: str = "127.0.0.1") -> Iterator[RawServer]:
    server = RawServer(handler, host)
    try:
        yield server
    finally:
        server.close()


def respond(conn: socket.socket, status: int, body: bytes, extra: str = "") -> None:
    conn.sendall(
        f"HTTP/1.1 {status} X\r\nContent-Type: application/json\r\nConnection: close\r\n"
        f"Content-Length: {len(body)}\r\n{extra}\r\n".encode()
        + body
    )


def head_only(conn: socket.socket, length: int, extra: str = "") -> None:
    conn.sendall(
        f"HTTP/1.1 200 OK\r\nContent-Type: text/csv\r\nConnection: close\r\n"
        f"Content-Length: {length}\r\n{extra}\r\n".encode()
    )


def export_api(link: str, status: int = 201) -> Handler:
    def handler(
        srv: RawServer, conn: socket.socket, m: str, p: str, h: dict[str, str], rest: bytes
    ) -> None:
        need = int(h.get("content-length") or 0) - len(rest)
        while need > 0:
            need -= len(conn.recv(need))
        respond(conn, status, json.dumps({"id": "e1", "download_link": link}).encode())

    return handler


def client_for(url: str, **kwargs: Any) -> EmailAwesome:
    return EmailAwesome(api_key=KEY, base_url=url, timeout=TIMEOUT, max_retries=0, **kwargs)


def timed(call: Callable[[], Any]) -> tuple[float, BaseException | None]:
    start = time.monotonic()
    try:
        call()
    except BaseException as error:  # noqa: BLE001 - the test inspects it
        return time.monotonic() - start, error
    return time.monotonic() - start, None


# --- (1) streamed download: stall versus trickle ---------------------------------------------


def stalled_body(
    srv: RawServer, conn: socket.socket, m: str, p: str, h: dict[str, str], rest: bytes
) -> None:
    head_only(conn, 100_000)
    conn.sendall(b"a,b\n" * 3)  # one chunk, then nothing
    srv.stop.wait(5)


def trickled_body(
    srv: RawServer, conn: socket.socket, m: str, p: str, h: dict[str, str], rest: bytes
) -> None:
    pieces = 6
    head_only(conn, pieces * 1000)
    for _ in range(pieces):
        time.sleep(TIMEOUT / 2)
        conn.sendall(b"x" * 1000)


def test_download_stalled_body_raises_sdk_timeout_about_one_timeout_after_last_chunk() -> None:
    with serving(stalled_body) as link_host, serving(lambda *a: None) as api:
        api.handler = export_api(f"{link_host.url}/dl")
        sink = io.BytesIO()
        with client_for(api.url) as client:
            elapsed, error = timed(lambda: client.lists.download("L1", sink))
    assert isinstance(error, TimeoutError), repr(error)
    assert TIMEOUT * 0.8 <= elapsed <= TIMEOUT * 4, elapsed


def test_download_body_trickling_a_chunk_every_half_timeout_completes_past_the_timeout() -> None:
    with serving(trickled_body) as link_host, serving(lambda *a: None) as api:
        api.handler = export_api(f"{link_host.url}/dl")
        sink = io.BytesIO()
        with client_for(api.url) as client:
            elapsed, error = timed(lambda: client.lists.download("L1", sink))
    assert error is None, repr(error)
    assert sink.getvalue() == b"x" * 6000
    assert elapsed > TIMEOUT, elapsed  # the body outlived the timeout, chunk by chunk


# --- (2) streamed upload: server stops reading versus reads slowly ----------------------------

UPLOAD_BYTES = bytes(64 * 1024 * 1024)  # one shared zero buffer; sent as views, never copied
LIST_WIRE = json.dumps({"id": "l-1", "name": "big.csv", "status": "PENDING"}).encode()


def deaf_server(
    srv: RawServer, conn: socket.socket, m: str, p: str, h: dict[str, str], rest: bytes
) -> None:
    srv.stop.wait(5)  # request head read, body never read


class ChunkedPayload:
    """Incremental HTTP/1.1 chunked-body decoder that only counts payload bytes."""

    def __init__(self) -> None:
        self.payload = 0
        self.done = False
        self._buf = b""
        self._data_left = 0  # payload bytes left in the current chunk
        self._crlf_left = 0  # bytes of the CRLF that ends the current chunk

    def feed(self, data: bytes) -> None:
        self._buf += data
        while not self.done:
            if self._data_left:
                take = min(self._data_left, len(self._buf))
                self._buf = self._buf[take:]
                self._data_left -= take
                self.payload += take
                if self._data_left:
                    return
                self._crlf_left = 2
            if self._crlf_left:
                take = min(self._crlf_left, len(self._buf))
                self._buf = self._buf[take:]
                self._crlf_left -= take
                if self._crlf_left:
                    return
            line, sep, rest = self._buf.partition(b"\r\n")
            if not sep:
                return
            self._buf = rest
            size = int(line.split(b";")[0], 16)
            if size == 0:
                self.done = True
            self._data_left = size


def expected_upload_length(boundary: str) -> int:
    delim = f"--{boundary}\r\n".encode()
    head = (
        b'Content-Disposition: form-data; name="file"; filename="upload.csv"\r\n'
        b"Content-Type: text/csv\r\n\r\n"
    )
    return len(delim) + len(head) + len(UPLOAD_BYTES) + len(f"\r\n--{boundary}--\r\n".encode())


def slow_reader(
    srv: RawServer, conn: socket.socket, m: str, p: str, h: dict[str, str], rest: bytes
) -> None:
    body = ChunkedPayload()
    body.feed(rest)
    paused_with_data = 0
    conn.setblocking(False)
    while not body.done:
        time.sleep(TIMEOUT / 2)  # pause, then drain whatever is buffered
        first = True
        while True:
            try:
                data = conn.recv(1 << 20)
            except BlockingIOError:
                break
            if not data:
                return
            if first:
                paused_with_data += 1
                first = False
            body.feed(data)
            if body.done:
                break
    conn.setblocking(True)
    srv.facts["payload"] = body.payload
    srv.facts["paused_with_data"] = paused_with_data
    respond(conn, 201, LIST_WIRE)


def test_upload_to_a_server_that_stops_reading_raises_sdk_timeout_with_unknown_outcome() -> None:
    with serving(deaf_server) as api, client_for(api.url) as client:
        elapsed, error = timed(lambda: client.lists.upload(UPLOAD_BYTES))
    assert isinstance(error, TimeoutError), repr(error)
    assert error.outcome_unknown is True
    assert TIMEOUT * 0.8 <= elapsed <= TIMEOUT * 5, elapsed


def test_upload_to_a_slow_reader_completes_when_each_write_stays_within_the_timeout() -> None:
    with serving(slow_reader) as api, client_for(api.url) as client:
        _, error = timed(lambda: client.lists.upload(UPLOAD_BYTES))
        api.done.wait(5)
    assert error is None, repr(error)
    boundary = api.headers_seen["content-type"].split("boundary=", 1)[1]
    assert api.facts["payload"] == expected_upload_length(boundary), api.facts
    assert api.facts["paused_with_data"] >= 1, "the reader never paused with data buffered"
    assert api.answered == 1 and len(api.paths) == 1, (api.answered, api.paths)


# --- (4) http download links ------------------------------------------------------------------


def csv_host(
    srv: RawServer, conn: socket.socket, m: str, p: str, h: dict[str, str], rest: bytes
) -> None:
    body = b"email,status\n"
    head_only(conn, len(body))
    conn.sendall(body)


def test_http_link_on_a_non_loopback_host_raises_api_error_and_sends_no_request() -> None:
    with serving(csv_host, "0.0.0.0") as link_host, serving(lambda *a: None) as api:  # noqa: S104
        api.handler = export_api(f"http://127.0.0.2:{link_host.port}/dl?sig=abc")
        sink = io.BytesIO()
        with client_for(api.url) as client:
            elapsed, error = timed(lambda: client.lists.download("L1", sink))
        link_host.done.wait(0.3)
        assert isinstance(error, ApiError), repr(error)
        assert link_host.paths == [], "a request was sent to the plain-http link host"
        assert sink.getvalue() == b""


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_http_link_on_a_loopback_host_is_accepted(host: str) -> None:
    bind = "::1" if host == "[::1]" else "127.0.0.1"
    try:
        link_host_cm = serving(csv_host, bind)
        link_host = link_host_cm.__enter__()
    except OSError:
        pytest.skip("IPv6 loopback unavailable")
    try:
        with serving(lambda *a: None) as api:
            api.handler = export_api(f"http://{host}:{link_host.port}/dl")
            sink = io.BytesIO()
            with client_for(api.url) as client:
                client.lists.download("L1", sink)
        assert sink.getvalue() == b"email,status\n"
    finally:
        link_host_cm.__exit__(None, None, None)


# --- (5) gzip error body capped on raw bytes --------------------------------------------------


def test_gzip_error_body_inflating_to_10_mb_is_read_with_at_most_64_kib_plus_one_chunk_of_raw() -> (
    None
):
    inflated = random.Random(7).randbytes(5_000_000).hex().encode()  # 10 MB over 16 symbols
    raw = gzip.compress(inflated, compresslevel=1)
    assert len(inflated) == 10_000_000 and len(raw) > 1_000_000  # cap, not size, ends the read

    def gzip_error(
        srv: RawServer, conn: socket.socket, m: str, p: str, h: dict[str, str], rest: bytes
    ) -> None:
        conn.sendall(
            f"HTTP/1.1 403 Forbidden\r\nContent-Type: text/plain\r\nContent-Encoding: gzip\r\n"
            f"Connection: close\r\nContent-Length: {len(raw)}\r\n\r\n".encode()
        )
        try:
            for start in range(0, len(raw), 8192):
                conn.sendall(raw[start : start + 8192])
                srv.sent = start + 8192
                time.sleep(0.002)  # paced, so the socket buffers hold little beyond what is read
        except OSError:
            pass

    with serving(gzip_error) as link_host, serving(lambda *a: None) as api:
        api.handler = export_api(f"{link_host.url}/dl?sig=abc")
        with client_for(api.url) as client:
            _, error = timed(lambda: client.lists.download("L1", io.BytesIO()))
        link_host.done.wait(5)
    assert isinstance(error, ApiError) and error.http_status == 403, repr(error)
    assert link_host.sent <= 64 * 1024 + CHUNK + CHUNK, link_host.sent  # cap + one chunk + buffers


# --- (6) missing download_link carries the export response's status ---------------------------


@pytest.mark.parametrize("status", [200, 202, 201])
def test_missing_download_link_raises_api_error_with_the_export_status(status: int) -> None:
    def no_link(
        srv: RawServer, conn: socket.socket, m: str, p: str, h: dict[str, str], rest: bytes
    ) -> None:
        respond(conn, status, json.dumps({"id": "e1"}).encode())

    with serving(no_link) as api, client_for(api.url) as client:
        _, error = timed(lambda: client.lists.download("L1", io.BytesIO()))
    assert isinstance(error, ApiError), repr(error)
    assert error.http_status == status


# --- (7) non-streamed calls: whole-call deadline ----------------------------------------------


def trickle_one_byte(
    srv: RawServer, conn: socket.socket, m: str, p: str, h: dict[str, str], rest: bytes
) -> None:
    need = int(h.get("content-length") or 0) - len(rest)
    while need > 0:
        need -= len(conn.recv(need))
    body = b'{"padding":"' + b"x" * 6 + b'"}'  # 20 bytes at one per 0.1 s: 2 s, about 7 timeouts
    head_only(conn, len(body))
    for i in range(len(body)):
        time.sleep(TIMEOUT / 3)
        conn.sendall(body[i : i + 1])


def assert_whole_call_deadline(call: Callable[[], Any]) -> None:
    elapsed, error = timed(call)
    assert isinstance(error, TimeoutError), repr(error)
    assert TIMEOUT * 0.8 <= elapsed <= TIMEOUT * 2.0, elapsed


def test_account_status_trickling_server_raises_timeout_at_about_the_timeout() -> None:
    with serving(trickle_one_byte) as api, client_for(api.url) as client:
        assert_whole_call_deadline(client.account.status)


def test_validations_get_trickling_server_raises_timeout_at_about_the_timeout() -> None:
    with serving(trickle_one_byte) as api, client_for(api.url) as client:
        assert_whole_call_deadline(lambda: client.validations.get("v-1"))


@pytest.mark.parametrize(
    ("extended", "constant"), [(False, "_STANDARD_TIMEOUT"), (True, "_EXTENDED_TIMEOUT")]
)
def test_realtime_trickling_server_raises_timeout_at_about_the_overridden_timeout(
    monkeypatch: pytest.MonkeyPatch, extended: bool, constant: str
) -> None:
    # The only seam for realtime's fixed 15 s / 40 s: the module constants passed per call.
    monkeypatch.setattr(f"emailawesome.realtime.{constant}", TIMEOUT)
    with serving(trickle_one_byte) as api, client_for(api.url) as client:
        assert_whole_call_deadline(lambda: client.realtime.validate("a@example.com", extended))


# --- (8) non-streamed calls: whole-call deadline covers the header phase ----------------------


def drain_request(conn: socket.socket, h: dict[str, str], rest: bytes) -> None:
    need = int(h.get("content-length") or 0) - len(rest)
    while need > 0:
        need -= len(conn.recv(need))


def trickle_headers(
    srv: RawServer, conn: socket.socket, m: str, p: str, h: dict[str, str], rest: bytes
) -> None:
    drain_request(conn, h, rest)
    head = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}"
    for i in range(len(head)):  # one byte per 0.1 s, under the per-read timeout: 6 s in all
        time.sleep(0.1)
        conn.sendall(head[i : i + 1])


def late_headers_then_silence(
    srv: RawServer, conn: socket.socket, m: str, p: str, h: dict[str, str], rest: bytes
) -> None:
    drain_request(conn, h, rest)
    time.sleep(TIMEOUT * 0.97)  # just under one timeout, so no per-read timeout fires
    conn.sendall(
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n"
    )
    srv.stop.wait(5)


def assert_deadline_between(call: Callable[[], Any], low: float, high: float) -> None:
    elapsed, error = timed(call)
    assert isinstance(error, TimeoutError), repr(error)
    assert low <= elapsed <= high, elapsed


def test_account_status_trickled_headers_raise_timeout_at_about_the_timeout() -> None:
    with serving(trickle_headers) as api, client_for(api.url) as client:
        assert_deadline_between(client.account.status, TIMEOUT * 0.8, TIMEOUT * 2.0)


def test_realtime_trickled_headers_raise_timeout_at_about_the_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("emailawesome.realtime._STANDARD_TIMEOUT", TIMEOUT)
    with serving(trickle_headers) as api, client_for(api.url) as client:
        assert_deadline_between(
            lambda: client.realtime.validate("a@example.com"), TIMEOUT * 0.8, TIMEOUT * 2.0
        )


def test_account_status_late_headers_then_silence_raise_timeout_not_at_twice_the_timeout() -> None:
    with serving(late_headers_then_silence) as api, client_for(api.url) as client:
        assert_deadline_between(client.account.status, TIMEOUT * 0.8, TIMEOUT * 1.7)


def test_realtime_late_headers_then_silence_raise_timeout_not_at_twice_the_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("emailawesome.realtime._STANDARD_TIMEOUT", TIMEOUT)
    with serving(late_headers_then_silence) as api, client_for(api.url) as client:
        assert_deadline_between(
            lambda: client.realtime.validate("a@example.com"), TIMEOUT * 0.8, TIMEOUT * 1.7
        )


# --- (9) fix cycle 2: connect/TLS phase, close-delimited bodies, pooling ----------------------


class TcpServer:
    """A bare TCP server running ``fn(server, conn)`` per accepted connection; counts accepts."""

    def __init__(self, fn: Callable[[TcpServer, socket.socket], None]) -> None:
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(16)
        self._listener.settimeout(0.1)
        self.port: int = self._listener.getsockname()[1]
        self.fn = fn
        self.stop = threading.Event()
        self.accepted = 0
        self.requests = 0
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()

    def _accept(self) -> None:
        while not self.stop.is_set():
            try:
                conn, _ = self._listener.accept()
            except OSError:
                continue
            self.accepted += 1
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(10)
            self.fn(self, conn)
        except OSError:
            pass
        finally:
            with suppress(OSError):
                conn.close()

    def close(self) -> None:
        self.stop.set()
        self._listener.close()
        self._thread.join(timeout=2)


@contextmanager
def tcp_serving(fn: Callable[[TcpServer, socket.socket], None]) -> Iterator[TcpServer]:
    server = TcpServer(fn)
    try:
        yield server
    finally:
        server.close()


def tls_record_trickle(srv: TcpServer, conn: socket.socket) -> None:
    conn.recv(65536)  # the ClientHello
    conn.sendall(b"\x16\x03\x03\x40\x00")  # a record header announcing 16384 bytes
    for _ in range(600):
        time.sleep(0.1)
        conn.sendall(b"\x00")


@pytest.mark.timeout(20)
def test_account_status_tls_handshake_trickle_raises_timeout_at_about_the_timeout() -> None:
    with tcp_serving(tls_record_trickle) as srv, client_for(f"https://127.0.0.1:{srv.port}") as c:
        assert_deadline_between(c.account.status, TIMEOUT * 0.8, TIMEOUT * 2.0)


def read_request(conn: socket.socket) -> bool:
    raw = b""
    while b"\r\n\r\n" not in raw:
        piece = conn.recv(65536)
        if not piece:
            return False
        raw += piece
    return True


def close_delimited_trickle(srv: TcpServer, conn: socket.socket) -> None:
    read_request(conn)
    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n")
    for byte in b'{"padding":"' + b"x" * 6 + b'"}':  # 20 bytes at 0.1 s: 2 s, then EOF
        time.sleep(0.1)
        conn.sendall(bytes([byte]))


def test_close_delimited_body_trickling_past_the_deadline_raises_timeout_not_a_truncated_success() -> (  # noqa: E501
    None
):
    with (
        tcp_serving(close_delimited_trickle) as srv,
        client_for(f"http://127.0.0.1:{srv.port}") as c,
    ):
        assert_deadline_between(c.account.status, TIMEOUT * 0.8, TIMEOUT * 2.0)


def keep_alive_json(srv: TcpServer, conn: socket.socket, slow_after_first: bool = False) -> None:
    while read_request(conn):
        srv.requests += 1
        body = b'{"status":"ok"}'
        head = (
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: keep-alive\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n"
        )
        if slow_after_first and srv.requests > 1:
            for i in range(len(head)):  # trickle the headers of every request after the first
                time.sleep(0.1)
                conn.sendall(head[i : i + 1])
            return
        conn.sendall(head + body)


def test_two_sequential_non_streamed_calls_reuse_one_tcp_connection() -> None:
    with tcp_serving(keep_alive_json) as srv, client_for(f"http://127.0.0.1:{srv.port}") as c:
        c.account.status()
        c.account.status()
        assert srv.requests == 2
        assert srv.accepted == 1, f"{srv.accepted} connections for 2 calls: no pooling"


def test_deadline_also_applies_to_a_call_that_reuses_a_pooled_connection() -> None:
    def slow_second(srv: TcpServer, conn: socket.socket) -> None:
        keep_alive_json(srv, conn, slow_after_first=True)

    with tcp_serving(slow_second) as srv, client_for(f"http://127.0.0.1:{srv.port}") as c:
        c.account.status()  # warms the pool; the server trickles the headers of the next request
        assert_deadline_between(c.account.status, TIMEOUT * 0.8, TIMEOUT * 2.0)
