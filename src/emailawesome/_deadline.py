"""Per-attempt whole-call deadline, enforced at the socket layer through httpcore's public
``network_backend`` extension point.

``deadline()`` stores an absolute monotonic deadline in a ``ContextVar`` (httpx sync runs on the
caller's thread). Every connect, TLS handshake step, read and write of the pooled client then uses
``min(given timeout, remaining)`` and raises a timeout once nothing remains, never EOF. With no
deadline set (uploads, downloads) nothing changes and the usual idle timeouts apply.

Known limit: DNS resolution (``getaddrinfo``) cannot be interrupted synchronously, so a stalled
resolver is not bounded by the deadline.
"""

from __future__ import annotations

import base64
import contextlib
import contextvars
import dataclasses
import ipaddress
import ssl
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Iterator, Sequence
from typing import Any

import httpcore
import httpx

from .errors import ConfigurationError

_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "emailawesome_deadline", default=None
)


@contextlib.contextmanager
def deadline(seconds: float | None) -> Iterator[None]:
    """Bound everything done inside the block to ``seconds`` in total (None: no deadline)."""
    if seconds is None:
        yield
        return
    token = _DEADLINE.set(time.monotonic() + seconds)
    try:
        yield
    finally:
        _DEADLINE.reset(token)


def _bound(timeout: float | None, expired: type[Exception]) -> float | None:
    limit = _DEADLINE.get()
    if limit is None:
        return timeout
    remaining = limit - time.monotonic()
    if remaining <= 0:
        raise expired()
    return remaining if timeout is None else min(timeout, remaining)


class _Stream(httpcore.NetworkStream):
    def __init__(self, inner: httpcore.NetworkStream) -> None:
        self._inner = inner

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self._inner.read(max_bytes, _bound(timeout, httpcore.ReadTimeout))

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._inner.write(buffer, _bound(timeout, httpcore.WriteTimeout))

    def close(self) -> None:
        self._inner.close()

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        inner = self._inner.start_tls(
            ssl_context, server_hostname, _bound(timeout, httpcore.ConnectTimeout)
        )
        return _Stream(inner)

    def get_extra_info(self, info: str) -> Any:
        return self._inner.get_extra_info(info)


class DeadlineBackend(httpcore.NetworkBackend):
    def __init__(self) -> None:
        self._inner = httpcore.SyncBackend()

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.NetworkStream:
        return _Stream(
            self._inner.connect_tcp(
                host,
                port,
                _bound(timeout, httpcore.ConnectTimeout),
                local_address,
                socket_options,
            )
        )

    def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: Any = None
    ) -> httpcore.NetworkStream:
        return _Stream(
            self._inner.connect_unix_socket(
                path, _bound(timeout, httpcore.ConnectTimeout), socket_options
            )
        )

    def sleep(self, seconds: float) -> None:
        self._inner.sleep(seconds)


_EXCEPTIONS: list[tuple[type[Exception], type[httpx.TransportError]]] = [
    (httpcore.PoolTimeout, httpx.PoolTimeout),
    (httpcore.ConnectTimeout, httpx.ConnectTimeout),
    (httpcore.ReadTimeout, httpx.ReadTimeout),
    (httpcore.WriteTimeout, httpx.WriteTimeout),
    (httpcore.UnsupportedProtocol, httpx.UnsupportedProtocol),
    (httpcore.ProtocolError, httpx.ProtocolError),
    (httpcore.ConnectError, httpx.ConnectError),
    (httpcore.ReadError, httpx.ReadError),
    (httpcore.WriteError, httpx.WriteError),
    (httpcore.NetworkError, httpx.NetworkError),
    (httpcore.ProxyError, httpx.ProxyError),
]


@contextlib.contextmanager
def _mapped() -> Iterator[None]:
    try:
        yield
    except Exception as exc:
        for source, target in _EXCEPTIONS:
            if isinstance(exc, source):
                raise target(str(exc)) from None
        raise


class _ResponseStream(httpx.SyncByteStream):
    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __iter__(self) -> Iterator[bytes]:
        with _mapped():
            yield from self._inner

    def close(self) -> None:
        if hasattr(self._inner, "close"):
            self._inner.close()


_PROXY_KEYS = ("http", "https", "all")


@dataclasses.dataclass(frozen=True)
class _ProxyTarget:
    url: str
    auth: tuple[bytes, bytes] | None
    secrets: tuple[str, ...]


def _parse_proxy(key: str, value: str) -> _ProxyTarget:
    """Validate one proxy variable. Errors name the variable, never the value (credentials)."""
    name = f"{key} proxy environment variable"
    text = value.strip()
    if text.lower().startswith("socks"):
        raise ConfigurationError(
            f"A SOCKS proxy is configured in the {name}; SOCKS proxies are not supported "
            "(use an HTTP proxy or unset the variable)"
        )
    try:
        parts = urllib.parse.urlsplit(text if "://" in text else f"http://{text}")
        host = parts.hostname
        port = parts.port
    except ValueError:
        raise ConfigurationError(f"The {name} is not a valid proxy URL") from None
    if parts.scheme not in ("http", "https") or not host:
        raise ConfigurationError(f"The {name} is not a valid http(s) proxy URL")
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc = f"{netloc}:{port}"
    auth: tuple[bytes, bytes] | None = None
    secrets: list[str] = []
    if parts.username is not None:
        user = urllib.parse.unquote(parts.username)
        password = urllib.parse.unquote(parts.password or "")
        auth = (user.encode(), password.encode())
        token = base64.b64encode(f"{user}:{password}".encode()).decode()
        secrets = [user, password, token, parts.username, parts.password or ""]
    return _ProxyTarget(f"{parts.scheme}://{netloc}", auth, tuple(x for x in secrets if x))


