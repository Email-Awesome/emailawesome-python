"""Error mapping (body parsing order, class by status, no key leakage)."""

from __future__ import annotations

import httpx
import pytest
import respx

from emailawesome import EmailAwesome
from emailawesome import errors as E

KEY = "ea_live_SECRET_0123456789"
URL = "https://api.emailawesome.com/x"

KNOWN = {
    "size": 2,
    "uuid": "req-123",
    "errors": [
        {"code": "invalid_email", "message": "Email is invalid", "trace": "t1"},
        {"code": "other", "message": "Second", "trace": "t2"},
    ],
}


def _call(response: httpx.Response, *, safe: bool = False) -> E.ApiError:
    with respx.mock() as router:
        router.route().mock(return_value=response)
        client = EmailAwesome(api_key=KEY, max_retries=0, _sleep=lambda _s: None)
        with client, pytest.raises(E.ApiError) as info:
            client._request("POST", "/x", safe=safe)
    return info.value


def test_hierarchy() -> None:
    for cls in (
        E.ConfigurationError,
        E.ApiError,
        E.ConnectionError,
        E.TimeoutError,
        E.CallbackParseError,
    ):
        assert issubclass(cls, E.EmailAwesomeError)
    for cls in (
        E.BadRequestError,
        E.AuthenticationError,
        E.NotFoundError,
        E.DuplicateListUploadError,
        E.RateLimitedError,
        E.ServerError,
    ):
        assert issubclass(cls, E.ApiError)
    assert issubclass(E.EmailAwesomeError, Exception)


def test_errors_are_exported_from_the_package() -> None:
    import emailawesome

    for name in (
        "EmailAwesomeError",
        "ConfigurationError",
        "ApiError",
        "BadRequestError",
        "AuthenticationError",
        "NotFoundError",
        "DuplicateListUploadError",
        "RateLimitedError",
        "ServerError",
        "ConnectionError",
        "TimeoutError",
        "CallbackParseError",
    ):
        assert getattr(emailawesome, name) is getattr(E, name)


@pytest.mark.parametrize(
    ("status", "cls"),
    [
        (400, E.BadRequestError),
        (401, E.AuthenticationError),
        (403, E.AuthenticationError),
        (404, E.NotFoundError),
        (500, E.ServerError),
        (502, E.ServerError),
        (503, E.ServerError),
        (504, E.ServerError),
    ],
)
def test_class_chosen_by_status(status: int, cls: type[E.ApiError]) -> None:
    err = _call(httpx.Response(status, json=KNOWN))
    assert type(err) is cls
    assert err.http_status == status


def test_known_errors_body_is_parsed() -> None:
    err = _call(httpx.Response(400, json=KNOWN))
    assert err.codes == ["invalid_email", "other"]
    assert err.messages == ["Email is invalid", "Second"]
    assert err.request_id == "req-123"
    assert "Email is invalid" in str(err)
    assert err.body == KNOWN or err.body == httpx.Response(400, json=KNOWN).text


def test_gateway_message_body() -> None:
    err = _call(httpx.Response(403, json={"message": "Forbidden"}))
    assert isinstance(err, E.AuthenticationError)
    assert err.messages == ["Forbidden"]
    assert err.codes == []
    assert err.request_id is None
    assert "Forbidden" in str(err)


def test_plain_text_body() -> None:
    err = _call(httpx.Response(500, text="upstream exploded"))
    assert isinstance(err, E.ServerError)
    assert "upstream exploded" in str(err)
    assert err.codes == []
    assert err.request_id is None


def test_empty_body() -> None:
    err = _call(httpx.Response(404))
    assert isinstance(err, E.NotFoundError)
    assert err.http_status == 404
    assert err.messages == []


def test_unparseable_body_never_changes_the_class() -> None:
    err = _call(httpx.Response(400, text="{not json"))
    assert type(err) is E.BadRequestError


def test_json_body_of_unexpected_shape_does_not_crash() -> None:
    err = _call(httpx.Response(400, json=["a", "b"]))
    assert type(err) is E.BadRequestError


def test_conflict_with_duplicate_list_upload() -> None:
    body = {
        "size": 1,
        "uuid": "u-9",
        "errors": [
            {
                "code": "duplicate_list_upload",
                "message": "Duplicate upload",
                "id": "list-42",
                "name": "customers.csv",
                "creation_date": "2026-11-01T10:00:00Z",
            }
        ],
    }
    err = _call(httpx.Response(409, json=body))
    assert isinstance(err, E.DuplicateListUploadError)
    assert err.http_status == 409
    assert err.codes == ["duplicate_list_upload"]
    assert err.request_id == "u-9"
    assert err.earlier_list is not None
    assert err.earlier_list.id == "list-42"
    assert err.earlier_list.name == "customers.csv"
    assert err.earlier_list.creation_date == "2026-11-01T10:00:00Z"


