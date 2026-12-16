"""The interface in ``src/emailawesome/lists.py`` must implement, as ``client.lists``.

Pinned API (mirrors the Node and Java SDKs):

* ``upload(file, contact_list_id=None, *, filename=None) -> ValidationList``
  ``file`` is a path (``str`` / ``os.PathLike``), a binary file object (``read(n)``) or ``bytes``.
  The filename is the path's basename; for bytes and file objects it is ``filename`` or the
  default ``upload.csv``. POST /api/validations/lists_bulk?include_emails=false as streamed
  multipart/form-data: part ``file`` (+ part ``contact_list_id`` when given), never
  ``with_headers``; never retried (5xx, timeout and connection errors carry
  ``outcome_unknown=True``). The caller's file object is not closed.
* ``get(list_id) -> ValidationListDetails`` (safe, retried).
* ``export_link(list_id, statuses=None) -> ListExport`` (POST, safe, retried): one repeated
  ``status`` query parameter per status.
* ``download(list_id, destination, statuses=None) -> None``: ``destination`` is a path or a
  writable binary file object. Calls ``export_link``, then streams a GET of ``download_link``
  carrying no x-api-key / authorization / cookie. The link GET is retried as safe until bytes
  arrive; a 3xx is an ``ApiError`` with that status and is not followed; a mid-stream failure
  raises the SDK ``ConnectionError`` and is not retried. A file the SDK created is removed on
  failure; a pre-existing file is not deleted; the caller's file object is not closed.
* ``ValidationList``: id, name, status, total_emails, creation_date, last_modification_date, raw.
  ``ValidationListDetails``: id, name, status, progress, email_metrics (valid_emails,
  invalid_emails, unknown_emails, catch_all_emails, pending_emails), validation_email_metrics
  (pending, completed, failed, in_progress), billing_debit_transaction (id, credits: str, or
  None), creation_date, last_modification_date, raw. ``ListExport``: id, download_link, raw.

Servers are real in-process HTTP servers (see ``_lists_server``) so streaming, redirects and
truncated bodies are the real thing. Every upload test checks the SHA-256 of the received
``file`` part.
"""

from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import re
import sys
import threading
import time
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from _lists_server import (
    Seen,
    StubServer,
    closed_port_url,
    drop,
    hang,
    reply_bytes,
    reply_json,
    reply_redirect,
    seq,
    stream_data,
)
from _thaw import thaw

from emailawesome import (
    ApiError,
    AuthenticationError,
    DuplicateListUploadError,
    EmailAwesome,
    NotFoundError,
    RateLimitedError,
    ServerError,
)
from emailawesome import ConnectionError as SdkConnectionError
from emailawesome import TimeoutError as SdkTimeoutError

KEY = "ea_live_SECRET_0123456789"
API = "https://api.emailawesome.com"
CSV = b"email\njane@example.com\njohn@example.com\n"
LIST_WIRE = {
    "id": "l-1",
    "name": "emails.csv",
    "status": "PENDING",
    "total_emails": 3,
    "creation_date": "2026-11-01T10:00:00Z",
    "last_modification_date": "2026-11-01T10:00:01Z",
    "brand_new_field": {"a": 1},
}
DETAILS_WIRE = {
    "id": "l-1",
    "name": "emails.csv",
    "status": "COMPLETE",
    "progress": 100,
    "email_metrics": {
        "valid_emails": 5,
        "invalid_emails": 2,
        "unknown_emails": 1,
        "catch_all_emails": 3,
        "pending_emails": 0,
    },
    "validation_email_metrics": {"pending": 0, "completed": 11, "failed": 0, "in_progress": 0},
    "billing_debit_transaction": {"id": "tx-9", "credits": "11.00"},
    "creation_date": "2026-11-01T10:00:00Z",
    "last_modification_date": "2026-11-01T10:05:00Z",
    "brand_new_field": {"a": 1},
}
EXPORT_WIRE = {"id": "e-1", "download_link": "https://files.example.com/e-1.csv?sig=abc"}
# 700 KiB: many 64 KiB reads, so a short or reused buffer would show up in the hash.
DATA = b"".join(f"user{i}@example.com,VALID\n".encode() for i in range(30_000))


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMAIL_AWESOME_API_KEY", raising=False)