def _ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return None


def _no_proxy_matches(entries: Sequence[str], scheme: str, host: str, port: int) -> bool:
    """NO_PROXY matching. ``*`` matches everything. An IP literal entry matches only that address
    (IPv6 compared as parsed addresses), and no name entry matches an IP host. Any other bare name
    matches that exact host or a host ending in ``.`` plus the name (case-insensitive, a trailing
    dot ignored); ``.name`` matches the name and its subdomains. ``host:port`` entries match only
    that port, and a ``scheme://`` prefix limits the entry to that scheme."""
    host = host.lower().rstrip(".")
    host_ip = _ip(host)
    for raw in entries:
        entry = raw.strip().lower()
        if "://" in entry:
            entry_scheme, _, entry = entry.partition("://")
            if entry_scheme != scheme:
                continue
            entry = entry.split("/", 1)[0]
        if not entry:
            continue
        if entry == "*":
            return True
        entry_port: int | None = None
        name = entry
        if entry.startswith("["):
            name, _, rest = entry[1:].partition("]")
            if rest.startswith(":") and rest[1:].isdigit():
                entry_port = int(rest[1:])
        elif entry.count(":") == 1:
            name, _, digits = entry.partition(":")
            if digits.isdigit():
                entry_port = int(digits)
            else:
                name = entry
        if entry_port is not None and entry_port != port:
            continue
        name_ip = _ip(name)
        if name_ip is not None:
            matched = host_ip == name_ip
        elif host_ip is not None:
            matched = False  # a domain entry never matches an IP literal host
        else:
            name = name.rstrip(".")
            if name.startswith("."):
                matched = host.endswith(name) or host == name[1:]
            else:
                matched = host == name or host.endswith("." + name)
        if matched:
            return True
    return False


class DeadlineTransport(httpx.BaseTransport):
    """A pooled HTTP/1.1 transport whose sockets honour :func:`deadline`.

    Honours ``http_proxy``, ``https_proxy``, ``all_proxy`` and ``no_proxy`` (upper or lower case),
    read once at construction through ``urllib.request.getproxies``: ``http`` targets go to the
    proxy in absolute form, ``https`` targets through ``CONNECT``. The proxy hop uses the same
    deadline backend. A SOCKS or malformed proxy value raises :class:`ConfigurationError`; proxy
    variables for other schemes are ignored. ``secrets`` lists the proxy credentials for redaction.
    """

    def __init__(self) -> None:
        environment = urllib.request.getproxies()
        self._targets = {
            key: _parse_proxy(key, environment[key]) for key in _PROXY_KEYS if environment.get(key)
        }
        self._no_proxy = [x for x in (environment.get("no") or "").split(",") if x.strip()]
        self.secrets: list[str] = [x for t in self._targets.values() for x in t.secrets]
        self._ssl_context = httpx.create_ssl_context()
        self._backend = DeadlineBackend()
        self._lock = threading.Lock()
        self._closed = False
        self._proxy_pools: dict[str, httpcore.ConnectionPool] = {}
        self._pool = self._direct_pool()

    def _direct_pool(self) -> httpcore.ConnectionPool:
        return httpcore.ConnectionPool(
            ssl_context=self._ssl_context,
            max_connections=100,
            max_keepalive_connections=20,
            keepalive_expiry=5.0,
            network_backend=self._backend,
        )

    def _pool_for(self, url: httpx.URL) -> httpcore.ConnectionPool:
        target = self._targets.get(url.scheme) or self._targets.get("all")
        port = url.port or (443 if url.scheme == "https" else 80)
        if target is not None and _no_proxy_matches(self._no_proxy, url.scheme, url.host, port):
            target = None
        with self._lock:
            if self._closed:
                raise RuntimeError("The transport is closed")
            if target is None:
                return self._pool
            pool = self._proxy_pools.get(target.url)
            if pool is None:
                pool = self._proxy_pools[target.url] = httpcore.HTTPProxy(
                    proxy_url=target.url,
                    proxy_auth=target.auth,
                    ssl_context=self._ssl_context,
                    max_connections=100,
                    max_keepalive_connections=20,
                    keepalive_expiry=5.0,
                    network_backend=self._backend,
                )
            return pool

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        assert isinstance(request.stream, httpx.SyncByteStream)
        core_request = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        with _mapped():
            core = self._pool_for(request.url).handle_request(core_request)
        return httpx.Response(
            status_code=core.status,
            headers=core.headers,
            stream=_ResponseStream(core.stream),
            extensions=core.extensions,
        )

    def close(self) -> None:
        with self._lock:
            self._closed = True
            pools = list(self._proxy_pools.values())
        self._pool.close()
        for pool in pools:
            pool.close()