def test_duplicate_without_earlier_list_fields() -> None:
    body = {"errors": [{"code": "duplicate_list_upload", "message": "dup"}]}
    err = _call(httpx.Response(409, json=body))
    assert isinstance(err, E.DuplicateListUploadError)
    assert err.earlier_list is None


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(409, json={"errors": [{"code": "conflict", "message": "c"}]}),
        httpx.Response(409, text="conflict, plain text"),
        httpx.Response(409, text="{not json"),
        httpx.Response(409),
        httpx.Response(409, json=["a", "b"]),
    ],
    ids=["other_code", "plain_text", "unparseable", "empty", "unexpected_shape"],
)
def test_any_409_is_a_duplicate_list_upload_error(response: httpx.Response) -> None:
    err = _call(response)
    assert type(err) is E.DuplicateListUploadError
    assert err.http_status == 409
    assert err.earlier_list is None


def test_409_with_duplicate_code_but_partial_earlier_list_fields() -> None:
    body = {"errors": [{"code": "duplicate_list_upload", "message": "d", "id": "list-1"}]}
    err = _call(httpx.Response(409, json=body))
    assert type(err) is E.DuplicateListUploadError
    assert err.earlier_list is None


def test_409_other_code_with_earlier_list_fields_populates_earlier_list() -> None:
    body = {
        "errors": [
            {"code": "conflict", "message": "c", "id": "l-1", "name": "a.csv", "creation_date": "d"}
        ]
    }
    err = _call(httpx.Response(409, json=body))
    assert type(err) is E.DuplicateListUploadError
    assert err.earlier_list is not None
    assert (err.earlier_list.id, err.earlier_list.name) == ("l-1", "a.csv")
    assert err.earlier_list.creation_date == "d"


def test_rate_limited_exposes_retry_after() -> None:
    err = _call(httpx.Response(429, json=KNOWN, headers={"Retry-After": "7"}))
    assert isinstance(err, E.RateLimitedError)
    assert err.retry_after == 7.0


def test_rate_limited_without_header() -> None:
    err = _call(httpx.Response(429, json=KNOWN))
    assert isinstance(err, E.RateLimitedError)
    assert err.retry_after is None


@pytest.mark.parametrize("safe", [True, False])
def test_connection_error_for_network_failure(safe: bool) -> None:
    with respx.mock() as router:
        router.route().mock(side_effect=httpx.ConnectError("refused"))
        client = EmailAwesome(api_key=KEY, max_retries=0)
        with client, pytest.raises(E.ConnectionError) as info:
            client._request("GET", "/x", safe=safe)
    assert not isinstance(info.value, E.ApiError)
    assert_no_request_leak(info.value)


@pytest.mark.parametrize("safe", [True, False])
def test_timeout_error_for_client_timeout(safe: bool) -> None:
    with respx.mock() as router:
        router.route().mock(side_effect=httpx.ReadTimeout("slow"))
        client = EmailAwesome(api_key=KEY, max_retries=0)
        with client, pytest.raises(E.TimeoutError) as info:
            client._request("GET", "/x", safe=safe)
    assert_no_request_leak(info.value)


def test_callback_parse_error_is_constructible() -> None:
    assert str(E.CallbackParseError("bad body")) == "bad body"


def test_api_key_never_in_error_message_or_repr() -> None:
    leaky = {"errors": [{"code": "bad", "message": "nope"}]}
    errs: list[BaseException] = [
        _call(httpx.Response(401, json=leaky)),
        _call(httpx.Response(500, text="oops")),
        _call(httpx.Response(429, json=leaky, headers={"Retry-After": "1"})),
    ]
    for network in (httpx.ConnectError("refused"), httpx.ReadTimeout("slow")):
        for safe in (True, False):
            with respx.mock() as router:
                router.route().mock(side_effect=network)
                with EmailAwesome(api_key=KEY, max_retries=0) as client:
                    with pytest.raises(E.EmailAwesomeError) as info:
                        client._request("GET", "/x", safe=safe)
                    assert_no_request_leak(info.value)
                    errs.append(info.value)
    for err in errs:
        assert KEY not in str(err)
        assert KEY not in repr(err)
        assert KEY not in repr(err.__dict__)


