"""Transport: one request with retries and error mapping.

Never logs or retains the request, headers, bodies, query strings or the API key. Mapped
errors are raised ``from None`` so no cause carrying the request is chained.
"""

from __future__ import annotations

import logging
import zlib
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import Any

import httpx

from ._deadline import deadline
from ._retry import RETRYABLE_STATUSES, backoff_delay
from .errors import (
    TRUNCATED_EXTENSION,
    ConfigurationError,
    ConnectionError,
    EmailAwesomeError,
    TimeoutError,
    error_from_response,
    parse_retry_after,
)

logger = logging.getLogger("emailawesome")


Attempt = Callable[[], "tuple[httpx.Response, Any]"]


def _run(
    attempt_fn: Attempt,
    method: str,
    *,
    path: str,
    safe: bool,
    max_retries: int,
    sleep: Callable[[float], None],
    random: Callable[[], float],
    now: Callable[[], float],
    api_key: str,
    secrets: Sequence[str],
    client: httpx.Client,
) -> tuple[httpx.Response, Any]:
    """Run ``attempt_fn`` with retries (only when ``safe``); return its 2xx result."""
    log_path = path.split("?", 1)[0]
    retries = max_retries if safe else 0
    attempt = 0
    while True:
        attempt += 1
        retry_after: int | None = None
        failure: EmailAwesomeError | None = None
        response: httpx.Response | None = None
        payload: Any = None
        try:
            response, payload = attempt_fn()
        except httpx.RequestError as exc:
            logger.debug("%s %s failed (network), attempt %d", method, log_path, attempt)
            if isinstance(exc, httpx.TimeoutException):
                failure = TimeoutError("The request timed out", outcome_unknown=not safe)
            else:
                failure = ConnectionError("The connection failed", outcome_unknown=not safe)
        except RuntimeError:
            if not client.is_closed:
                raise
            failure = ConfigurationError("The client is closed")
        # Everything below runs outside any except block: no httpx exception or Request is
        # reachable through __cause__ / __context__ of what is raised.
        if response is not None:
            logger.debug("%s %s -> %d, attempt %d", method, log_path, response.status_code, attempt)
            if response.is_success:
                return response, payload
            failure = error_from_response(
                response, api_key, now, secrets=secrets, outcome_unknown=not safe
            )
            if response.status_code not in RETRYABLE_STATUSES:
                raise failure from None
            retry_after = parse_retry_after(response.headers.get("retry-after"), now)
        if failure is None:  # pragma: no cover - unreachable
            raise ConnectionError("The connection failed")
        if isinstance(failure, ConfigurationError) or attempt > retries:
            raise failure from None
        sleep(backoff_delay(attempt - 1, retry_after, random))


def send(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    path: str,
    safe: bool,
    max_retries: int,
    sleep: Callable[[float], None],
    random: Callable[[], float],
    now: Callable[[], float],
    api_key: str,
    headers: Mapping[str, str],
    json: Any = None,
    params: Mapping[str, Any] | None = None,
    content: Any = None,
    secrets: Sequence[str] = (),
    timeout: float | None = None,
) -> httpx.Response:
    """Send the request, retrying only when ``safe``; return the 2xx response.

    ``timeout`` (seconds, all four phases) overrides the client default for this request. Calls
    without a streamed request body also get that value as a whole-call deadline, per attempt:
    connect, send, status line, headers and body together must finish within it.
    """
    per_call: Any = httpx.USE_CLIENT_DEFAULT if timeout is None else timeout

    whole_call = timeout if timeout is not None else client.timeout.read
    # Uploads (``content``) keep the idle behaviour; every other call has a whole-call deadline.
    deadline_s = whole_call if content is None else None

    def attempt_fn() -> tuple[httpx.Response, Any]:
        with deadline(deadline_s):
            response = client.request(
                method,
                url,
                headers=headers,
                json=json,
                params=params,
                content=content,
                timeout=per_call,
            )
        return response, None

    response, _ = _run(
        attempt_fn,
        method,
        path=path,
        safe=safe,
        max_retries=max_retries,
        sleep=sleep,
        random=random,
        now=now,
        api_key=api_key,
        secrets=secrets,
        client=client,
    )
    return response


