"""Test support for the lists tests: an in-process HTTP server that records requests.

It speaks HTTP/1.1, decodes chunked request bodies, and parses ``multipart/form-data`` bodies as
a stream (never holding a whole file part), so 100 MB uploads are checked structurally and by
SHA-256 of the received ``file`` part. Everything binds to 127.0.0.1 on an ephemeral port.
"""

from __future__ import annotations

import hashlib
import itertools
import socket
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from email.message import Message
from email.utils import collapse_rfc2231_value
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlsplit

CHUNK_SIZE = 64 * 1024
KEEP_LIMIT = 4 * 1024 * 1024
_SEQ = itertools.count(1)


@dataclass
class Part:
    name: str | None
    filename: str | None
    headers: dict[str, str]
    length: int
    sha256: str
    data: bytes | None  # None when the part was larger than KEEP_LIMIT


@dataclass
class Seen:
    seq: int
    method: str
    target: str  # raw request target: path plus raw query
    path: str
    query: list[tuple[str, str]]
    headers: dict[str, str]  # lower-case names
    body: bytes
    parts: list[Part] | None
    error: str | None = None

    def part_named(self, name: str) -> list[Part]:
        return [p for p in (self.parts or []) if p.name == name]


def _param(value: str, name: str, header: str) -> str | None:
    msg = Message()
    msg[header] = value
    found = msg.get_param(name, header=header)
    if found is None:
        return None
    if isinstance(found, tuple):
        return str(collapse_rfc2231_value(found))
    return str(found)


class _Accumulator:
    def __init__(self, keep_limit: int) -> None:
        self.digest = hashlib.sha256()
        self.length = 0
        self.kept: bytearray | None = bytearray()
        self._limit = keep_limit

    def add(self, piece: bytes) -> None:
        self.digest.update(piece)
        self.length += len(piece)
        if self.kept is not None:
            self.kept += piece
            if len(self.kept) > self._limit:
                self.kept = None


def parse_multipart(
    chunks: Iterable[bytes], boundary: bytes, keep_limit: int = KEEP_LIMIT
) -> list[Part]:
    """Parse a multipart body from a stream of chunks, hashing each part as it goes by."""
    source = iter(chunks)
    delim = b"\r\n--" + boundary
    first = b"--" + boundary
    state = {"buf": b""}

    def pull() -> None:
        try:
            state["buf"] += next(source)
        except StopIteration:
            raise ValueError("truncated multipart body") from None

    while len(state["buf"]) < len(first) + 2:
        pull()
    if not state["buf"].startswith(first):
        raise ValueError("missing opening boundary")
    state["buf"] = state["buf"][len(first) :]
    parts: list[Part] = []
    while True:
        while len(state["buf"]) < 2:
            pull()
        if state["buf"].startswith(b"--"):
            break
        if not state["buf"].startswith(b"\r\n"):
            raise ValueError("malformed boundary line")
        state["buf"] = state["buf"][2:]
        while b"\r\n\r\n" not in state["buf"]:
            pull()
        raw_head, state["buf"] = state["buf"].split(b"\r\n\r\n", 1)
        headers: dict[str, str] = {}
        for line in raw_head.decode("utf-8").split("\r\n"):
            key, _, value = line.partition(":")
            headers[key.strip().lower()] = value.strip()
        disposition = headers.get("content-disposition", "")
        acc = _Accumulator(keep_limit)
        keep_tail = len(delim) - 1
        while True:
            idx = state["buf"].find(delim)
            if idx >= 0:
                acc.add(state["buf"][:idx])
                state["buf"] = state["buf"][idx + len(delim) :]
                break
            if len(state["buf"]) > keep_tail:
                acc.add(state["buf"][:-keep_tail])
                state["buf"] = state["buf"][-keep_tail:]
            pull()
        parts.append(
            Part(
                name=_param(disposition, "name", "content-disposition"),
                filename=_param(disposition, "filename", "content-disposition"),
                headers=headers,
                length=acc.length,
                sha256=acc.digest.hexdigest(),
                data=bytes(acc.kept) if acc.kept is not None else None,
            )
        )
    for _ in source:  # drain the epilogue
        pass
    return parts