# --- redaction (parity with the Node and Java SDKs; V.5, PII) ---------------------------

EMAIL = "victim@example.com"


def _chain(exc: BaseException | None) -> list[BaseException]:
    """Every exception reachable via __cause__ / __context__ (suppress flag ignored)."""
    seen: list[BaseException] = []
    todo: list[BaseException | None] = [exc]
    while todo:
        cur = todo.pop()
        if cur is None or any(cur is s for s in seen):
            continue
        seen.append(cur)
        todo += [cur.__cause__, cur.__context__]
    return seen


def _leaks_key(value: object) -> bool:
    if isinstance(value, httpx.Request | httpx.Headers):
        return True
    if isinstance(value, dict | httpx.Headers) and any(
        str(k).lower() == "x-api-key" for k in value
    ):
        return True
    if isinstance(value, list | tuple | set | frozenset):
        return any(_leaks_key(v) for v in value)
    if isinstance(value, dict):
        return any(_leaks_key(v) for v in value.values())
    return KEY in str(value) or KEY in repr(value)


def assert_no_request_leak(exc: BaseException) -> None:
    """Fail if any link of the exception chain exposes the request, headers or the API key."""
    for e in _chain(exc):
        for name in ("request", "_request"):
            try:
                held = getattr(e, name)
            except (AttributeError, RuntimeError):
                continue  # httpx raises RuntimeError when no request was attached
            assert not isinstance(held, httpx.Request), f"{type(e).__name__}.{name} holds a request"
        for name, value in vars(e).items():
            assert not _leaks_key(value), f"{type(e).__name__}.{name} leaks request data or key"
        for arg in e.args:
            assert not _leaks_key(arg), f"{type(e).__name__}.args leaks request data or key"
        text = str(e) + repr(e)
        assert KEY not in text
        assert "x-api-key" not in text.lower()


def test_leak_helper_fails_on_a_leaky_exception() -> None:
    request = httpx.Request("GET", "https://api.emailawesome.com/x", headers={"x-api-key": KEY})
    try:
        try:
            raise httpx.ConnectError("refused", request=request)
        except httpx.ConnectError as inner:
            raise ConnectionError("wrapped") from inner
    except ConnectionError as outer:
        with pytest.raises(AssertionError):
            assert_no_request_leak(outer)


def test_leak_helper_fails_on_leak_hidden_in_suppressed_context() -> None:
    request = httpx.Request("GET", "https://api.emailawesome.com/x", headers={"x-api-key": KEY})
    try:
        try:
            raise httpx.ConnectError("refused", request=request)
        except httpx.ConnectError:
            raise ConnectionError("wrapped") from None
    except ConnectionError as outer:
        assert outer.__suppress_context__
        with pytest.raises(AssertionError):
            assert_no_request_leak(outer)


def test_leak_helper_passes_on_a_clean_exception() -> None:
    assert_no_request_leak(ConnectionError("clean"))


def _everything(err: E.EmailAwesomeError) -> list[str]:
    import json

    out: list[str] = []
    for e in _chain(err):
        out += [str(e), repr(e)]
        if isinstance(e, E.ApiError):
            out += list(e.messages)
            out.append(e.body if isinstance(e.body, str) else json.dumps(e.body))
    return out


def _echo_known(status: int) -> httpx.Response:
    return httpx.Response(
        status,
        json={
            "uuid": "req-1",
            "errors": [
                {
                    "code": "c",
                    "message": f"Bad email {EMAIL} with key {KEY} here",
                    "trace": f"trace {EMAIL} {KEY}",
                }
            ],
        },
    )


def _echo_gateway(status: int) -> httpx.Response:
    return httpx.Response(status, json={"message": f"Invalid key {KEY} for {EMAIL}"})


def _echo_plain(status: int) -> httpx.Response:
    return httpx.Response(status, text=f"Invalid key {KEY} for {EMAIL}")


@pytest.mark.parametrize("status", [400, 401, 409, 500])
@pytest.mark.parametrize("make", [_echo_known, _echo_gateway, _echo_plain])
def test_server_echo_of_key_and_email_is_redacted_everywhere(status: int, make: object) -> None:
    err = _call(make(status))  # type: ignore[operator]
    for text in _everything(err):
        assert KEY not in text
        assert EMAIL not in text
    assert "[REDACTED]" in str(err)
    assert "[EMAIL]" in str(err)
    assert "[REDACTED]" in " ".join(err.messages)
    assert "[EMAIL]" in " ".join(err.messages)


