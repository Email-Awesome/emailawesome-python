"""Data-model parity ruling: when the download link host answers a
non-2xx and reading its best-effort 64 KiB error body then fails (connection reset mid-body, a
stalled body hitting the idle timeout, a corrupt compressed body), the SDK raises the status-mapped
error for the real status (``AuthenticationError`` for 403) with whatever text was read, never a
``ConnectionError`` or ``TimeoutError``. A 2xx download keeps its transport errors.
"""

from __future__ import annotations

import io
import socket
import struct
import zlib
from typing import Any

import pytest
from test_lists_transfer import (
    TIMEOUT,
    RawServer,
    client_for,
    export_api,
    serving,
    timed,
)

from emailawesome import (
    ApiError,
    AuthenticationError,
    ConnectionError,
    NotFoundError,
    ServerError,
    TimeoutError,
)

pytestmark = pytest.mark.timeout(60)

STATUS_CLASS = {
    403: AuthenticationError,
    401: AuthenticationError,
    404: NotFoundError,
    500: ServerError,
}


def _head(status: int, length: int, extra: str = "") -> bytes:
    return (
        f"HTTP/1.1 {status} X\r\nContent-Type: text/plain\r\nConnection: close\r\n"
        f"Content-Length: {length}\r\n{extra}\r\n"
    ).encode()


def _reset(conn: socket.socket) -> None:
    conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    conn.close()


def _download(link_handler: Any) -> BaseException | None:
    with serving(link_handler) as link_host, serving(lambda *a: None) as api:
        api.handler = export_api(f"{link_host.url}/dl?sig=abc")
        with client_for(api.url) as client:
            _, error = timed(lambda: client.lists.download("L1", io.BytesIO()))
    return error


def _short_body(status: int, text: bytes) -> Any:
    def handler(
        srv: RawServer, conn: socket.socket, m: str, p: str, h: dict[str, str], rest: bytes
    ) -> None:
        conn.sendall(_head(status, 5000) + text)  # promises 5000 bytes, sends a few, closes

    return handler


def _reset_body(status: int, text: bytes) -> Any:
    def handler(
        srv: RawServer, conn: socket.socket, m: str, p: str, h: dict[str, str], rest: bytes
    ) -> None:
        conn.sendall(_head(status, 5000) + text)
        _reset(conn)

    return handler


def _stalled_body(status: int, text: bytes) -> Any:
    def handler(
        srv: RawServer, conn: socket.socket, m: str, p: str, h: dict[str, str], rest: bytes
    ) -> None:
        conn.sendall(_head(status, 5000) + text)
        srv.stop.wait(5)

    return handler


@pytest.mark.parametrize("status", [401, 403, 404, 500])
@pytest.mark.parametrize("make", [_short_body, _reset_body, _stalled_body])
def test_failed_error_body_read_raises_the_status_mapped_error(status: int, make: Any) -> None:
    error = _download(make(status, b"denied for now"))
    assert type(error) is STATUS_CLASS[status], repr(error)
    assert not isinstance(error, ConnectionError | TimeoutError)
    assert isinstance(error, ApiError)
    assert error.http_status == status


@pytest.mark.parametrize("make", [_short_body, _reset_body, _stalled_body])
def test_failed_error_body_read_keeps_the_text_read_so_far(make: Any) -> None:
    error = _download(make(403, b"denied for now"))
    assert isinstance(error, AuthenticationError), repr(error)
    assert str(error) == "download link rejected (expired or invalid)"
    assert "denied for " in error.body
    assert "now" not in error.body
    assert any("denied for " in m for m in error.messages)
    assert not any("now" in m for m in error.messages)


def test_a_stalled_error_body_is_bounded_by_the_idle_timeout() -> None:
    with serving(_stalled_body(403, b"slow")) as link_host, serving(lambda *a: None) as api:
        api.handler = export_api(f"{link_host.url}/dl")
        with client_for(api.url) as client:
            elapsed, error = timed(lambda: client.lists.download("L1", io.BytesIO()))
    assert isinstance(error, AuthenticationError), repr(error)
    assert elapsed <= TIMEOUT * 4, elapsed


def _compressed(wire: bytes, status: int = 403) -> Any:
    def handler(
        srv: RawServer, conn: socket.socket, m: str, p: str, h: dict[str, str], rest: bytes
    ) -> None:
        conn.sendall(_head(status, len(wire), "Content-Encoding: gzip\r\n") + wire)

    return handler


def _gzip_with_corrupt_tail(text: bytes) -> bytes:
    compressor = zlib.compressobj(wbits=31)
    good = compressor.compress(text) + compressor.flush(zlib.Z_SYNC_FLUSH)
    return good + b"\xff\xfe\xfd garbage that is not deflate data \xfc" * 4


def test_corrupt_compressed_error_body_keeps_the_status_error_and_the_text_decoded_so_far() -> None:
    error = _download(_compressed(_gzip_with_corrupt_tail(b"word " * 50 + b"denied")))
    assert isinstance(error, AuthenticationError), repr(error)
    assert error.http_status == 403
    assert "word word" in error.body
    assert "denied" not in error.body  # the final partial token is dropped (D22)


def test_corrupt_compressed_error_body_with_nothing_decoded_may_be_blank_but_is_status_mapped() -> (
    None
):
    error = _download(_compressed(b"plain text, not gzip at all"))
    assert isinstance(error, AuthenticationError), repr(error)
    assert error.http_status == 403


# -- a 2xx download keeps its transport errors ----------------------------------------------------


