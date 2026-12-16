"""``client.lists``: upload a list, read it, mint an export link and download the export."""

from __future__ import annotations

import contextlib
import io
import os
import secrets
import stat
import uuid
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, cast
from urllib.parse import quote, unquote, unquote_plus, urlsplit

import httpx

from . import _http
from ._body import json_object, malformed
from ._types import (
    BillingDebitTransaction,
    EmailMetrics,
    ListExport,
    ValidationEmailMetrics,
    ValidationList,
    ValidationListDetails,
    WireTypeError,
    build_or_none,
    freeze,
    integral_in_range,
    strict,
)
from .errors import ApiError, BadRequestError, ConnectionError, TimeoutError

if TYPE_CHECKING:
    from .client import EmailAwesome

_LISTS = "/api/validations/lists"
_UPLOAD = "/api/validations/lists_bulk"
_CHUNK = 64 * 1024
_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1
_DEFAULT_FILENAME = "upload.csv"


def _count(value: Any) -> int | None:
    """A count: absent/null is None; an integral number (``10.0`` is 10) in signed 64-bit range."""
    if value is None:
        return None
    number = integral_in_range(value, _INT64_MIN, _INT64_MAX)
    if number is None:
        raise WireTypeError
    return number


def _text(raw: dict[str, Any], key: str) -> str | None:
    return strict(raw.get(key), str)


def _object(value: Any) -> dict[str, Any]:
    """A present object, or empty when absent or null; any other type is malformed."""
    return strict(value, dict) or {}


def _to_list(raw: dict[str, Any]) -> ValidationList:
    return ValidationList(
        id=_text(raw, "id"),
        name=_text(raw, "name"),
        status=_text(raw, "status"),
        total_emails=_count(raw.get("total_emails")),
        creation_date=_text(raw, "creation_date"),
        last_modification_date=_text(raw, "last_modification_date"),
        raw=freeze(raw),
    )


def _to_details(raw: dict[str, Any]) -> ValidationListDetails:
    metrics = _object(raw.get("email_metrics"))
    validation = _object(raw.get("validation_email_metrics"))
    debit = strict(raw.get("billing_debit_transaction"), dict)
    return ValidationListDetails(
        id=_text(raw, "id"),
        name=_text(raw, "name"),
        status=_text(raw, "status"),
        progress=strict(raw.get("progress"), int, float),
        email_metrics=EmailMetrics(
            valid_emails=_count(metrics.get("valid_emails")),
            invalid_emails=_count(metrics.get("invalid_emails")),
            unknown_emails=_count(metrics.get("unknown_emails")),
            catch_all_emails=_count(metrics.get("catch_all_emails")),
            pending_emails=_count(metrics.get("pending_emails")),
        ),
        validation_email_metrics=ValidationEmailMetrics(
            pending=_count(validation.get("pending")),
            completed=_count(validation.get("completed")),
            failed=_count(validation.get("failed")),
            in_progress=_count(validation.get("in_progress")),
            total=_count(validation.get("total")),
        ),
        billing_debit_transaction=(
            BillingDebitTransaction(id=_text(debit, "id"), credits=_text(debit, "credits"))
            if debit is not None
            else None
        ),
        creation_date=_text(raw, "creation_date"),
        last_modification_date=_text(raw, "last_modification_date"),
        raw=freeze(raw),
    )


def _to_export(raw: dict[str, Any]) -> ListExport:
    return ListExport(
        id=_text(raw, "id"), download_link=_text(raw, "download_link"), raw=freeze(raw)
    )


def _quote_param(value: str) -> str:
    return value.replace('"', "%22").replace("\r", "%0D").replace("\n", "%0A")


def _read_piece(source: Any) -> bytes | memoryview:
    """One read of a binary file object; text or a non-blocking None is a local bad request."""
    piece = source.read(_CHUNK)
    if piece is None:
        raise BadRequestError(
            "Invalid file: a blocking binary file object is required", http_status=400
        )
    if isinstance(piece, str):
        raise BadRequestError("Invalid file: a binary file object is required", http_status=400)
    return cast("bytes | memoryview", piece)


def _file_chunks(source: Any, first: Any = None) -> Iterator[bytes | memoryview]:
    """Yield the source in <= 64 KiB pieces without ever holding more than one."""
    if isinstance(source, bytes | bytearray | memoryview):
        view = memoryview(source).cast("B")  # a view of the caller's bytes: no copy
        for start in range(0, len(view), _CHUNK):
            yield view[start : start + _CHUNK]
        return
    piece = first if first is not None else _read_piece(source)
    while piece:
        yield piece
        piece = _read_piece(source)


def _multipart(
    boundary: str, filename: str, source: Any, contact_list_id: str | None, first: Any = None
) -> Iterator[bytes | memoryview]:
    delim = f"--{boundary}\r\n".encode()
    if contact_list_id is not None:
        yield delim
        yield b'Content-Disposition: form-data; name="contact_list_id"\r\n\r\n'
        yield contact_list_id.encode("utf-8")
        yield b"\r\n"
    yield delim
    yield (
        f'Content-Disposition: form-data; name="file"; filename="{_quote_param(filename)}"\r\n'
        "Content-Type: text/csv\r\n\r\n"
    ).encode()
    yield from _file_chunks(source, first)
    yield f"\r\n--{boundary}--\r\n".encode()