def test_redaction_keeps_the_rest_of_the_message() -> None:
    err = _call(_echo_known(400))
    assert err.messages == ["Bad email [EMAIL] with key [REDACTED] here"]
    assert str(err) == "HTTP 400: Bad email [EMAIL] with key [REDACTED] here"
    assert err.body["errors"][0]["trace"] == "trace [EMAIL] [REDACTED]"
    assert err.body["errors"][0]["code"] == "c"
    assert err.request_id == "req-1"


def test_plain_text_body_keeps_surrounding_text() -> None:
    err = _call(_echo_plain(401))
    assert err.messages == ["Invalid key [REDACTED] for [EMAIL]"]
    assert err.body == "Invalid key [REDACTED] for [EMAIL]"


# --- every transport failure is an EmailAwesomeError ----------------------------------


@pytest.mark.parametrize("exc", [httpx.DecodingError("bad gzip"), httpx.TooManyRedirects("loop")])
@pytest.mark.parametrize("safe", [True, False])
def test_decoding_and_redirect_failures_map_to_connection_error(exc: Exception, safe: bool) -> None:
    with respx.mock() as router:
        router.route().mock(side_effect=exc)
        client = EmailAwesome(api_key=KEY, max_retries=0, _sleep=lambda _s: None)
        with client, pytest.raises(E.EmailAwesomeError) as info:
            client._request("GET", "/x", safe=safe)
    err = info.value
    assert isinstance(err, E.ConnectionError)
    assert err.outcome_unknown is (not safe)
    assert_no_request_leak(err)


def test_request_on_closed_client_raises_sdk_error() -> None:
    client = EmailAwesome(api_key=KEY)
    client.close()
    with respx.mock(assert_all_called=False), pytest.raises(E.EmailAwesomeError) as info:
        client._request("GET", "/x", safe=True)
    assert not isinstance(info.value, httpx.HTTPError | RuntimeError)
    assert_no_request_leak(info.value)


# --- international emails, encoded key forms, pathological JSON --------------

_LONG_LOCAL = "a" * 70

_ADDRESSES = [
    ("josé@acme.com", ["jos", "acme.com"]),
    ("a@bücher.de", ["cher.de", "bücher", "b\\u00fc"]),
    ("用户@例子.广告", ["用户", "例子", "广告", "\\u7528", "\\u4f8b"]),
    ("o'brien@x.com", ["brien", "x.com"]),
    ("a!b@x.com", ["b@x", "x.com"]),
    (f"{_LONG_LOCAL}@x.com", ["aaaaaaaa", "x.com"]),
    ("jos%C3%A9%40acme.com", ["jos%", "acme.com", "%40"]),
]


def _echo_variants(address: str) -> list[httpx.Response]:
    import json

    known = {
        "uuid": "req-1",
        "errors": [{"code": "c", "message": f"Bad email {address} here", "trace": f"t {address}"}],
    }
    return [
        httpx.Response(400, json=known),
        httpx.Response(  # \u escapes on the wire
            400,
            content=json.dumps(known, ensure_ascii=True).encode(),
            headers={"Content-Type": "application/json"},
        ),
        httpx.Response(400, json={"message": f"Bad email {address} here"}),
        httpx.Response(400, text=f"Bad email {address} here"),
    ]


@pytest.mark.parametrize(("address", "fragments"), _ADDRESSES)
@pytest.mark.parametrize("variant", range(4))
def test_international_and_rfc5322_emails_are_redacted(
    address: str, fragments: list[str], variant: int
) -> None:
    err = _call(_echo_variants(address)[variant])
    for text in _everything(err):
        for fragment in fragments:
            assert fragment not in text
    assert "[EMAIL]" in str(err)
    assert "[EMAIL]" in " ".join(err.messages)
    assert str(err).startswith("HTTP 400: Bad email [EMAIL]")
    assert " here" in str(err)


_KEY2 = "ea_live_A/B+C=D"
_KEY2_FORMS = [
    _KEY2,
    "ea_live_A%2FB%2BC%3DD",
    "ea_live_A%2fB%2bC%3dD",
]