@pytest.fixture
def api() -> Iterator[StubServer]:
    server = StubServer()
    yield server
    server.close()


@pytest.fixture
def link() -> Iterator[StubServer]:
    server = StubServer()
    yield server
    server.close()


@pytest.fixture
def elsewhere() -> Iterator[StubServer]:
    server = StubServer()
    yield server
    server.close()


def make(
    server: StubServer | None = None, delays: list[float] | None = None, **kwargs: Any
) -> EmailAwesome:
    sink = delays if delays is not None else []
    return EmailAwesome(
        api_key=KEY,
        base_url=server.url if server is not None else API,
        _sleep=sink.append,
        _random=lambda: 0.0,
        **kwargs,
    )


def export_reply(link_url: str) -> Any:
    return reply_json(201, {"id": "e-1", "download_link": link_url})


# --- upload ------------------------------------------------------------------------------------


def assert_upload(
    server: StubServer, filename: str, data: bytes, contact_list_id: str | None = None
) -> Seen:
    assert len(server.seen) == 1
    req = server.seen[0]
    assert req.error is None
    assert req.method == "POST"
    assert req.path == "/api/validations/lists_bulk"
    assert Counter(req.query)[("include_emails", "false")] == 1
    assert "with_headers" not in {k for k, _ in req.query}
    assert re.match(r"^multipart/form-data; boundary=\S+", req.headers["content-type"])
    assert req.headers["x-api-key"] == KEY
    names = [p.name for p in req.parts or []]
    assert "with_headers" not in names
    assert names.count("file") == 1
    assert names.count("contact_list_id") == (0 if contact_list_id is None else 1)
    (file_part,) = req.part_named("file")
    assert file_part.filename == filename
    assert file_part.length == len(data)
    assert file_part.sha256 == sha(data)
    if file_part.data is not None:
        assert file_part.data == data
    if contact_list_id is not None:
        (contact,) = req.part_named("contact_list_id")
        assert contact.data == contact_list_id.encode()
    for part in req.part_named("include_emails"):
        assert part.data == b"false"
    return req


def assert_list(out: Any) -> None:
    assert out.id == "l-1"
    assert out.name == "emails.csv"
    assert out.status == "PENDING"
    assert out.total_emails == 3
    assert out.creation_date == "2026-11-01T10:00:00Z"
    assert out.last_modification_date == "2026-11-01T10:00:01Z"
    assert thaw(out.raw) == LIST_WIRE


@pytest.mark.parametrize("kind", ["str_path", "pathlike", "file_object", "bytesio", "bytes"])
def test_upload_sends_multipart_file_from_every_source(
    kind: str, api: StubServer, tmp_path: Path
) -> None:
    api.behavior = reply_json(201, LIST_WIRE)
    path = tmp_path / "emails.csv"
    path.write_bytes(DATA)
    opened = open(path, "rb")  # noqa: SIM115 - closed by the test, the SDK must not close it
    sources: dict[str, tuple[Any, dict[str, Any], str]] = {
        "str_path": (str(path), {}, "emails.csv"),
        "pathlike": (path, {}, "emails.csv"),
        "file_object": (opened, {"filename": "given.csv"}, "given.csv"),
        "bytesio": (io.BytesIO(DATA), {"filename": "given.csv"}, "given.csv"),
        "bytes": (DATA, {"filename": "given.csv"}, "given.csv"),
    }
    source, kwargs, expected_name = sources[kind]
    try:
        with make(api) as client:
            out = client.lists.upload(source, **kwargs)
        assert_upload(api, expected_name, DATA)
        assert_list(out)
        if kind in ("file_object", "bytesio"):
            assert not source.closed
    finally:
        opened.close()


def test_upload_sends_contact_list_id_as_a_part(api: StubServer) -> None:
    api.behavior = reply_json(201, LIST_WIRE)
    with make(api) as client:
        client.lists.upload(CSV, "c-42", filename="a.csv")
    assert_upload(api, "a.csv", CSV, "c-42")


