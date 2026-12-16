"""The SDK honours proxy environment variables.

A local plain-HTTP forward proxy records what it receives. The API host is localhost:9 (nothing
listens), so a call can succeed only by going through the proxy.

* ``HTTP_PROXY`` / ``HTTPS_PROXY`` are used (absolute-form request, ``CONNECT host:443``);
* ``NO_PROXY`` bypasses the proxy;
* the export call, upload and download go through it too;
* the whole-call deadline still applies through the proxy;
* a SOCKS proxy variable is not silently ignored: construction raises ``ConfigurationError``.
"""

from __future__ import annotations

import base64
import io
import json
import pathlib
import socket
import threading
import time
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from typing import Any

import pytest

from emailawesome import ConfigurationError, EmailAwesome, TimeoutError

TIMEOUT = 0.3
KEY = "test-key-0123456789"
FAKE_HOST = "api.example.test"
# The SDK allows plain http only for localhost; nothing listens on port 9, so only a proxy answers.
API_HTTP = "http://localhost:9"
PROXY_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)

pytestmark = pytest.mark.timeout(30)

Answer = Callable[["Proxy", socket.socket, str, dict[str, str], bytes], None]


class Proxy:
    """A one-request-per-connection forward proxy that answers via ``answer`` and records."""

    def __init__(self, answer: Answer) -> None:
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(16)
        self._listener.settimeout(0.1)
        self.port: int = self._listener.getsockname()[1]
        self.answer = answer
        self.stop = threading.Event()
        self.lines: list[str] = []
        self.headers: list[dict[str, str]] = []
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _accept(self) -> None:
        while not self.stop.is_set():
            try:
                conn, _ = self._listener.accept()
            except OSError:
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
            headers = {
                k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:])
            }
            need = int(headers.get("content-length") or 0) - len(rest)
            while need > 0:
                piece = conn.recv(need)
                if not piece:
                    break
                rest += piece
                need -= len(piece)
            self.lines.append(lines[0])
            self.headers.append(headers)
            self.answer(self, conn, lines[0], headers, rest)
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
def proxying(answer: Answer) -> Iterator[Proxy]:
    proxy = Proxy(answer)
    try:
        yield proxy
    finally:
        proxy.close()


def reply(conn: socket.socket, status: int, body: bytes, ctype: str = "application/json") -> None:
    conn.sendall(
        f"HTTP/1.1 {status} X\r\nContent-Type: {ctype}\r\nConnection: close\r\n"
        f"Content-Length: {len(body)}\r\n\r\n".encode()
        + body
    )


@pytest.fixture(autouse=True)
def clean_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in PROXY_VARS:
        monkeypatch.delenv(name, raising=False)


def client_for(url: str, **kwargs: Any) -> EmailAwesome:
    return EmailAwesome(api_key=KEY, base_url=url, timeout=TIMEOUT, max_retries=0, **kwargs)


def timed(call: Callable[[], Any]) -> tuple[float, BaseException | None]:
    start = time.monotonic()
    try:
        call()
    except BaseException as error:  # noqa: BLE001 - the test inspects it
        return time.monotonic() - start, error
    return time.monotonic() - start, None


def ok_status(
    proxy: Proxy, conn: socket.socket, line: str, headers: dict[str, str], body: bytes
) -> None:
    reply(conn, 200, json.dumps({"status": "ok"}).encode())


# --- (a) HTTP_PROXY ---------------------------------------------------------------------------


