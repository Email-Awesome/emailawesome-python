"""Email token rule ``token-v1`` (data-model.md "Email token rule"), run against the
shared corpus ``contracts/redaction-cases.json`` (vendored byte-for-byte from the API repo; it is
outside ``src`` and not in the sdist include list, so it never ships in the wheel or sdist).

Internal entry points live in ``src/emailawesome/_redact.py`` (and use from
``errors.error_from_response`` and the transport):

* ``redact_text(text: str, secrets: Sequence[str] = ()) -> str``: plain-text entry. Decode
  ``\\uXXXX`` (single pass), NFC, token-v1 email redaction, then secrets (values shorter than 4
  characters skipped; overlapping matches merge into one span) replaced by ``[REDACTED]``. Never
  parses JSON.
* ``redact_json(value: Any, secrets: Sequence[str] = ()) -> Any``: decoded-JSON entry. Every string
  value and every dict key goes through ``redact_text``; colliding keys: the later key in document
  order wins; non-strings untouched. Must not mutate its argument.
* ``OPS``: test hook, an object with an int attribute ``count`` (``emailawesome._redact.OPS``).
  It is off by default and counts nothing in production; a test turns it on first. While on, the
  redactor adds roughly one per character, token or secret form scanned.

Growth is asserted WITHOUT wall clock: each generated case runs at N and N/2 repetitions and the
operation count must grow by at most 2.2x (quadratic gives ~4x), plus an absolute ceiling of 64
operations per input character. ``OPS`` is an approximate counter, not an exact cost model: secret
matching costs O(n * sum of the secret-form lengths), and the comparison work inside ``str.find``
and the sorts is not counted.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from emailawesome import Callback, EmailAwesome, EmailAwesomeError, _redact
from emailawesome._redact import redact_json, redact_text
from emailawesome.errors import error_from_response

KEY = "ea_live_SECRET_0123456789"
BASE = "https://api.emailawesome.com"
CREATE_URL = f"{BASE}/api/validations/email_validation"
CB_URL = "https://hooks.example.com/cb"
LEAK = re.compile("@|＠|﹫|%40")

CORPUS_PATH = Path(__file__).parents[2] / "contracts" / "redaction-cases.json"
# Drift guard: the vendored file must stay byte-identical to the API repo's
# contracts/sdk/redaction-cases.json. Re-vendor deliberately and update this pin together.
CORPUS_SHA256 = "5eed5f86f6a573dc8933c9f3dc58ac4b90cddd8845464451b33def88a5fbb986"
_DOC = json.loads(CORPUS_PATH.read_text("utf-8"))
CORPUS: list[dict[str, Any]] = _DOC["cases"]
CAP = 65536  # step 8: plain-text bodies and message strings, in code points (Python)

# Hang guard: a quadratic or non-terminating redactor must fail instead of stalling the run.
# The 120 s timeout is deliberately generous and is NOT a performance assertion; the operation
# count check (test_linear_time_by_operation_count) is the linearity evidence.
slow_guard = pytest.mark.timeout(120)


def expand(g: dict[str, Any], times: int | None = None) -> str:
    n = g["times"] if times is None else times
    return g.get("prefix", "") + g["repeat"] * n + g.get("suffix", "")


def input_of(c: dict[str, Any]) -> Any:
    return expand(c["generate"]) if "generate" in c else c["input"]


def expected_of(c: dict[str, Any]) -> Any:
    e = c["expected"]
    if isinstance(e, dict) and e.get("same_as_input") is True:
        return input_of(c)
    if isinstance(e, dict) and "generate" in e and c["kind"] == "text":
        return expand(e["generate"])
    return e


TEXT = [c for c in CORPUS if c["kind"] == "text"]
JSON_CASES = [c for c in CORPUS if c["kind"] == "json"]
# Cases carrying `secrets`. Ids starting "secret-api-key-" pin the SDK-generated percent
# forms of the API key, which the internal redactor does not derive: they run only through the
# error-mapping path, where the first entry plays the API key (the entry point takes it separately).
# Every other secrets case passes the whole list to the redactor (and, end to end, as secrets).
WITH_SECRETS = [c for c in CORPUS if "secrets" in c]
API_KEY_CASES = [c for c in WITH_SECRETS if c["id"].startswith("secret-api-key-")]
INTERNAL = [c for c in CORPUS if not c["id"].startswith("secret-api-key-")]
INTERNAL_TEXT = [c for c in INTERNAL if c["kind"] == "text"]
INTERNAL_JSON = [c for c in INTERNAL if c["kind"] == "json"]
PLAIN_TEXT = [c for c in TEXT if "secrets" not in c]
PLAIN_JSON = [c for c in JSON_CASES if "secrets" not in c]
GENERATED = [c for c in CORPUS if "generate" in c]


def test_corpus_is_the_pinned_vendored_file() -> None:
    assert _DOC["version"] == 1
    assert _DOC["rule"] == "token-v1"
    assert hashlib.sha256(CORPUS_PATH.read_bytes()).hexdigest() == CORPUS_SHA256


def test_importing_the_package_builds_no_per_code_point_table() -> None:
    # Deterministic, no clock: run a fresh interpreter with a trace that counts executed lines.
    # Third-party deps are imported untraced first so only the package's own increment is
    # measured; a module-level scan of all 0x110000 code points would execute >= 1,114,112 lines.
    code = (
        "import sys\n"
        "import httpx\n"
        "n = 0\n"
        "def t(frame, event, arg):\n"
        "    global n\n"
        "    if event == 'line':\n"
        "        n += 1\n"
        "    return t\n"
        "sys.settrace(t)\n"
        "import emailawesome\n"
        "sys.settrace(None)\n"
        "print(n)\n"
    )
    done = subprocess.run(
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=120
    )
    assert done.returncode == 0, done.stderr
    assert int(done.stdout.strip()) < 200_000


def test_corpus_is_loaded() -> None:
    assert len(CORPUS) >= 200
    assert len(WITH_SECRETS) >= 20
    assert len(API_KEY_CASES) >= 3
    assert len(GENERATED) >= 10


@slow_guard
@pytest.mark.parametrize("c", INTERNAL_TEXT, ids=[c["id"] for c in INTERNAL_TEXT])
def test_text_case(c: dict[str, Any]) -> None:
    out = redact_text(input_of(c), c.get("secrets", ()))
    want = expected_of(c)
    assert (out == want) is True, c["id"]  # bool only: no multi-MB diff dumps


@slow_guard
@pytest.mark.parametrize("c", INTERNAL_JSON, ids=[c["id"] for c in INTERNAL_JSON])
def test_json_case(c: dict[str, Any]) -> None:
    original = copy.deepcopy(c["input"])
    assert redact_json(c["input"], c.get("secrets", ())) == c["expected"]
    assert c["input"] == original  # input is not mutated


@pytest.fixture
def ops_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turn the internal OPS hook on (it is off by default; ``OPS.enabled`` switches it on)."""
    monkeypatch.setattr(_redact.OPS, "enabled", True, raising=False)


