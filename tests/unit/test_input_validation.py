"""Local input validation parity.

Every rejection raises BadRequestError (status 400), sends no HTTP request and leaves
``outcome_unknown`` false. Message text is not asserted (it waits for D11). Item (8), a missing or
unreadable upload path, waits for decision D5 and is deliberately absent.
"""

from __future__ import annotations

import io
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from emailawesome import BadRequestError, Callback, EmailAwesome

KEY = "ea_live_SECRET_0123456789"
BASE = "https://api.emailawesome.com"
CREATE_URL = f"{BASE}/api/validations/email_validation"
BULK_URL = CREATE_URL + "_bulk"
LISTS_URL = f"{BASE}/api/validations/lists"
UPLOAD_URL = f"{BASE}/api/validations/lists_bulk"
CB_URL = "https://hooks.example.com/cb"

VALIDATION = {"id": "v-1", "status": "PENDING"}
LIST = {"id": "l-1", "name": "n", "status": "PENDING"}


def _client() -> EmailAwesome:
    return EmailAwesome(api_key=KEY, _sleep=lambda _s: None, _random=lambda: 0.0)


def _assert_local_rejection(call: Callable[[], Any], router: respx.MockRouter) -> None:
    with pytest.raises(BadRequestError) as info:
        call()
    assert info.value.http_status == 400
    # ApiError subclasses do not expose outcome_unknown; where exposed it must be false.
    assert getattr(info.value, "outcome_unknown", False) is False
    assert router.calls.call_count == 0


# (1) callback method is case-insensitive and sent upper-case


@pytest.mark.parametrize("method", ["post", "Post", "POST"])
def test_callback_method_post_any_case_is_sent_as_post(method: str) -> None:  # guard
    with respx.mock(assert_all_called=False) as router:
        route = router.post(CREATE_URL).mock(return_value=httpx.Response(201, json=VALIDATION))
        _client().validations.create("a@b.com", Callback(url=CB_URL, method=method))
    body = json.loads(route.calls.last.request.content)
    assert body["results_callback"]["method"] == "POST"


@pytest.mark.parametrize("method", ["post", "Post"])
def test_bulk_callback_method_post_any_case_is_sent_as_post(method: str) -> None:  # guard
    with respx.mock(assert_all_called=False) as router:
        route = router.post(BULK_URL).mock(
            return_value=httpx.Response(
                201, json={"accepted_validations": [VALIDATION], "rejected_validations": []}
            )
        )
        _client().validations.create_bulk(["a@b.com"], Callback(url=CB_URL, method=method))
    body = json.loads(route.calls.last.request.content)
    assert body["results_callback"]["method"] == "POST"


# (2) callback URL missing, empty or only White_Space


_BLANK_URLS = [
    None,
    "",
    " ",
    "\t\n",
    "\u00a0",
    "\u3000",
    " \u00a0\u3000 ",
    "\u0085",
    "\u2003",
    "\u2028",
]
_BLANK_IDS = [
    "none",
    "empty",
    "space",
    "tab-lf",
    "nbsp",
    "ideographic",
    "mixed",
    "nel",
    "em-space",
    "line-sep",
]


@pytest.mark.parametrize("url", _BLANK_URLS, ids=_BLANK_IDS)
def test_create_rejects_missing_empty_or_blank_callback_url(url: Any) -> None:
    with respx.mock(assert_all_called=False) as router:
        router.post(CREATE_URL).mock(return_value=httpx.Response(201, json=VALIDATION))
        _assert_local_rejection(
            lambda: _client().validations.create("a@b.com", Callback(url=url)), router
        )


@pytest.mark.parametrize("url", _BLANK_URLS, ids=_BLANK_IDS)
def test_create_bulk_rejects_missing_empty_or_blank_callback_url(url: Any) -> None:
    with respx.mock(assert_all_called=False) as router:
        router.post(BULK_URL).mock(return_value=httpx.Response(201, json={}))
        _assert_local_rejection(
            lambda: _client().validations.create_bulk(["a@b.com"], Callback(url=url)), router
        )


# Not White_Space (U+001C, U+200B, U+FEFF): never rejected as blank by the local check.
_NOT_BLANK_URLS = ["\u001c", "\u200b", "\ufeff"]
_NOT_BLANK_IDS = ["fs-control", "zero-width-space", "bom"]