Behavior = Callable[[Seen, "Handler"], None]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _Server

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _body_chunks(self) -> Iterator[bytes]:
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass
                    return
                remaining = size
                while remaining:
                    data = self.rfile.read(min(remaining, CHUNK_SIZE))
                    if not data:
                        return
                    remaining -= len(data)
                    yield data
                self.rfile.readline()
        else:
            remaining = int(self.headers.get("Content-Length") or 0)
            while remaining:
                data = self.rfile.read(min(remaining, CHUNK_SIZE))
                if not data:
                    return
                remaining -= len(data)
                yield data

    def _handle(self) -> None:
        stub = self.server.stub
        parts: list[Part] | None = None
        body = b""
        error: str | None = None
        content_type = self.headers.get("Content-Type", "")
        if self.command in ("POST", "PUT", "PATCH"):
            if stub.pause:
                time.sleep(stub.pause)
            boundary = (
                _param(content_type, "boundary", "content-type")
                if content_type.startswith("multipart/form-data")
                else None
            )
            if boundary:
                try:
                    parts = parse_multipart(self._body_chunks(), boundary.encode("ascii"))
                except ValueError as exc:
                    error = str(exc)
            else:
                body = b"".join(self._body_chunks())
        split = urlsplit(self.path)
        seen = Seen(
            seq=next(_SEQ),
            method=self.command,
            target=self.path,
            path=split.path,
            query=parse_qsl(split.query, keep_blank_values=True),
            headers={k.lower(): v for k, v in self.headers.items()},
            body=body,
            parts=parts,
            error=error,
        )
        stub.seen.append(seen)
        if error is not None:
            self.reply(400, b"bad multipart")
            return
        stub.behavior(seen, self)

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _handle

    def reply(
        self,
        status: int,
        body: bytes = b"",
        content_type: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        if content_type:
            self.send_header("Content-Type", content_type)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def drop(self) -> None:
        """Close the connection without sending anything (or the rest of a response)."""
        self.close_connection = True
        try:
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def stream(
        self, chunks: Iterable[bytes], total: int, truncate_after: int | None = None
    ) -> None:
        """Send a 200 text/csv of ``total`` bytes; cut the connection after ``truncate_after``."""
        self.send_response(200)
        self.send_header("Content-Type", "text/csv")
        self.send_header("Content-Length", str(total))
        self.end_headers()
        sent = 0
        try:
            for chunk in chunks:
                if truncate_after is not None and sent + len(chunk) > truncate_after:
                    self.wfile.write(chunk[: truncate_after - sent])
                    self.wfile.flush()
                    self.drop()
                    return
                self.wfile.write(chunk)
                sent += len(chunk)
        except OSError:
            self.close_connection = True


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    stub: StubServer


@dataclass
class StubServer:
    behavior: Behavior = field(default=lambda seen, h: h.reply(500))
    pause: float = 0.0
    seen: list[Seen] = field(default_factory=list)
    release: threading.Event = field(default_factory=threading.Event)

    def __post_init__(self) -> None:
        self._httpd = _Server(("127.0.0.1", 0), Handler)
        self._httpd.stub = self
        self.url = f"http://127.0.0.1:{self._httpd.server_address[1]}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.release.set()
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


# --- behaviors ---------------------------------------------------------------------------------


def reply_json(status: int, obj: object, headers: dict[str, str] | None = None) -> Behavior:
    import json

    payload = json.dumps(obj).encode()
    return lambda seen, h: h.reply(status, payload, "application/json", headers)


def reply_bytes(status: int, body: bytes, content_type: str = "text/csv") -> Behavior:
    return lambda seen, h: h.reply(status, body, content_type)


def reply_redirect(status: int, location: str) -> Behavior:
    return lambda seen, h: h.reply(status, b"", None, {"Location": location})


def drop(seen: Seen, h: Handler) -> None:
    h.drop()


def hang(seen: Seen, h: Handler) -> None:
    """Never answer until the server is closed (for client-timeout tests)."""
    h.server.stub.release.wait(10)
    h.drop()


def stream_data(data: bytes, truncate_after: int | None = None) -> Behavior:
    return lambda seen, h: h.stream(
        (data[i : i + CHUNK_SIZE] for i in range(0, len(data), CHUNK_SIZE)),
        len(data),
        truncate_after,
    )


def seq(*behaviors: Behavior) -> Behavior:
    """Use each behavior once, in order; the last one repeats."""
    lock = threading.Lock()
    state = {"n": 0}

    def run(seen: Seen, h: Handler) -> None:
        with lock:
            index = min(state["n"], len(behaviors) - 1)
            state["n"] += 1
        behaviors[index](seen, h)

    return run


def closed_port_url() -> str:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{sock.getsockname()[1]}"


# --- deterministic CSV payloads ------------------------------------------------------------------

_LINE = b"jane.doe@example.com,VALID,padding-0123456789-abcdefghij\n"
CSV_CHUNK = (_LINE * (CHUNK_SIZE // len(_LINE) + 1))[:CHUNK_SIZE]


def csv_chunks(total: int) -> Iterator[bytes]:
    """``total`` bytes of CSV-like data in 64 KiB chunks, generated on the fly."""
    remaining = total
    while remaining > 0:
        n = min(remaining, CHUNK_SIZE)
        yield CSV_CHUNK if n == CHUNK_SIZE else CSV_CHUNK[:n]
        remaining -= n


def sha256_of(chunks: Iterable[bytes]) -> str:
    digest = hashlib.sha256()
    for chunk in chunks:
        digest.update(chunk)
    return digest.hexdigest()