def open_stream(
    client: httpx.Client,
    url: str,
    *,
    path: str,
    max_retries: int,
    sleep: Callable[[float], None],
    random: Callable[[], float],
    now: Callable[[], float],
    headers: Mapping[str, str],
    api_key: str = "",
    secrets: Sequence[str] = (),
) -> tuple[httpx.Response, Iterator[bytes]]:
    """GET ``url`` as a stream; return the open 2xx response and its body iterator.

    The first body chunk is already fetched (it is the iterator's first item), so retries on
    connection errors, timeouts and 429/502/503/504 apply only until the first body byte arrives.
    Non-2xx responses are read, closed and mapped like any API error (no redirect is followed).
    The caller must close the returned response.
    """

    def attempt_fn() -> tuple[httpx.Response, Any]:
        response = client.send(client.build_request("GET", url, headers=headers), stream=True)
        try:
            if not response.is_success:
                capped = _read_capped(response)
                response.close()
                return capped, None
            chunks = response.iter_bytes()
            first = b""
            for chunk in chunks:
                if chunk:
                    first = chunk
                    break
            return response, _prepend(first, chunks)
        except BaseException:
            response.close()
            raise

    response, payload = _run(
        attempt_fn,
        "GET",
        path=path,
        safe=True,
        max_retries=max_retries,
        sleep=sleep,
        random=random,
        now=now,
        api_key=api_key,
        secrets=secrets,
        client=client,
    )
    return response, payload


_MAX_ERROR_BODY_BYTES = 65_536


def _read_capped(response: httpx.Response) -> httpx.Response:
    """Read at most 64 KiB of raw body and decode it with a bounded output (64 KiB).

    The read has no overall deadline of its own: the client timeout applies between chunks (an
    idle timeout), so a server that keeps sending slowly can hold it for longer than ``timeout``.
    """
    raw = bytearray()
    interrupted = False
    try:
        for chunk in response.iter_raw():
            raw += chunk
            if len(raw) > _MAX_ERROR_BODY_BYTES:
                break
    except httpx.RequestError:
        # A reset, a short body or an idle timeout while reading the error body: the status is
        # real, so keep the text read so far (the caller maps the status, never a transport error).
        interrupted = True
    truncated = interrupted or len(raw) > _MAX_ERROR_BODY_BYTES
    capped = bytes(raw[:_MAX_ERROR_BODY_BYTES])
    data = capped
    encoding = response.headers.get("content-encoding", "").strip().lower()
    if encoding in ("gzip", "x-gzip", "deflate"):
        try:
            data, inflated_truncated = _inflate_capped(capped, 32 + zlib.MAX_WBITS)
        except zlib.error:
            try:
                data, inflated_truncated = _inflate_capped(capped, -zlib.MAX_WBITS)
            except zlib.error:
                data, inflated_truncated = b"", True
        truncated = truncated or inflated_truncated
    return httpx.Response(
        response.status_code,
        headers=_plain_headers(response),
        content=data,
        request=response.request,
        extensions={TRUNCATED_EXTENSION: truncated},
    )


def _inflate_capped(data: bytes, wbits: int) -> tuple[bytes, bool]:
    """Inflate ``data`` to at most 64 KiB; flag truncation when more output remains.

    This is the single truncation rule for every content encoding: the output hit the cap and
    input is still unconsumed or more output is available. A body that inflates to exactly the
    cap is complete and not flagged.
    """
    gzip_members = data[:2] == b"\x1f\x8b" and wbits >= 16
    out = bytearray()
    rest = data
    first = True
    while True:
        inflater = zlib.decompressobj(wbits)
        try:
            out += inflater.decompress(rest, _MAX_ERROR_BODY_BYTES - len(out))
        except zlib.error:
            if first:
                salvaged, salvage_truncated = _salvage(wbits, rest)
                if not salvaged:
                    raise
                # Corrupt data or trailer: keep the text decoded so far, flagged truncated.
                return salvaged, salvage_truncated
            return bytes(out), True  # undecodable trailing member: keep what decoded, truncated
        first = False
        if len(out) >= _MAX_ERROR_BODY_BYTES and (
            inflater.unconsumed_tail or inflater.decompress(b"", 1)
        ):
            return bytes(out), True
        if not inflater.eof:
            return bytes(out), True  # the stream ended before its end marker
        rest = inflater.unused_data
        if not rest:
            return bytes(out), False
        if not gzip_members:
            return bytes(out), True  # trailing bytes after a member-less stream
        if len(out) >= _MAX_ERROR_BODY_BYTES:
            return bytes(out), True


def _salvage(wbits: int, data: bytes) -> tuple[bytes, bool]:
    """Decode ``data`` a byte at a time up to the first corrupt byte: (text so far, truncated)."""
    inflater = zlib.decompressobj(wbits)
    out = bytearray()
    try:
        for i in range(len(data)):
            out += inflater.decompress(data[i : i + 1], _MAX_ERROR_BODY_BYTES - len(out))
            if inflater.eof or len(out) >= _MAX_ERROR_BODY_BYTES:
                break
    except zlib.error:
        # Any decode error (data or trailer) means the read did not end cleanly.
        return bytes(out), True
    return bytes(out), not inflater.eof


def _plain_headers(response: httpx.Response) -> list[tuple[str, str]]:
    return [
        (k, v)
        for k, v in response.headers.multi_items()
        if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")
    ]


def _prepend(first: bytes, rest: Iterator[bytes]) -> Iterator[bytes]:
    if first:
        yield first
    yield from rest