def _rejected_locally(call: Callable[[], Any]) -> bool:
    try:
        call()
    except BadRequestError:
        return True
    return False


@pytest.mark.parametrize("url", _NOT_BLANK_URLS, ids=_NOT_BLANK_IDS)
def test_create_does_not_treat_non_white_space_callback_url_as_blank(url: str) -> None:  # guard
    with respx.mock(assert_all_called=False) as router:
        router.post(CREATE_URL).mock(return_value=httpx.Response(201, json=VALIDATION))
        assert not _rejected_locally(
            lambda: _client().validations.create("a@b.com", Callback(url=url))
        )


@pytest.mark.parametrize("url", _NOT_BLANK_URLS, ids=_NOT_BLANK_IDS)
def test_create_bulk_does_not_treat_non_white_space_callback_url_as_blank(
    url: str,
) -> None:  # guard
    with respx.mock(assert_all_called=False) as router:
        router.post(BULK_URL).mock(return_value=httpx.Response(201, json={}))
        assert not _rejected_locally(
            lambda: _client().validations.create_bulk(["a@b.com"], Callback(url=url))
        )


def test_create_accepts_a_real_callback_url() -> None:  # guard
    with respx.mock(assert_all_called=False) as router:
        route = router.post(CREATE_URL).mock(return_value=httpx.Response(201, json=VALIDATION))
        _client().validations.create("a@b.com", Callback(url=CB_URL))
    assert route.call_count == 1


# (4) create with a non-str email


@pytest.mark.parametrize("email", [5, b"x", bytearray(b"x"), 1.5, ["a@b.com"]])
def test_create_rejects_non_str_email(email: Any) -> None:
    with respx.mock(assert_all_called=False) as router:
        router.post(CREATE_URL).mock(return_value=httpx.Response(201, json=VALIDATION))
        _assert_local_rejection(lambda: _client().validations.create(email), router)


def test_create_accepts_a_str_email() -> None:  # guard
    with respx.mock(assert_all_called=False) as router:
        route = router.post(CREATE_URL).mock(return_value=httpx.Response(201, json=VALIDATION))
        _client().validations.create("a@b.com")
    assert route.call_count == 1


# (6) path ids "", "." and ".." (Python side)


@pytest.mark.parametrize("bad", ["", ".", ".."])
@pytest.mark.parametrize("op", ["get", "export_link", "download", "validation_get"])
def test_path_id_dot_segments_and_empty_are_rejected(op: str, bad: str) -> None:
    client = _client()
    calls: dict[str, Callable[[], Any]] = {
        "get": lambda: client.lists.get(bad),
        "export_link": lambda: client.lists.export_link(bad),
        "download": lambda: client.lists.download(bad, io.BytesIO()),
        "validation_get": lambda: client.validations.get(bad),
    }
    with respx.mock(assert_all_called=False) as router:
        router.route().mock(return_value=httpx.Response(200, json={}))
        _assert_local_rejection(calls[op], router)


# (7) CR or LF in contact_list_id (multipart field value)


@pytest.mark.parametrize("bad", ["a\rb", "a\nb", "a\r\nb", "\n", "x\r"])
def test_upload_rejects_cr_or_lf_in_contact_list_id(bad: str) -> None:
    with respx.mock(assert_all_called=False) as router:
        router.post(UPLOAD_URL).mock(return_value=httpx.Response(201, json=LIST))
        _assert_local_rejection(
            lambda: _client().lists.upload(b"a@b.com\n", contact_list_id=bad), router
        )


def test_upload_sends_a_plain_contact_list_id() -> None:  # guard
    with respx.mock(assert_all_called=False) as router:
        route = router.post(UPLOAD_URL).mock(return_value=httpx.Response(201, json=LIST))
        _client().lists.upload(b"a@b.com\n", contact_list_id="cl-1")
    assert (
        b'Content-Disposition: form-data; name="contact_list_id"\r\n\r\ncl-1\r\n'
        in route.calls.last.request.content
    )


@pytest.mark.parametrize("bad", ["a\rb", "a\nb", "a\r\nb", "\n", "x\r"])
def test_create_bulk_rejects_cr_or_lf_in_contact_list_id(bad: str) -> None:
    with respx.mock(assert_all_called=False) as router:
        router.post(BULK_URL).mock(return_value=httpx.Response(201, json={}))
        _assert_local_rejection(
            lambda: _client().validations.create_bulk(["a@b.com"], contact_list_id=bad), router
        )