class Lists:
    def __init__(self, client: EmailAwesome) -> None:
        self._client = client

    def upload(
        self,
        file: str | os.PathLike[str] | bytes | bytearray | memoryview | IO[bytes],
        contact_list_id: str | None = None,
        *,
        filename: str | None = None,
    ) -> ValidationList:
        """Upload a CSV as a new list, streamed as multipart (never buffered in memory).

        ``file`` is a path, a binary file object (not closed), or bytes-like (``bytes``,
        ``bytearray`` or ``memoryview``). The file name is
        ``filename`` when given, else the path's basename, else ``upload.csv``. Never retried: on
        a timeout, network failure or 5xx the error has ``outcome_unknown`` set to true.
        """
        if isinstance(contact_list_id, str) and (
            "\r" in contact_list_id or "\n" in contact_list_id
        ):
            raise BadRequestError("Invalid contact list id", http_status=400)
        if isinstance(file, io.TextIOBase):
            raise BadRequestError("Invalid file: a binary file object is required", http_status=400)
        boundary = uuid.uuid4().hex
        headers = {"content-type": f"multipart/form-data; boundary={boundary}"}
        opened: IO[bytes] | None = None
        source: Any = file
        name = filename if filename is not None else _DEFAULT_FILENAME
        if isinstance(file, str | os.PathLike):
            opened = open(file, "rb")  # noqa: SIM115 - closed in the finally below
            source = opened
            if filename is None:
                name = os.path.basename(os.fspath(file))
        try:
            first = None
            if not isinstance(source, bytes | bytearray | memoryview):
                first = _read_piece(source)  # rejects text and non-blocking files before sending
            response = self._client._request(
                "POST",
                f"{_UPLOAD}?include_emails=false",
                safe=False,
                headers=headers,
                content=_multipart(boundary, name, source, contact_list_id, first),
            )
        finally:
            if opened is not None:
                opened.close()
        raw = json_object(response)
        result = build_or_none(_to_list, raw) if raw is not None else None
        if result is None:
            raise malformed(response)
        return result

    def get(self, list_id: str) -> ValidationListDetails:
        """Fetch a list with its progress and metrics. Retried as a safe operation."""
        response = self._client._request("GET", f"{_LISTS}/{_segment(list_id)}", safe=True)
        raw = json_object(response)
        details = build_or_none(_to_details, raw) if raw is not None else None
        if details is None:
            raise malformed(response)
        return details

    def export_link(self, list_id: str, statuses: Iterable[str] | None = None) -> ListExport:
        """Create a signed download link, optionally limited to some email statuses.

        Creates no list and no charge, so it is retried as a safe operation.
        """
        return self._export(list_id, statuses)[0]

    def _export(self, list_id: str, statuses: Iterable[str] | None) -> tuple[ListExport, int]:
        params = [("status", s) for s in statuses] if statuses is not None else []
        response = self._client._request(
            "POST",
            f"{_LISTS}/{_segment(list_id)}/export",
            safe=True,
            params=params or None,  # type: ignore[arg-type]
        )
        raw = json_object(response)
        export = build_or_none(_to_export, raw) if raw is not None else None
        if export is None:
            raise malformed(response)
        return export, response.status_code

    def download(
        self,
        list_id: str,
        destination: str | os.PathLike[str] | IO[bytes],
        statuses: Iterable[str] | None = None,
    ) -> None:
        """Export a list and stream the file to ``destination`` (a path or a binary file object).

        The link is fetched without any credential or cookie and redirects are never followed
        (a 3xx raises ``ApiError``). It is retried only until the first body byte arrives; a
        mid-stream failure raises ``ConnectionError`` or ``TimeoutError`` and is not retried.
        A path destination is written to a temporary ``.ea-<random>.tmp`` file in the same
        directory and renamed over the destination, so a failed download leaves an existing file
        intact. A symlink or hard-link destination is replaced by a regular file (the link target
        is left untouched), and a crash can leave a ``.ea-*.tmp`` file behind. Local filesystem
        errors propagate natively. A caller's file object is never closed.
        """
        export, status = self._export(list_id, statuses)
        link = export.download_link
        if not isinstance(link, str) or not link:
            raise ApiError("Malformed response body from the API", http_status=status)
        if not _allowed_link(link):
            raise ApiError("The download link must use https", http_status=status)
        client = self._client
        # A throwaway client: no cookie jar and no API key header are shared with the link host.
        with httpx.Client(timeout=client._timeout, follow_redirects=False) as plain:
            try:
                response, chunks = _http.open_stream(
                    plain,
                    link,
                    path="export-download",
                    max_retries=client._max_retries,
                    sleep=client._sleep,
                    random=client._random,
                    now=client._now,
                    headers={"user-agent": _user_agent()},
                    api_key=client._api_key,
                    secrets=[*_query_secrets(link), *client._proxy_secrets],
                )
            except ApiError as rejected:
                if rejected.http_status in (401, 403):
                    rejected.args = (_LINK_REJECTED,)
                raise
            try:
                failure = _write_stream(chunks, destination)
            finally:
                response.close()
        if failure is not None:
            raise failure