@pytest.mark.parametrize("form", _KEY2_FORMS)
@pytest.mark.parametrize("variant", range(3))
def test_encoded_forms_of_the_api_key_are_redacted(form: str, variant: int) -> None:
    msg = f"Bad key {form} here"
    responses = [
        httpx.Response(401, json={"errors": [{"code": "c", "message": msg, "trace": msg}]}),
        httpx.Response(401, json={"message": msg}),
        httpx.Response(401, text=msg),
    ]
    with respx.mock() as router:
        router.route().mock(return_value=responses[variant])
        client = EmailAwesome(api_key=_KEY2, max_retries=0, _sleep=lambda _s: None)
        with client, pytest.raises(E.ApiError) as info:
            client._request("POST", "/x", safe=False)
    err = info.value
    for text in _everything(err):
        for bad in _KEY2_FORMS:
            assert bad not in text
    assert str(err) == "HTTP 401: Bad key [REDACTED] here"


_DEEP = "[" * 100000 + "]" * 100000


@pytest.mark.parametrize(("method", "status", "safe"), [("GET", 502, True), ("POST", 500, False)])
def test_pathologically_deep_json_body_is_a_server_error(
    method: str, status: int, safe: bool
) -> None:
    with respx.mock() as router:
        router.route().mock(
            return_value=httpx.Response(
                status, content=_DEEP.encode(), headers={"Content-Type": "application/json"}
            )
        )
        client = EmailAwesome(api_key=KEY, max_retries=0, _sleep=lambda _s: None)
        with client, pytest.raises(E.EmailAwesomeError) as info:
            client._request(method, "/x", safe=safe)
    assert isinstance(info.value, E.ServerError)
    assert info.value.http_status == status


# --- combining marks, quoted local part, IP-literal domain -----------------

_NFD_JOSE = "jose" + "́" + "@acme.com"
_NFD_BUCHER = "a@bu" + "̈" + "cher.de"

_HARD_ADDRESSES = [
    ("उपयोगकर्ता@उदाहरण.भारत", ["उपयोगकर्ता", "उदाहरण", "भारत", "\\u0909"]),
    ("उपयोगकर्ता@उदाहरण.कॉम", ["उपयोगकर्ता", "उदाहरण", "कॉम", "\\u0909"]),
    (_NFD_JOSE, ["jose", "jos", "acme", "\\u0301"]),
    (_NFD_BUCHER, ["bu", "cher", ".de", "\\u0308"]),
    ("ผู้ใช้@ตัวอย่าง.ไทย", ["ผู้ใช้", "ตัวอย่าง", "ไทย", "\\u0e1c"]),
    ('"jane.doe"@example.com', ["jane", "doe", "example", "com"]),
    ("user@[192.168.0.1]", ["user", "192", "168", "[1", "0.1]"]),
]
_TAILS = ["", ".", ")"]


def _echo_hard(address: str, tail: str, kind: int) -> httpx.Response:
    text = f"Bad email {address}{tail} here"
    if kind == 0:
        body = {"uuid": "req-1", "errors": [{"code": "c", "message": text, "trace": text}]}
        return httpx.Response(400, json=body)
    if kind == 1:
        return httpx.Response(400, json={"message": text})
    return httpx.Response(400, text=text)


@pytest.mark.parametrize(("address", "fragments"), _HARD_ADDRESSES)
@pytest.mark.parametrize("tail", _TAILS)
@pytest.mark.parametrize("kind", range(3))
def test_combining_mark_quoted_and_ip_literal_emails_are_fully_redacted(
    address: str, fragments: list[str], tail: str, kind: int
) -> None:
    import unicodedata

    err = _call(_echo_hard(address, tail, kind))
    for text in _everything(err):
        for fragment in fragments:
            assert fragment not in text
        assert text.isascii()
        assert not any(unicodedata.category(c).startswith("M") for c in text)
    assert "[EMAIL]" in str(err)
    assert "[EMAIL]" in " ".join(err.messages)
    # Token rule step 5: a trailing "]" (like "." and ")") stays outside [EMAIL], so the
    # IP-literal "user@[192.168.0.1]" gives "[EMAIL]" + "]" + tail.
    expected = "[EMAIL]]" + tail if address == "user@[192.168.0.1]" else "[EMAIL]" + tail
    assert str(err) == f"HTTP 400: Bad email {expected} here"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Unknown recipient jane@example.com.", "Unknown recipient [EMAIL]."),
        ("Unknown recipient user@localhost", "Unknown recipient [EMAIL]"),
    ],
)
def test_regression_trailing_dot_and_dotless_domain(raw: str, expected: str) -> None:
    err = _call(httpx.Response(400, text=raw))
    assert err.messages == [expected]
    assert err.body == expected


def test_regression_percent_encoded_email_in_query_string() -> None:
    err = _call(httpx.Response(400, text="Bad request ?email=a%40b.com&x=1"))
    for text in _everything(err):
        assert "a%40b.com" not in text