def test_a_2xx_download_cut_short_is_still_a_transport_error() -> None:
    def cut(
        srv: RawServer, conn: socket.socket, m: str, p: str, h: dict[str, str], rest: bytes
    ) -> None:
        conn.sendall(_head(200, 5000) + b"a,b\n")

    error = _download(cut)
    assert isinstance(error, ConnectionError | TimeoutError), repr(error)


def test_a_2xx_download_reset_mid_body_is_still_a_transport_error() -> None:
    def reset(
        srv: RawServer, conn: socket.socket, m: str, p: str, h: dict[str, str], rest: bytes
    ) -> None:
        conn.sendall(_head(200, 5000) + b"a,b\n")
        _reset(conn)

    error = _download(reset)
    assert isinstance(error, ConnectionError | TimeoutError), repr(error)


# -- D22 deny limb: a failed error-body read never exposes a signature prefix ----------------------

SIG = "abcd1234efgh"
# cut right after the first six signature chars
ECHO = b"SignatureDoesNotMatch <SignatureProvided>abcd12"
FULL = b"SignatureDoesNotMatch <SignatureProvided>abcd1234efgh tail</SignatureProvided></Error>"


def _no_prefix_leaks(error: BaseException | None) -> None:
    assert isinstance(error, ApiError), repr(error)
    texts = [error.body, *error.messages, str(error)]
    for n in range(4, len(SIG) + 1):
        for t in texts:
            assert SIG[:n] not in t, (SIG[:n], t)


def _download_sig(link_handler: Any) -> BaseException | None:
    with serving(link_handler) as link_host, serving(lambda *a: None) as api:
        api.handler = export_api(f"{link_host.url}/dl?X-Amz-Signature={SIG}")
        with client_for(api.url) as client:
            _, error = timed(lambda: client.lists.download("L1", io.BytesIO()))
    return error


@pytest.mark.parametrize("status", [500, 403])
@pytest.mark.parametrize("make", [_short_body, _reset_body, _stalled_body])
def test_a_cut_error_body_never_exposes_a_signature_prefix(status: int, make: Any) -> None:
    _no_prefix_leaks(_download_sig(make(status, ECHO)))


def _deflate_raw(data: bytes) -> bytes:
    c = zlib.compressobj(wbits=-15)
    return c.compress(data) + c.flush(zlib.Z_SYNC_FLUSH)


def _gzip_sync(data: bytes) -> bytes:
    c = zlib.compressobj(wbits=31)
    return c.compress(data) + c.flush(zlib.Z_SYNC_FLUSH)


def _encoded(wire: bytes, status: int, encoding: str) -> Any:
    def handler(
        srv: RawServer, conn: socket.socket, m: str, p: str, h: dict[str, str], rest: bytes
    ) -> None:
        conn.sendall(_head(status, len(wire), f"Content-Encoding: {encoding}\r\n") + wire)

    return handler


GARBAGE = b"\xff\xfe\xfd garbage that is not deflate data \xfc" * 4


@pytest.mark.parametrize("status", [500, 403])
def test_corrupt_gzip_cut_inside_the_signature_exposes_no_prefix(status: int) -> None:
    wire = _gzip_sync(ECHO) + GARBAGE
    _no_prefix_leaks(_download_sig(_encoded(wire, status, "gzip")))


@pytest.mark.parametrize("status", [500, 403])
def test_corrupt_raw_deflate_cut_inside_the_signature_exposes_no_prefix(status: int) -> None:
    wire = _deflate_raw(ECHO) + GARBAGE
    _no_prefix_leaks(_download_sig(_encoded(wire, status, "deflate")))


@pytest.mark.parametrize("status", [500, 403])
def test_complete_transport_of_a_gzip_stream_without_its_end_marker_exposes_no_prefix(
    status: int,
) -> None:
    """Whole transport (a correct Content-Length), gzip stream cut mid-signature."""
    _no_prefix_leaks(_download_sig(_encoded(_gzip_sync(ECHO), status, "gzip")))


@pytest.mark.parametrize("status", [500, 403])
def test_gzip_stream_reset_before_eof_exposes_no_prefix(status: int) -> None:
    wire = _gzip_sync(FULL)

    def handler(
        srv: RawServer, conn: socket.socket, m: str, p: str, h: dict[str, str], rest: bytes
    ) -> None:
        zc = zlib.compressobj(wbits=31)
        part = zc.compress(ECHO) + zc.flush(zlib.Z_SYNC_FLUSH)
        conn.sendall(_head(status, len(wire) + 100, "Content-Encoding: gzip\r\n") + part)
        _reset(conn)

    _no_prefix_leaks(_download_sig(handler))


def test_a_reset_body_with_no_separator_is_kept_as_is() -> None:
    error = _download(_reset_body(500, b"Forbidden"))
    assert isinstance(error, ServerError), repr(error)
    assert error.body == "Forbidden"
    assert "Forbidden" in str(error)


def test_a_link_host_error_body_that_echoes_the_api_key_is_redacted() -> None:
    from test_lists_transfer import KEY

    def handler(
        srv: RawServer, conn: socket.socket, m: str, p: str, h: dict[str, str], rest: bytes
    ) -> None:
        body = f"upstream said {KEY} is bad".encode()
        conn.sendall(_head(500, len(body)) + body)

    error = _download(handler)
    assert isinstance(error, ServerError), repr(error)
    assert KEY not in str(error)
    assert KEY not in error.body
    assert not any(KEY in m for m in error.messages)
    assert "[REDACTED]" in error.body