# D8: WHATWG filename escaping ("->%22, CR->%0D, LF->%0A, backslash unchanged)


def _sent_filename_line(filename: str) -> bytes:
    with respx.mock(assert_all_called=False) as router:
        route = router.post(UPLOAD_URL).mock(return_value=httpx.Response(201, json=LIST))
        _client().lists.upload(b"a@b.com\n", filename=filename)
    body = route.calls.last.request.content
    return next(line for line in body.split(b"\r\n") if b'name="file"' in line)


@pytest.mark.parametrize(
    ("filename", "escaped"),
    [
        ('a"b.csv', "a%22b.csv"),
        ("a\rb.csv", "a%0Db.csv"),
        ("a\nb.csv", "a%0Ab.csv"),
        ("a\r\nb.csv", "a%0D%0Ab.csv"),
        ('x"\r\ny.csv', "x%22%0D%0Ay.csv"),
    ],
)
def test_filename_escaping_per_whatwg(filename: str, escaped: str) -> None:  # guard
    line = _sent_filename_line(filename)
    assert line == f'Content-Disposition: form-data; name="file"; filename="{escaped}"'.encode()


@pytest.mark.parametrize("filename", ["a\\b.csv", "dir\\\\x.csv", "\\"])
def test_filename_backslash_is_sent_unchanged(filename: str) -> None:
    line = _sent_filename_line(filename)
    assert line == f'Content-Disposition: form-data; name="file"; filename="{filename}"'.encode()


@pytest.mark.parametrize("filename", ["100%.csv", "a%22b.csv", "%0D.csv"])
def test_filename_percent_is_sent_unchanged(filename: str) -> None:  # guard
    line = _sent_filename_line(filename)
    assert line == f'Content-Disposition: form-data; name="file"; filename="{filename}"'.encode()


def test_filename_plain_is_unchanged() -> None:  # guard
    line = _sent_filename_line("list.csv")
    assert line == b'Content-Disposition: form-data; name="file"; filename="list.csv"'


# (9) non-blocking file object whose read returns None


class _NonBlocking:
    """``read`` returns None (no data yet); a runaway loop is cut off after ``limit`` calls."""

    def __init__(self, limit: int = 20_000) -> None:
        self.reads = 0
        self._limit = limit

    def read(self, _size: int = -1) -> None:
        self.reads += 1
        if self.reads > self._limit:
            raise RuntimeError("busy loop: read() polled without end")
        return None


def test_upload_of_non_blocking_file_is_rejected_without_busy_loop() -> None:
    source = _NonBlocking()
    started = time.monotonic()
    with respx.mock(assert_all_called=False) as router:
        router.post(UPLOAD_URL).mock(return_value=httpx.Response(201, json=LIST))
        _assert_local_rejection(lambda: _client().lists.upload(source), router)  # type: ignore[arg-type]
    assert time.monotonic() - started < 1.0
    assert source.reads <= 10


# (10) text-mode file object


def test_upload_rejects_text_io_object() -> None:
    with respx.mock(assert_all_called=False) as router:
        router.post(UPLOAD_URL).mock(return_value=httpx.Response(201, json=LIST))
        _assert_local_rejection(
            lambda: _client().lists.upload(io.StringIO("a@b.com\n")),  # type: ignore[arg-type]
            router,
        )


def test_upload_rejects_text_mode_open_file(tmp_path: Path) -> None:
    path = tmp_path / "list.csv"
    path.write_text("a@b.com\n")
    with path.open("r") as handle, respx.mock(assert_all_called=False) as router:
        router.post(UPLOAD_URL).mock(return_value=httpx.Response(201, json=LIST))
        _assert_local_rejection(lambda: _client().lists.upload(handle), router)  # type: ignore[arg-type]


def test_upload_accepts_binary_file_object() -> None:  # guard
    with respx.mock(assert_all_called=False) as router:
        route = router.post(UPLOAD_URL).mock(return_value=httpx.Response(201, json=LIST))
        _client().lists.upload(io.BytesIO(b"a@b.com\n"))
    assert b"a@b.com" in route.calls.last.request.content