def test_http_proxy_carries_a_non_streamed_call_in_absolute_form(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with proxying(ok_status) as proxy:
        monkeypatch.setenv("HTTP_PROXY", proxy.url)
        with client_for(API_HTTP) as client:
            _, error = timed(client.account.status)
    assert error is None, repr(error)
    assert len(proxy.lines) == 1
    assert proxy.lines[0].startswith("GET http://localhost:9/"), proxy.lines


# --- (b) HTTPS_PROXY --------------------------------------------------------------------------


def test_https_proxy_receives_connect_for_host_443(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(
        proxy: Proxy, conn: socket.socket, line: str, headers: dict[str, str], body: bytes
    ) -> None:
        reply(conn, 502, b"bad gateway", "text/plain")

    with proxying(refuse) as proxy:
        monkeypatch.setenv("HTTPS_PROXY", proxy.url)
        with client_for(f"https://{FAKE_HOST}") as client:
            _, error = timed(client.account.status)
    assert error is not None
    assert proxy.lines == [f"CONNECT {FAKE_HOST}:443 HTTP/1.1"], proxy.lines


# --- (c) NO_PROXY -----------------------------------------------------------------------------


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1"])
def test_no_proxy_bypasses_the_proxy_for_a_listed_host(
    monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    def direct(srv: Proxy, conn: socket.socket, *rest: Any) -> None:
        reply(conn, 200, json.dumps({"status": "direct"}).encode())

    with proxying(ok_status) as proxy, proxying(direct) as origin:
        monkeypatch.setenv("HTTP_PROXY", proxy.url)
        monkeypatch.setenv("NO_PROXY", host)
        with client_for(f"http://{host}:{origin.port}") as client:
            _, error = timed(client.account.status)
    assert error is None, repr(error)
    assert proxy.lines == [], "a NO_PROXY host went through the proxy"
    assert len(origin.lines) == 1


# --- (d) upload and download ------------------------------------------------------------------


def test_export_download_goes_through_the_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    link = "http://localhost:9/dl.csv?sig=abc"

    def answer(
        proxy: Proxy, conn: socket.socket, line: str, headers: dict[str, str], body: bytes
    ) -> None:
        if "/export" in line:
            reply(conn, 201, json.dumps({"id": "e1", "download_link": link}).encode())
        else:
            reply(conn, 200, b"email,status\n", "text/csv")

    with proxying(answer) as proxy:
        monkeypatch.setenv("HTTP_PROXY", proxy.url)
        sink = io.BytesIO()
        with client_for(API_HTTP) as client:
            _, error = timed(lambda: client.lists.download("L1", sink))
    assert error is None, repr(error)
    assert sink.getvalue() == b"email,status\n"
    assert any(ln.startswith("POST http://localhost:9/api/") for ln in proxy.lines), proxy.lines
    assert any(ln.startswith("GET http://localhost:9/dl.csv") for ln in proxy.lines), proxy.lines


def test_upload_goes_through_the_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    created = {"id": "L1", "name": "x.csv", "status": "PENDING"}

    def answer(
        proxy: Proxy, conn: socket.socket, line: str, headers: dict[str, str], body: bytes
    ) -> None:
        reply(conn, 201, json.dumps(created).encode())

    with proxying(answer) as proxy:
        monkeypatch.setenv("HTTP_PROXY", proxy.url)
        with client_for(API_HTTP) as client:
            _, error = timed(lambda: client.lists.upload(io.BytesIO(b"a@example.com\n")))
    assert not isinstance(error, TimeoutError), repr(error)
    assert len(proxy.lines) == 1, proxy.lines
    assert proxy.lines[0].startswith("POST http://localhost:9/api/validations/lists_bulk"), (
        proxy.lines
    )


# --- (e) the whole-call deadline applies through the proxy ------------------------------------


def test_whole_call_deadline_applies_through_a_proxy_that_trickles_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def trickle(
        proxy: Proxy, conn: socket.socket, line: str, headers: dict[str, str], body: bytes
    ) -> None:
        head = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}"
        for i in range(len(head)):
            time.sleep(0.1)
            conn.sendall(head[i : i + 1])

    with proxying(trickle) as proxy:
        monkeypatch.setenv("HTTP_PROXY", proxy.url)
        with client_for(API_HTTP) as client:
            elapsed, error = timed(client.account.status)
    assert isinstance(error, TimeoutError), repr(error)
    assert TIMEOUT * 0.8 <= elapsed <= TIMEOUT * 2.0, elapsed


# --- (f) SOCKS is rejected, never silently ignored --------------------------------------------


@pytest.mark.parametrize("name", ["ALL_PROXY", "HTTPS_PROXY", "HTTP_PROXY"])
def test_a_socks_proxy_variable_raises_configuration_error_at_construction(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(name, "socks5://127.0.0.1:1080")
    with pytest.raises(ConfigurationError, match="(?i)socks"):
        client_for(f"https://{FAKE_HOST}")


# --- owner round 2: SOCKS scope, NO_PROXY ports, credentials ----------------------------------


def direct_origin(srv: Proxy, conn: socket.socket, *rest: Any) -> None:
    reply(conn, 200, json.dumps({"status": "direct"}).encode())


@pytest.mark.parametrize(
    "name", ["socks_proxy", "SOCKS_PROXY", "ftp_proxy", "FTP_PROXY", "no_proxy"]
)
def test_a_socks_value_in_a_variable_other_than_http_https_all_proxy_is_not_rejected(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    with proxying(direct_origin) as origin:
        monkeypatch.setenv(name, "socks5://h:1080")
        with client_for(f"http://localhost:{origin.port}") as client:
            _, error = timed(client.account.status)
    assert error is None, repr(error)
    assert len(origin.lines) == 1


@pytest.mark.parametrize("value", ["socks5://h:1080", "h:1080"])
def test_a_socks_entry_returned_by_getproxies_under_another_key_is_not_rejected(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {"socks": value})
    with (
        proxying(direct_origin) as origin,
        client_for(f"http://localhost:{origin.port}") as client,
    ):
        _, error = timed(client.account.status)
    assert error is None, repr(error)
    assert len(origin.lines) == 1


def test_readme_documents_the_socks_scope_as_http_https_and_all_proxy() -> None:
    readme = (pathlib.Path(__file__).resolve().parents[2] / "README.md").read_text("utf-8")
    section = readme.split("### Proxies", 1)[1].split("\n## ", 1)[0].split("\n### ", 1)[0]
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "SOCKS"):
        assert name in section, name


@pytest.mark.parametrize(
    "entry", ["localhost:{port}", "localhost:{port},other.test", "*", ".localhost"]
)
def test_no_proxy_entries_matching_the_origin_go_direct(
    monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    with proxying(ok_status) as proxy, proxying(direct_origin) as origin:
        monkeypatch.setenv("HTTP_PROXY", proxy.url)
        monkeypatch.setenv("NO_PROXY", entry.format(port=origin.port))
        with client_for(f"http://localhost:{origin.port}") as client:
            _, error = timed(client.account.status)
    assert error is None, repr(error)
    assert proxy.lines == [], "a NO_PROXY match went through the proxy"
    assert len(origin.lines) == 1


def test_no_proxy_suffix_entry_bypasses_the_proxy_for_an_https_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(srv: Proxy, conn: socket.socket, *rest: Any) -> None:
        reply(conn, 502, b"bad gateway", "text/plain")

    with proxying(refuse) as proxy:
        monkeypatch.setenv("HTTPS_PROXY", proxy.url)
        monkeypatch.setenv("NO_PROXY", ".example.test")
        with client_for(f"https://{FAKE_HOST}") as client:
            _, error = timed(client.account.status)
    assert error is not None  # the direct connection to the fake host fails
    assert proxy.lines == [], "a NO_PROXY suffix match went through the proxy"


def test_no_proxy_host_port_entry_does_not_match_a_different_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with proxying(ok_status) as proxy:
        monkeypatch.setenv("HTTP_PROXY", proxy.url)
        monkeypatch.setenv("NO_PROXY", "localhost:8080")
        with client_for(API_HTTP) as client:  # port 9, not 8080
            _, error = timed(client.account.status)
    assert error is None, repr(error)
    assert len(proxy.lines) == 1 and proxy.lines[0].startswith("GET http://localhost:9/")


CREDS_USER = "svc-user"
CREDS_PASSWORD = "p@ss w0rd"


def creds_url(proxy: Proxy) -> str:
    return f"http://{CREDS_USER}:p%40ss%20w0rd@127.0.0.1:{proxy.port}"


def test_proxy_credentials_in_the_url_are_sent_as_basic_proxy_authorization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with proxying(ok_status) as proxy:
        monkeypatch.setenv("HTTP_PROXY", creds_url(proxy))
        with client_for(API_HTTP) as client:
            _, error = timed(client.account.status)
    assert error is None, repr(error)
    token = base64.b64encode(f"{CREDS_USER}:{CREDS_PASSWORD}".encode()).decode()
    assert proxy.headers[0].get("proxy-authorization") == f"Basic {token}", proxy.headers


def leaked(error: BaseException, proxy: Proxy) -> list[str]:
    token = base64.b64encode(f"{CREDS_USER}:{CREDS_PASSWORD}".encode()).decode()
    text = " ".join(
        [str(error), repr(error), repr(vars(error)), repr(error.__cause__), repr(error.__context__)]
    )
    return [x for x in (CREDS_USER, CREDS_PASSWORD, "p%40ss", token) if x in text]


def test_proxy_credentials_do_not_appear_in_the_error_when_the_proxy_echoes_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def echo(
        proxy: Proxy, conn: socket.socket, line: str, headers: dict[str, str], body: bytes
    ) -> None:
        reply(conn, 502, json.dumps({"echo": headers.get("proxy-authorization", "")}).encode())

    with proxying(echo) as proxy:
        monkeypatch.setenv("HTTP_PROXY", creds_url(proxy))
        with client_for(API_HTTP) as client:
            _, error = timed(client.account.status)
    assert error is not None
    assert leaked(error, proxy) == [], f"credentials leaked into {error!r}"


def test_proxy_credentials_do_not_appear_in_the_error_when_connect_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(
        proxy: Proxy, conn: socket.socket, line: str, headers: dict[str, str], body: bytes
    ) -> None:
        reply(conn, 407, b"proxy authentication required", "text/plain")

    with proxying(refuse) as proxy:
        monkeypatch.setenv("HTTPS_PROXY", creds_url(proxy))
        with client_for(f"https://{FAKE_HOST}") as client:
            _, error = timed(client.account.status)
    assert error is not None
    assert proxy.lines == [f"CONNECT {FAKE_HOST}:443 HTTP/1.1"], proxy.lines
    assert leaked(error, proxy) == [], f"credentials leaked into {error!r}"


# --- owner round 3: NO_PROXY domain boundaries and scheme-qualified entries --------------------


def connect_refused(srv: Proxy, conn: socket.socket, *rest: Any) -> None:
    reply(conn, 502, b"bad gateway", "text/plain")


def connect_lines_for(monkeypatch: pytest.MonkeyPatch, no_proxy: str, host: str) -> list[str]:
    """Proxy request lines seen by a call to ``https://<host>`` with NO_PROXY=<no_proxy>."""
    with proxying(connect_refused) as proxy:
        monkeypatch.setenv("HTTPS_PROXY", proxy.url)
        monkeypatch.setenv("NO_PROXY", no_proxy)
        with client_for(f"https://{host}") as client:
            _, error = timed(client.account.status)
        assert error is not None  # a refused CONNECT or an unreachable direct host
    return proxy.lines


@pytest.mark.parametrize(
    ("entry", "host"),
    [
        ("awesome.com", "api.emailawesome.com"),
        ("example.test", "badexample.test"),
        ("0.0.1", "10.0.0.1"),
        ("10.0.0", "10.0.0.1"),
        ("10.0.0.1", "110.0.0.1"),
    ],
)
def test_no_proxy_entry_does_not_match_a_name_that_merely_ends_with_it(
    monkeypatch: pytest.MonkeyPatch, entry: str, host: str
) -> None:
    assert connect_lines_for(monkeypatch, entry, host) == [f"CONNECT {host}:443 HTTP/1.1"]


@pytest.mark.parametrize(
    ("entry", "host"),
    [
        ("example.test", "api.example.test"),
        ("example.test", "example.test"),
        (".example.test", "api.example.test"),
        ("10.0.0.1", "10.0.0.1"),
    ],
)
def test_no_proxy_entry_matches_the_exact_host_or_a_dot_separated_subdomain(
    monkeypatch: pytest.MonkeyPatch, entry: str, host: str
) -> None:
    assert connect_lines_for(monkeypatch, entry, host) == []


def test_https_scheme_entry_bypasses_the_proxy_for_https_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert connect_lines_for(monkeypatch, f"https://{FAKE_HOST}", FAKE_HOST) == []


def test_https_scheme_entry_does_not_bypass_the_proxy_for_http_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with proxying(ok_status) as proxy:
        monkeypatch.setenv("HTTP_PROXY", proxy.url)
        monkeypatch.setenv("NO_PROXY", "https://localhost")
        with client_for(API_HTTP) as client:
            _, error = timed(client.account.status)
    assert error is None, repr(error)
    assert len(proxy.lines) == 1 and proxy.lines[0].startswith("GET http://localhost:9/")


def test_http_scheme_entry_does_not_bypass_the_proxy_for_https_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lines = connect_lines_for(monkeypatch, f"http://{FAKE_HOST}", FAKE_HOST)
    assert lines == [f"CONNECT {FAKE_HOST}:443 HTTP/1.1"]


def test_http_scheme_entry_bypasses_the_proxy_for_http_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with proxying(ok_status) as proxy, proxying(direct_origin) as origin:
        monkeypatch.setenv("HTTP_PROXY", proxy.url)
        monkeypatch.setenv("NO_PROXY", "http://localhost")
        with client_for(f"http://localhost:{origin.port}") as client:
            _, error = timed(client.account.status)
    assert error is None, repr(error)
    assert proxy.lines == [] and len(origin.lines) == 1


@pytest.mark.parametrize(
    ("entries", "host", "port", "bypassed"),
    [
        (["[::1]"], "::1", 443, True),
        (["::1"], "::1", 443, True),
        (["[::1]:8443"], "::1", 8443, True),
        (["[::1]:8443"], "::1", 443, False),
        (["[0:0:0:0:0:0:0:1]"], "::1", 443, True),
        (["[2001:db8::1]"], "2001:db8:0:0:0:0:0:1", 443, True),
        (["[2001:db8::1]"], "2001:db8::2", 443, False),
        (["localhost"], "::1", 443, False),
        ([".example.test"], "::1", 443, False),
    ],
)
def test_no_proxy_ipv6_entries_match_by_parsed_address(
    entries: list[str], host: str, port: int, bypassed: bool
) -> None:
    from emailawesome._deadline import _no_proxy_matches

    assert _no_proxy_matches(entries, "https", host, port) is bypassed