def test_upload_contact_list_id_is_also_accepted_as_keyword(
    api: StubServer, tmp_path: Path
) -> None:
    api.behavior = reply_json(201, LIST_WIRE)
    path = tmp_path / "emails.csv"
    path.write_bytes(CSV)
    with make(api) as client:
        client.lists.upload(path, contact_list_id="c-7")
    assert_upload(api, "emails.csv", CSV, "c-7")


@pytest.mark.parametrize("kind", ["bytes", "bytesio"])
def test_upload_defaults_filename_to_upload_csv_for_non_path_sources(
    kind: str, api: StubServer
) -> None:
    api.behavior = reply_json(201, LIST_WIRE)
    source: Any = CSV if kind == "bytes" else io.BytesIO(CSV)
    with make(api) as client:
        client.lists.upload(source)
    assert_upload(api, "upload.csv", CSV)


class ShortReads(io.RawIOBase):
    """A binary file object that returns short, irregular reads (like a pipe)."""

    def __init__(self, total: int) -> None:
        self._data = bytes((i * 7 + i // 251) % 256 for i in range(total))
        self._pos = 0
        self._sizes = [1, 7, 4096, 513, 65537, 3]
        self._i = 0

    @property
    def data(self) -> bytes:
        return self._data

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        size = min(self._sizes[self._i % len(self._sizes)], len(buffer))
        self._i += 1
        chunk = self._data[self._pos : self._pos + size]
        buffer[: len(chunk)] = chunk
        self._pos += len(chunk)
        return len(chunk)


def test_upload_preserves_content_of_a_short_read_file_object(api: StubServer) -> None:
    api.behavior = reply_json(201, LIST_WIRE)
    source = ShortReads(3 * 1024 * 1024)
    with make(api) as client:
        client.lists.upload(source, filename="short.csv")
    assert_upload(api, "short.csv", source.data)


@pytest.mark.skipif(sys.platform != "linux", reason="relies on Linux FIFO short-read semantics")
@pytest.mark.timeout(120)
def test_upload_preserves_content_from_a_fifo_under_backpressure(
    api: StubServer, tmp_path: Path
) -> None:
    api.pause = 0.5  # the server stops reading, so the client socket is backpressured
    api.behavior = reply_json(201, LIST_WIRE)
    fifo = tmp_path / "source.fifo"
    os.mkfifo(fifo)
    chunk, count = 1024, 8 * 1024
    pieces = [(f"chunk-{i:08d}|" * (chunk // 15 + 1)).encode()[:chunk] for i in range(count)]
    expected = b"".join(pieces)
    done = threading.Event()
    problems: list[BaseException] = []

    def produce() -> None:
        fd = -1
        try:
            while fd < 0 and not done.is_set():  # no reader yet: ENXIO; never block forever
                try:
                    fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
                except OSError as exc:
                    if exc.errno != errno.ENXIO:
                        raise
                    time.sleep(0.01)
            if fd < 0:
                return
            os.set_blocking(fd, True)
            for i, piece in enumerate(pieces):
                os.write(fd, piece)
                if i % 4 == 0:
                    time.sleep(0)
        except BrokenPipeError:
            pass
        except BaseException as exc:  # noqa: BLE001 - surfaced by the test below
            problems.append(exc)
        finally:
            if fd >= 0:
                os.close(fd)

    producer = threading.Thread(target=produce, daemon=True)
    producer.start()
    try:
        with make(api, timeout=60.0) as client:
            out = client.lists.upload(fifo, filename="f.csv")
    finally:
        done.set()
        producer.join(timeout=30)
    assert not problems
    assert out.id == "l-1"
    assert_upload(api, "f.csv", expected)


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_upload_5xx_is_one_request_with_outcome_unknown(status: int, api: StubServer) -> None:
    api.behavior = seq(reply_json(status, {"message": "down"}), reply_json(201, LIST_WIRE))
    delays: list[float] = []
    with make(api, delays) as client, pytest.raises(ServerError) as info:
        client.lists.upload(CSV, filename="a.csv")
    assert type(info.value) is ServerError
    assert info.value.outcome_unknown is True
    assert len(api.seen) == 1
    assert_upload_content(api.seen[0], CSV)
    assert delays == []


def assert_upload_content(req: Seen, data: bytes) -> None:
    (file_part,) = req.part_named("file")
    assert file_part.sha256 == sha(data)


def test_upload_429_is_never_retried(api: StubServer) -> None:
    api.behavior = seq(reply_json(429, {"message": "slow"}), reply_json(201, LIST_WIRE))
    delays: list[float] = []
    with make(api, delays) as client, pytest.raises(RateLimitedError):
        client.lists.upload(CSV, filename="a.csv")
    assert len(api.seen) == 1
    assert delays == []


def test_upload_connection_error_is_one_request_with_outcome_unknown(api: StubServer) -> None:
    api.behavior = seq(drop, reply_json(201, LIST_WIRE))
    delays: list[float] = []
    with make(api, delays) as client, pytest.raises(SdkConnectionError) as info:
        client.lists.upload(CSV, filename="a.csv")
    assert type(info.value) is SdkConnectionError
    assert info.value.outcome_unknown is True
    assert len(api.seen) == 1
    assert_upload_content(api.seen[0], CSV)
    assert delays == []


def test_upload_connection_refused_has_outcome_unknown() -> None:
    client = EmailAwesome(api_key=KEY, base_url=closed_port_url(), _sleep=lambda s: None)
    with client, pytest.raises(SdkConnectionError) as info:
        client.lists.upload(CSV, filename="a.csv")
    assert type(info.value) is SdkConnectionError
    assert info.value.outcome_unknown is True


def test_upload_timeout_is_one_request_with_outcome_unknown(api: StubServer) -> None:
    api.behavior = hang
    delays: list[float] = []
    with make(api, delays, timeout=0.3) as client, pytest.raises(SdkTimeoutError) as info:
        client.lists.upload(CSV, filename="a.csv")
    assert type(info.value) is SdkTimeoutError
    assert info.value.outcome_unknown is True
    assert len(api.seen) == 1
    assert delays == []


def test_upload_409_maps_to_duplicate_with_the_earlier_list(api: StubServer) -> None:
    body = {
        "errors": [
            {
                "code": "duplicate_list_upload",
                "message": "Duplicate",
                "id": "l-earlier",
                "name": "old.csv",
                "creation_date": "2026-10-30T09:00:00Z",
            }
        ]
    }
    api.behavior = seq(reply_json(409, body), reply_json(201, LIST_WIRE))
    with make(api) as client, pytest.raises(DuplicateListUploadError) as info:
        client.lists.upload(CSV, filename="a.csv")
    err = info.value
    assert type(err) is DuplicateListUploadError
    assert err.http_status == 409
    assert err.codes == ["duplicate_list_upload"]
    assert err.earlier_list is not None
    assert err.earlier_list.id == "l-earlier"
    assert err.earlier_list.name == "old.csv"
    assert err.earlier_list.creation_date == "2026-10-30T09:00:00Z"
    assert len(api.seen) == 1


# --- get ---------------------------------------------------------------------------------------


def get_url(list_id: str = "l-1") -> str:
    return f"{API}/api/validations/lists/{list_id}"


def test_get_returns_details_with_metrics_billing_raw_and_unknown_fields() -> None:
    wire = {**DETAILS_WIRE, "status": "SOMETHING_NEW"}
    with respx.mock() as router:
        route = router.get(get_url()).mock(return_value=httpx.Response(200, json=wire))
        with make() as client:
            out = client.lists.get("l-1")
        request = route.calls.last.request
    assert request.method == "GET"
    assert request.headers["x-api-key"] == KEY
    assert out.id == "l-1"
    assert out.name == "emails.csv"
    assert out.status == "SOMETHING_NEW"
    assert out.progress == 100
    assert out.email_metrics.valid_emails == 5
    assert out.email_metrics.invalid_emails == 2
    assert out.email_metrics.unknown_emails == 1
    assert out.email_metrics.catch_all_emails == 3
    assert out.email_metrics.pending_emails == 0
    assert out.validation_email_metrics.pending == 0
    assert out.validation_email_metrics.completed == 11
    assert out.validation_email_metrics.failed == 0
    assert out.validation_email_metrics.in_progress == 0
    assert out.billing_debit_transaction is not None
    assert out.billing_debit_transaction.id == "tx-9"
    assert out.billing_debit_transaction.credits == "11.00"
    assert out.creation_date == "2026-11-01T10:00:00Z"
    assert out.last_modification_date == "2026-11-01T10:05:00Z"
    assert thaw(out.raw) == wire
    assert out.raw["brand_new_field"] == {"a": 1}


@pytest.mark.parametrize("shape", ["null", "absent"])
def test_get_billing_debit_transaction_is_none_when_null_or_absent(shape: str) -> None:
    wire = dict(DETAILS_WIRE)
    if shape == "null":
        wire["billing_debit_transaction"] = None
    else:
        del wire["billing_debit_transaction"]
    with respx.mock() as router:
        router.get(get_url()).mock(return_value=httpx.Response(200, json=wire))
        with make() as client:
            out = client.lists.get("l-1")
    assert out.billing_debit_transaction is None


@pytest.mark.parametrize("status", [429, 502, 503, 504])
def test_get_is_retried_on_safe_statuses(status: int) -> None:
    delays: list[float] = []
    with respx.mock() as router:
        route = router.get(get_url()).mock(
            side_effect=[httpx.Response(status, json={}), httpx.Response(200, json=DETAILS_WIRE)]
        )
        with make(None, delays) as client:
            out = client.lists.get("l-1")
        assert route.call_count == 2
    assert out.id == "l-1"
    assert len(delays) == 1


def test_get_is_retried_on_a_connection_error() -> None:
    delays: list[float] = []
    with respx.mock() as router:
        route = router.get(get_url()).mock(
            side_effect=[httpx.ConnectError("boom"), httpx.Response(200, json=DETAILS_WIRE)]
        )
        with make(None, delays) as client:
            out = client.lists.get("l-1")
        assert route.call_count == 2
    assert out.id == "l-1"
    assert len(delays) == 1


def test_get_404_maps_to_not_found_and_is_not_retried() -> None:
    with respx.mock() as router:
        route = router.get(get_url()).mock(
            return_value=httpx.Response(404, json={"message": "no such list"})
        )
        with make() as client, pytest.raises(NotFoundError) as info:
            client.lists.get("l-1")
        assert route.call_count == 1
    assert type(info.value) is NotFoundError
    assert info.value.http_status == 404


# --- export_link -------------------------------------------------------------------------------


EXPORT_URL = f"{API}/api/validations/lists/l-1/export"


def test_export_link_sends_repeated_status_params_and_returns_the_export() -> None:
    with respx.mock() as router:
        route = router.post(EXPORT_URL).mock(return_value=httpx.Response(201, json=EXPORT_WIRE))
        with make() as client:
            out = client.lists.export_link("l-1", statuses=["VALID", "CATCH_ALL"])
        request = route.calls.last.request
    assert request.method == "POST"
    assert request.url.path == "/api/validations/lists/l-1/export"
    assert request.headers["x-api-key"] == KEY
    assert Counter(request.url.params.multi_items()) == Counter(
        [("status", "VALID"), ("status", "CATCH_ALL")]
    )
    assert out.id == "e-1"
    assert out.download_link == EXPORT_WIRE["download_link"]
    assert thaw(out.raw) == EXPORT_WIRE


@pytest.mark.parametrize("container", [tuple, set, frozenset, list])
def test_export_link_accepts_any_collection_of_statuses(container: type) -> None:
    with respx.mock() as router:
        route = router.post(EXPORT_URL).mock(return_value=httpx.Response(201, json=EXPORT_WIRE))
        with make() as client:
            client.lists.export_link("l-1", statuses=container(["VALID", "INVALID"]))
        request = route.calls.last.request
    assert Counter(request.url.params.multi_items()) == Counter(
        [("status", "VALID"), ("status", "INVALID")]
    )


@pytest.mark.parametrize("statuses", [None, []])
def test_export_link_sends_no_status_param_when_none_are_given(statuses: Any) -> None:
    with respx.mock() as router:
        route = router.post(EXPORT_URL).mock(return_value=httpx.Response(201, json=EXPORT_WIRE))
        with make() as client:
            client.lists.export_link("l-1", statuses=statuses)
        request = route.calls.last.request
    assert request.url.params.multi_items() == []


@pytest.mark.parametrize("status", [429, 502, 503, 504])
def test_export_link_is_retried_on_safe_statuses(status: int) -> None:
    delays: list[float] = []
    with respx.mock() as router:
        route = router.post(EXPORT_URL).mock(
            side_effect=[httpx.Response(status, json={}), httpx.Response(201, json=EXPORT_WIRE)]
        )
        with make(None, delays) as client:
            out = client.lists.export_link("l-1")
        assert route.call_count == 2
    assert out.id == "e-1"
    assert len(delays) == 1


def test_export_link_is_retried_on_a_connection_error() -> None:
    delays: list[float] = []
    with respx.mock() as router:
        route = router.post(EXPORT_URL).mock(
            side_effect=[httpx.ConnectError("boom"), httpx.Response(201, json=EXPORT_WIRE)]
        )
        with make(None, delays) as client:
            out = client.lists.export_link("l-1")
        assert route.call_count == 2
    assert out.id == "e-1"
    assert len(delays) == 1


def test_export_link_500_is_not_retried() -> None:
    with respx.mock() as router:
        route = router.post(EXPORT_URL).mock(
            side_effect=[httpx.Response(500, json={}), httpx.Response(201, json=EXPORT_WIRE)]
        )
        with make() as client, pytest.raises(ServerError) as info:
            client.lists.export_link("l-1")
        assert route.call_count == 1
    assert type(info.value) is ServerError
    assert info.value.outcome_unknown is False


# --- download ----------------------------------------------------------------------------------

LINK_TARGET = "/e-1.csv?sig=a%2Bb&exp=1"
FORBIDDEN_HEADERS = ("x-api-key", "authorization", "cookie", "proxy-authorization")


@pytest.mark.parametrize("kind", ["str_path", "pathlike"])
def test_download_streams_to_a_path_after_export_with_no_credentials_to_the_link_host(
    kind: str, api: StubServer, link: StubServer, tmp_path: Path
) -> None:
    api.behavior = export_reply(link.url + LINK_TARGET)
    link.behavior = reply_bytes(200, DATA)
    dest = tmp_path / "out.csv"
    with make(api) as client:
        result = client.lists.download(
            "l-1", str(dest) if kind == "str_path" else dest, statuses=["VALID"]
        )
    assert result is None
    assert sha(dest.read_bytes()) == sha(DATA)
    assert len(api.seen) == 1
    export = api.seen[0]
    assert export.method == "POST"
    assert export.path == "/api/validations/lists/l-1/export"
    assert export.query == [("status", "VALID")]
    assert export.headers["x-api-key"] == KEY
    assert len(link.seen) == 1
    got = link.seen[0]
    assert got.method == "GET"
    assert got.target == LINK_TARGET  # the signed link is used exactly as given
    assert export.seq < got.seq  # export first, then the link
    for name in FORBIDDEN_HEADERS:
        assert name not in got.headers
    assert KEY not in json.dumps(got.headers)


@pytest.mark.parametrize("kind", ["bytesio", "file"])
def test_download_streams_to_a_writable_binary_file_object_and_does_not_close_it(
    kind: str, api: StubServer, link: StubServer, tmp_path: Path
) -> None:
    api.behavior = export_reply(link.url + LINK_TARGET)
    link.behavior = reply_bytes(200, DATA)
    path = tmp_path / "obj.csv"
    sink: Any = io.BytesIO() if kind == "bytesio" else open(path, "wb")  # noqa: SIM115
    try:
        with make(api) as client:
            client.lists.download("l-1", sink)
        assert not sink.closed
        sink.flush()
        content = sink.getvalue() if kind == "bytesio" else path.read_bytes()
    finally:
        sink.close()
    assert sha(content) == sha(DATA)
    assert len(content) == len(DATA)


def test_download_sends_repeated_status_params_to_the_export(
    api: StubServer, link: StubServer, tmp_path: Path
) -> None:
    api.behavior = export_reply(link.url + "/e-1.csv")
    link.behavior = reply_bytes(200, CSV)
    with make(api) as client:
        client.lists.download("l-1", tmp_path / "o.csv", statuses=("VALID", "CATCH_ALL"))
    assert Counter(api.seen[0].query) == Counter([("status", "VALID"), ("status", "CATCH_ALL")])


def test_download_without_statuses_sends_no_status_param(
    api: StubServer, link: StubServer, tmp_path: Path
) -> None:
    api.behavior = export_reply(link.url + "/e-1.csv")
    link.behavior = reply_bytes(200, CSV)
    with make(api) as client:
        client.lists.download("l-1", tmp_path / "o.csv")
    assert api.seen[0].query == []


def test_download_retries_the_export_link_as_safe(
    api: StubServer, link: StubServer, tmp_path: Path
) -> None:
    api.behavior = seq(reply_json(503, {}), export_reply(link.url + "/e-1.csv"))
    link.behavior = reply_bytes(200, DATA)
    dest = tmp_path / "retried.csv"
    with make(api) as client:
        client.lists.download("l-1", dest)
    assert len(api.seen) == 2
    assert len(link.seen) == 1
    assert sha(dest.read_bytes()) == sha(DATA)


def test_download_export_404_is_not_found_and_the_link_host_is_not_contacted(
    api: StubServer, link: StubServer, tmp_path: Path
) -> None:
    api.behavior = reply_json(404, {"message": "no such list"})
    dest = tmp_path / "none.csv"
    with make(api) as client, pytest.raises(NotFoundError) as info:
        client.lists.download("l-1", dest)
    assert type(info.value) is NotFoundError
    assert link.seen == []
    assert not dest.exists()


def test_download_retries_the_link_get_on_503_before_any_bytes(
    api: StubServer, link: StubServer, tmp_path: Path
) -> None:
    api.behavior = export_reply(link.url + "/e-1.csv")
    link.behavior = seq(reply_bytes(503, b"", "text/plain"), reply_bytes(200, DATA))
    dest = tmp_path / "link-503.csv"
    with make(api) as client:
        client.lists.download("l-1", dest)
    assert len(link.seen) == 2
    assert len(api.seen) == 1
    assert sha(dest.read_bytes()) == sha(DATA)


def test_download_retries_the_link_get_on_a_connection_error_before_any_bytes(
    api: StubServer, link: StubServer, tmp_path: Path
) -> None:
    api.behavior = export_reply(link.url + "/e-1.csv")
    link.behavior = seq(drop, reply_bytes(200, DATA))
    dest = tmp_path / "link-reset.csv"
    with make(api) as client:
        client.lists.download("l-1", dest)
    assert len(link.seen) == 2
    assert sha(dest.read_bytes()) == sha(DATA)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_download_does_not_follow_a_redirect_from_the_link_host(
    status: int, api: StubServer, link: StubServer, elsewhere: StubServer, tmp_path: Path
) -> None:
    api.behavior = export_reply(link.url + "/e-1.csv")
    link.behavior = reply_redirect(status, elsewhere.url + "/stolen")
    elsewhere.behavior = reply_bytes(200, DATA)
    dest = tmp_path / "redirected.csv"
    with make(api) as client, pytest.raises(ApiError) as info:
        client.lists.download("l-1", dest)
    assert type(info.value) is ApiError
    assert info.value.http_status == status
    assert elsewhere.seen == []
    assert len(link.seen) == 1
    assert [r.path for r in api.seen] == ["/api/validations/lists/l-1/export"]
    assert not dest.exists()


def test_download_link_error_status_raises_and_removes_the_file_it_created(
    api: StubServer, link: StubServer, tmp_path: Path
) -> None:
    api.behavior = export_reply(link.url + "/e-1.csv")
    link.behavior = reply_bytes(403, b"expired", "text/plain")
    dest = tmp_path / "denied.csv"
    with make(api) as client, pytest.raises(AuthenticationError) as info:
        client.lists.download("l-1", dest)
    assert type(info.value) is AuthenticationError
    assert info.value.http_status == 403
    assert not dest.exists()


def test_download_link_error_status_leaves_a_pre_existing_file_unchanged(
    api: StubServer, link: StubServer, tmp_path: Path
) -> None:
    api.behavior = export_reply(link.url + "/e-1.csv")
    link.behavior = reply_bytes(403, b"expired", "text/plain")
    dest = tmp_path / "existing.csv"
    dest.write_bytes(b"old content")
    with make(api) as client, pytest.raises(ApiError):
        client.lists.download("l-1", dest)
    assert dest.read_bytes() == b"old content"


def test_download_mid_stream_failure_raises_connection_error_without_retry_and_removes_partial(
    api: StubServer, link: StubServer, tmp_path: Path
) -> None:
    api.behavior = export_reply(link.url + "/e-1.csv")
    link.behavior = stream_data(DATA, truncate_after=len(DATA) // 2)
    dest = tmp_path / "partial.csv"
    with make(api) as client, pytest.raises(SdkConnectionError) as info:
        client.lists.download("l-1", dest)
    assert type(info.value) is SdkConnectionError
    assert len(link.seen) == 1  # bytes had arrived: no retry
    assert not dest.exists()


def test_download_mid_stream_failure_does_not_delete_a_pre_existing_file(
    api: StubServer, link: StubServer, tmp_path: Path
) -> None:
    api.behavior = export_reply(link.url + "/e-1.csv")
    link.behavior = stream_data(DATA, truncate_after=len(DATA) // 2)
    dest = tmp_path / "existing.csv"
    dest.write_bytes(b"old content")
    with make(api) as client, pytest.raises(SdkConnectionError):
        client.lists.download("l-1", dest)
    assert dest.exists()


def test_download_mid_stream_failure_does_not_close_the_callers_file_object(
    api: StubServer, link: StubServer
) -> None:
    api.behavior = export_reply(link.url + "/e-1.csv")
    link.behavior = stream_data(DATA, truncate_after=len(DATA) // 2)
    sink = io.BytesIO()
    with make(api) as client, pytest.raises(SdkConnectionError):
        client.lists.download("l-1", sink)
    assert not sink.closed
    assert len(link.seen) == 1


class _FailingSink:
    """Wraps the real file the SDK opened and fails deterministically on write or close."""

    def __init__(self, real: Any, *, fail_write: bool, fail_close: bool) -> None:
        self._real = real
        self._fail_write = fail_write
        self._fail_close = fail_close

    def write(self, data: bytes) -> int:
        if self._fail_write:
            raise OSError(errno.ENOSPC, "No space left on device")
        return self._real.write(data)

    def close(self) -> None:
        self._real.close()
        if self._fail_close:
            raise OSError(errno.EIO, "close failed after flushing")


def _patch_sink(monkeypatch: pytest.MonkeyPatch, *, fail_write: bool, fail_close: bool) -> None:
    import emailawesome.lists as lists_module

    real_open = open

    def fake_open(path: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        return _FailingSink(
            real_open(path, mode, *args, **kwargs), fail_write=fail_write, fail_close=fail_close
        )

    monkeypatch.setattr(lists_module, "open", fake_open, raising=False)


def test_download_write_failure_raises_and_removes_the_file_it_created(
    api: StubServer, link: StubServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api.behavior = export_reply(link.url + "/e-1.csv")
    link.behavior = stream_data(DATA)
    dest = tmp_path / "enospc.csv"
    _patch_sink(monkeypatch, fail_write=True, fail_close=True)
    with make(api) as client, pytest.raises(OSError, match="No space left"):
        client.lists.download("l-1", dest)
    assert not dest.exists()


def test_download_close_failure_after_full_write_raises_and_removes_the_file_it_created(
    api: StubServer, link: StubServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api.behavior = export_reply(link.url + "/e-1.csv")
    link.behavior = stream_data(DATA)
    dest = tmp_path / "closefail.csv"
    _patch_sink(monkeypatch, fail_write=False, fail_close=True)
    with make(api) as client, pytest.raises(OSError, match="close failed"):
        client.lists.download("l-1", dest)
    assert not dest.exists()


def test_download_close_failure_does_not_delete_a_pre_existing_file(
    api: StubServer, link: StubServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api.behavior = export_reply(link.url + "/e-1.csv")
    link.behavior = stream_data(DATA)
    dest = tmp_path / "existing-closefail.csv"
    dest.write_bytes(b"old content")
    _patch_sink(monkeypatch, fail_write=False, fail_close=True)
    with make(api) as client, pytest.raises(OSError, match="close failed"):
        client.lists.download("l-1", dest)
    assert dest.exists()