_LINK_REJECTED = "download link rejected (expired or invalid)"
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _allowed_link(link: str) -> bool:
    try:
        parts = urlsplit(link)
        host = (parts.hostname or "").lower()
    except ValueError:
        return False
    scheme = parts.scheme.lower()
    return (scheme == "https" and bool(host)) or (scheme == "http" and host in _LOOPBACK_HOSTS)


def _query_secrets(link: str) -> list[str]:
    """Every query value of the link in five forms (signed-URL credentials).

    Any non-empty value is a candidate, not only known signing parameters. The redactor
    then skips forms shorter than 4 characters, so every query value of 4 or more characters
    (even a harmless one such as ``host``) is redacted wherever it appears in an error from the
    link host. This over-redacts on purpose: unknown hosts name their credential parameters
    differently, and a leaked signature costs far more than an extra ``[REDACTED]``.
    """
    values: list[str] = []
    query = urlsplit(link).query
    for pair in query.split("&"):
        _, sep, raw = pair.partition("=")
        if not sep or not raw:
            continue
        decoded = unquote(raw)
        values.extend(
            (
                raw,
                decoded,
                unquote_plus(raw),
                decoded.replace("+", " "),
                quote(decoded, safe="-_.!~*'()"),
            )
        )
    return values


def _user_agent() -> str:
    from .client import USER_AGENT

    return USER_AGENT


def _segment(list_id: str) -> str:
    if list_id in ("", ".", ".."):
        raise BadRequestError("Invalid list id", http_status=400)
    return quote(list_id, safe="")


def _write_stream(
    chunks: Iterator[bytes], destination: str | os.PathLike[str] | IO[bytes]
) -> ConnectionError | TimeoutError | None:
    """Copy ``chunks`` to ``destination``; return a network failure (raised by the caller)."""
    if isinstance(destination, str | os.PathLike):
        return _write_atomic(chunks, os.fspath(destination))
    return _copy(chunks, destination)


def _copy(chunks: Iterator[bytes], sink: IO[bytes]) -> ConnectionError | TimeoutError | None:
    try:
        for chunk in chunks:
            sink.write(chunk)
    except httpx.TimeoutException:
        return TimeoutError("The request timed out")
    except httpx.RequestError:
        return ConnectionError("The connection failed")
    return None


def _default_umask(directory: str) -> int:
    """The process umask without ever changing it (``os.umask`` is process-global)."""
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("Umask:"):
                return int(line.split()[1], 8)
    except (OSError, ValueError, IndexError):
        pass
    probe = os.path.join(directory, f".ea-{secrets.token_hex(8)}.probe")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    probe_fd = os.open(probe, flags, 0o666)
    try:
        mode = stat.S_IMODE(os.fstat(probe_fd).st_mode)
    finally:
        os.close(probe_fd)
        with contextlib.suppress(OSError):
            os.unlink(probe)
    return 0o666 & ~mode


def _final_mode(destination: str, directory: str) -> int:
    """The replaced regular file's mode, else the platform default for a new file."""
    try:
        info = os.lstat(destination)
    except FileNotFoundError:
        info = None
    if info is not None and stat.S_ISREG(info.st_mode):
        return stat.S_IMODE(info.st_mode) & 0o777
    return 0o666 & ~_default_umask(directory)


def _write_atomic(
    chunks: Iterator[bytes], destination: str
) -> ConnectionError | TimeoutError | None:
    """Write to ``.ea-<random>.tmp`` beside ``destination`` and rename it over the destination.

    Local filesystem errors propagate natively; the temp file is removed on any failure.
    """
    directory = os.path.dirname(destination) or "."
    temp = os.path.join(directory, f".ea-{secrets.token_hex(8)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(temp, flags, 0o600)
    try:
        try:
            sink = open(fd, "wb")  # noqa: SIM115 - closed below
        except BaseException:
            os.close(fd)
            raise
        try:
            failure = _copy(chunks, sink)
            if failure is None and hasattr(os, "fchmod"):
                os.fchmod(fd, _final_mode(destination, directory))
        except BaseException as error:
            try:
                sink.close()
            except Exception as close_error:
                error.add_note(f"closing the download file also failed: {close_error!r}")
            raise
        sink.close()
        if failure is None:
            os.replace(temp, destination)
            return None
    except BaseException as error:
        _remove_temp(temp, error)
        raise
    _remove_temp(temp, failure)
    return failure


def _remove_temp(temp: str, error: BaseException) -> None:
    """Delete the temp file; a cleanup failure is attached to ``error``, never replaces it."""
    try:
        os.unlink(temp)
    except FileNotFoundError:
        pass
    except OSError as cleanup_error:
        error.add_note(f"removing the temporary download file also failed: {cleanup_error!r}")