def _ops(s: str, secrets: Any = ()) -> int:
    _redact.OPS.count = 0
    redact_text(s, secrets)
    return int(_redact.OPS.count)


@slow_guard
@pytest.mark.parametrize("c", GENERATED, ids=[c["id"] for c in GENERATED])
def test_linear_time_by_operation_count(c: dict[str, Any], ops_on: None) -> None:
    g = c["generate"]
    full = expand(g)
    half = expand(g, g["times"] // 2)
    secrets = c.get("secrets", ())
    n_full = _ops(full, secrets)
    n_half = _ops(half, secrets)
    assert n_half > 0
    assert n_full <= 64 * len(full)
    assert n_full / n_half <= 2.2


# ---- end to end through error mapping ----------------------------------------------------------


def make() -> EmailAwesome:
    return EmailAwesome(api_key=KEY, _sleep=lambda _s: None, _random=lambda: 0.0)


def fail(response: httpx.Response, **kw: Any) -> EmailAwesomeError:
    with respx.mock() as router:
        router.post(CREATE_URL).mock(return_value=response)
        with make() as client, pytest.raises(EmailAwesomeError) as info:
            client.validations.create("sent@sent.test", **kw)
    return info.value


def surfaces(err: BaseException) -> list[str]:
    out = [str(err), repr(err), json.dumps(getattr(err, "body", None), default=str)]
    out += [str(m) for m in getattr(err, "messages", [])]
    out += [json.dumps(getattr(err, "body", None), ensure_ascii=True, default=str)]
    seen: set[int] = set()
    link = err.__cause__ or err.__context__
    while link is not None and id(link) not in seen:  # cause chain (__cause__, __context__)
        seen.add(id(link))
        out += [str(link), repr(link)]
        link = link.__cause__ or link.__context__
    return out


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def _check_surfaces(err: EmailAwesomeError, derived: str | None, *, body: Any = None) -> None:
    """No leak on any surface; "[EMAIL]" required only where the derived text contains it."""
    for s in surfaces(err):
        assert LEAK.search(s) is None
    if derived is not None and "[EMAIL]" in derived:
        assert "[EMAIL]" in str(err)
        assert "[EMAIL]" in repr(err)


def _derived_json_text(body: Any) -> str | None:
    """Step 8 for a decoded JSON body: first KnownErrors message, else top-level string message."""
    if isinstance(body, dict):
        errors = body.get("errors")
        if isinstance(errors, list) and errors and isinstance(errors[0], dict):
            m = errors[0].get("message")
            if isinstance(m, str) and m:
                return m
        m = body.get("message")
        if isinstance(m, str) and m:
            return m
    return None


def _expect_message(err: EmailAwesomeError, text: str | None) -> None:
    text = text[:CAP] if text else None
    assert (str(err) == ("HTTP 400" if text is None else f"HTTP 400: {text}")) is True
    assert (err.messages == ([] if text is None else [text])) is True  # type: ignore[attr-defined]


@slow_guard
@pytest.mark.parametrize("c", PLAIN_TEXT, ids=[c["id"] for c in PLAIN_TEXT])
def test_every_text_case_end_to_end(c: dict[str, Any]) -> None:
    text, want = input_of(c), expected_of(c)
    # KnownErrors message and key (always a JSON body, so never ambiguous): the body is never
    # truncated, the message text is capped.
    body = {"errors": [{"code": "BAD", "message": text}], "uuid": "req-1", text: "v"}
    err = fail(httpx.Response(400, json=body))
    _expect_message(err, want or None)
    assert (
        err.body  # type: ignore[attr-defined]
        == {"errors": [{"code": "BAD", "message": want}], "uuid": "req-1", want: "v"}
    ) is True
    assert err.codes == ["BAD"]  # type: ignore[attr-defined]
    assert err.request_id == "req-1"  # type: ignore[attr-defined]
    _check_surfaces(err, want[:CAP])
    # plain-text body (a text that happens to parse as JSON is a JSON body, not plain text)
    if _is_json(text):
        return
    err = fail(
        httpx.Response(400, content=text.encode("utf-8"), headers={"content-type": "text/plain"})
    )
    _expect_message(err, want or None)
    assert (err.body == want[:CAP]) is True  # type: ignore[attr-defined]  # step 8: plain text capped
    _check_surfaces(err, want[:CAP])


@slow_guard
@pytest.mark.parametrize("c", PLAIN_JSON, ids=[c["id"] for c in PLAIN_JSON])
def test_every_json_case_end_to_end(c: dict[str, Any]) -> None:
    err = fail(httpx.Response(400, json=c["input"]))
    assert (err.body == c["expected"]) is True  # type: ignore[attr-defined]
    assert err.http_status == 400  # type: ignore[attr-defined]
    derived = _derived_json_text(c["expected"])
    _expect_message(err, derived)
    _check_surfaces(err, derived[:CAP] if derived else None)


def _map(response: httpx.Response, c: dict[str, Any]) -> EmailAwesomeError:
    """The error-mapping entry point with the case's secrets."""
    secrets: list[str] = list(c["secrets"])
    if c["id"].startswith("secret-api-key-"):
        return error_from_response(response, secrets[0], secrets=secrets[1:])
    return error_from_response(response, None, secrets=secrets)


@slow_guard
@pytest.mark.parametrize("c", WITH_SECRETS, ids=[c["id"] for c in WITH_SECRETS])
def test_every_secrets_case_end_to_end(c: dict[str, Any]) -> None:
    if c["kind"] == "json":
        err = _map(httpx.Response(400, json=c["input"]), c)
        assert (err.body == c["expected"]) is True  # type: ignore[attr-defined]
        return
    text, want = input_of(c), expected_of(c)
    body = {"errors": [{"code": "BAD", "message": text}], "uuid": "req-1", text: "v"}
    err = _map(httpx.Response(400, json=body), c)
    _expect_message(err, want or None)
    assert (
        err.body  # type: ignore[attr-defined]
        == {"errors": [{"code": "BAD", "message": want}], "uuid": "req-1", want: "v"}
    ) is True
    if _is_json(text):
        return
    err = _map(
        httpx.Response(400, content=text.encode("utf-8"), headers={"content-type": "text/plain"}),
        c,
    )
    _expect_message(err, want or None)
    assert (err.body == want[:CAP]) is True  # type: ignore[attr-defined]


def _echo_error(echoed: str, headers: dict[str, str]) -> EmailAwesomeError:
    body = {"errors": [{"code": "c", "message": f"saw {echoed} here"}], "uuid": "u"}
    return fail(httpx.Response(400, json=body), callback=Callback(url=CB_URL, headers=headers))


@slow_guard
def test_step6_order_header_value_spanning_the_at_sign() -> None:
    # emails first: the whole token is [EMAIL]; secrets first would give "john.[REDACTED].com"
    err = _echo_error("john.smith@corp.com", {"X-Auth": "smith@corp"})
    assert str(err) == "HTTP 400: saw [EMAIL] here"
    for s in surfaces(err):
        assert "[REDACTED]" not in s
        assert "john" not in s
        assert "smith" not in s


@slow_guard
def test_step6_secrets_longest_first() -> None:
    err = _echo_error("abcdefgh", {"X-A": "abcd", "X-B": "abcdefgh"})
    assert str(err) == "HTTP 400: saw [REDACTED] here"
    err = _echo_error("abcdefgh", {"X-B": "abcdefgh", "X-A": "abcd"})
    assert str(err) == "HTTP 400: saw [REDACTED] here"
    for s in surfaces(err):
        assert "efgh" not in s


@slow_guard
@pytest.mark.parametrize("headers", [{"X-User": "smith"}, {"X-User": "john"}, {"X-Tenant": "corp"}])
def test_step6_emails_redacted_before_secrets(headers: dict[str, str]) -> None:
    body = {
        "size": 1,
        "uuid": "u",
        "errors": [{"code": "c", "message": "Invalid email john.smith@corp.com", "trace": "t"}],
    }
    err = fail(httpx.Response(400, json=body), callback=Callback(url=CB_URL, headers=headers))
    assert str(err) == "HTTP 400: Invalid email [EMAIL]"
    for s in surfaces(err):
        for fragment in ("john", "corp.com", "smith"):
            assert fragment not in s


@slow_guard
def test_step6_short_secrets_skipped_and_structured_fields_intact() -> None:
    body = {
        "size": 1,
        "uuid": "1f0c-aaaa-bbbb",
        "errors": [{"code": "E1001", "message": "john.smith@corp.com bad tok_long_secret (v1)"}],
    }
    headers = {"X-Api-Version": "1", "X-Flag": "on", "X-Long": "tok_long_secret"}
    err = fail(httpx.Response(400, json=body), callback=Callback(url=CB_URL, headers=headers))
    assert str(err) == "HTTP 400: [EMAIL] bad [REDACTED] (v1)"
    assert err.request_id == "1f0c-aaaa-bbbb"  # type: ignore[attr-defined]
    assert err.codes == ["E1001"]  # type: ignore[attr-defined]


@slow_guard
@pytest.mark.parametrize("secret", ["s3cret:abc@def", "user:pass@host"])
def test_t020_regression_header_value_that_is_an_email_token(secret: str) -> None:
    def echo(request: httpx.Request) -> httpx.Response:
        # The SDK sends callback headers inside the JSON body, not as HTTP headers.
        echoed = json.loads(request.content)["results_callback"]["headers"]["X-Auth"]
        return httpx.Response(
            400,
            json={
                "errors": [{"code": "BAD", "message": f"rejected {echoed} here"}],
                "uuid": "u-1",
                "debug": {"hdr": echoed},
            },
        )

    with respx.mock() as router:
        router.post(CREATE_URL).mock(side_effect=echo)
        with make() as client, pytest.raises(EmailAwesomeError) as info:
            client.validations.create(
                "jane@example.com", callback=Callback(url=CB_URL, headers={"X-Auth": secret})
            )
    err = info.value
    assert str(err) == "HTTP 400: rejected [EMAIL] here"
    assert err.body == {  # type: ignore[attr-defined]
        "errors": [{"code": "BAD", "message": "rejected [EMAIL] here"}],
        "uuid": "u-1",
        "debug": {"hdr": "[EMAIL]"},
    }
    for s in surfaces(err):
        for fragment in secret.replace("@", ":").split(":"):
            assert fragment not in s
        assert "[REDACTED]" not in s


# --- secrets are matched as given AND after step-1 decode + NFC (step 6) ----------

_NFD_HDR = "Café-7f3a9c"  # "Café-7f3a9c" decomposed
_ESC_HDR = "k\\u0065y-secret"  # literal backslash-u-0-0-6-5 in the header value
_NFD_KEY = "ea_live_Café_0123456789"


def _echo_failure(
    echoed: str, mode: str, *, key: str = KEY, headers: dict[str, str] | None = None
) -> EmailAwesomeError:
    text = f"rejected {echoed} here"
    if mode == "text":
        response = httpx.Response(400, text=text)
    else:
        response = httpx.Response(400, json={"errors": [{"code": "BAD", "message": text}]})
    with respx.mock() as router:
        router.post(CREATE_URL).mock(return_value=response)
        client = EmailAwesome(api_key=key, _sleep=lambda _s: None, _random=lambda: 0.0)
        with client, pytest.raises(EmailAwesomeError) as info:
            cb = Callback(url=CB_URL, headers=headers) if headers is not None else None
            client.validations.create("sent@sent.test", callback=cb)
    return info.value


def _assert_redacted(err: EmailAwesomeError, mode: str, *forbidden: str) -> None:
    assert str(err) == "HTTP 400: rejected [REDACTED] here"
    assert err.messages == ["rejected [REDACTED] here"]  # type: ignore[attr-defined]
    if mode == "text":
        assert err.body == "rejected [REDACTED] here"  # type: ignore[attr-defined]
    else:
        assert err.body == {  # type: ignore[attr-defined]
            "errors": [{"code": "BAD", "message": "rejected [REDACTED] here"}]
        }
    for s in surfaces(err):
        for bad in forbidden:
            assert bad not in s


@pytest.mark.parametrize("mode", ["text", "json"])
def test_t072_nfd_header_value_echoed_is_redacted(mode: str) -> None:
    err = _echo_failure(_NFD_HDR, mode, headers={"X-Auth": _NFD_HDR})
    _assert_redacted(err, mode, "7f3a9c", "Caf")


@pytest.mark.parametrize("mode", ["text", "json"])
def test_t072_nfc_echo_of_an_nfd_header_value_is_redacted(mode: str) -> None:
    err = _echo_failure("Café-7f3a9c", mode, headers={"X-Auth": _NFD_HDR})
    _assert_redacted(err, mode, "7f3a9c")


@pytest.mark.parametrize("mode", ["text", "json"])
def test_t072_header_value_with_literal_u_escape_echoed_decoded_is_redacted(mode: str) -> None:
    err = _echo_failure("key-secret", mode, headers={"X-Auth": _ESC_HDR})
    _assert_redacted(err, mode, "key-secret", "secret")


@pytest.mark.parametrize("echoed", [_NFD_KEY, "ea_live_Caf\u00e9_0123456789"])
def test_t072_nfd_api_key_form_is_redacted(echoed: str) -> None:
    # The client rejects non-ASCII API keys (ConfigurationError), so the key form is exercised
    # at the redaction boundary, where the key is passed as a secret like any other.
    text = f"rejected {echoed} here"
    assert redact_text(text, [_NFD_KEY]) == "rejected [REDACTED] here"
    assert redact_json({"errors": [{"message": text}]}, [_NFD_KEY]) == {
        "errors": [{"message": "rejected [REDACTED] here"}]
    }


@pytest.mark.parametrize("mode", ["text", "json"])
@pytest.mark.parametrize(
    ("header", "echoed"),
    [
        ("\\u0065\\u0066", "ef"),  # raw form is 12 chars, decoded form "ef" is under 4
        ("éab", "éab"),  # NFC form "éab" is 3 characters
    ],
)
def test_t072_forms_shorter_than_four_characters_are_not_redacted(
    mode: str, header: str, echoed: str
) -> None:
    err = _echo_failure(echoed, mode, headers={"X-Auth": header})
    assert str(err) == f"HTTP 400: rejected {echoed} here"
    assert err.messages == [f"rejected {echoed} here"]  # type: ignore[attr-defined]
    for s in surfaces(err):
        assert "[REDACTED]" not in s
