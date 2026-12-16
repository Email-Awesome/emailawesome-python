"""Redaction of secrets echoed back in JSON-escaped form.

Each secret (the API key and every callback header value) is matched in three forms: as given,
after decoding ``\\uXXXX`` escapes and NFC normalisation, and after that normalisation of its JSON
escaping (the same text ``JSON.stringify`` would produce, without the surrounding quotes). An error
body that looks like JSON but fails to parse is redacted as plain text, so a header value that
holds a quote, a backslash or a control character appears there in escaped form and must still be
redacted. The same cases are covered in the Node and Java SDKs.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
import respx

from emailawesome import Callback, EmailAwesome, EmailAwesomeError
from emailawesome._redact import redact_text

KEY = "ea_live_SECRET_0123456789"
BASE = "https://api.emailawesome.com"
CREATE_URL = f"{BASE}/api/validations/email_validation"
CB_URL = "https://hooks.example.com/cb"

TRUNC = '{"errors":[{"message":"bad '
WANT = f"{TRUNC}[REDACTED]"


def run(header: str, response: str, key: str = KEY) -> EmailAwesomeError:
    with respx.mock() as router:
        router.post(CREATE_URL).mock(
            return_value=httpx.Response(
                400,
                content=response.encode("utf-8", "surrogatepass"),
                headers={"content-type": "application/json"},
            )
        )
        client = EmailAwesome(api_key=key, _sleep=lambda _s: None, _random=lambda: 0.0)
        with client, pytest.raises(EmailAwesomeError) as info:
            client.validations.create(
                "bob@acme.com", callback=Callback(url=CB_URL, headers={"X-Token": header})
            )
    return info.value


def surfaces(err: BaseException) -> list[str]:
    body = getattr(err, "body", None)
    return [
        str(err),
        repr(err),
        json.dumps(getattr(err, "messages", [])),
        body if isinstance(body, str) else json.dumps(body, default=str),
        json.dumps(body, ensure_ascii=True, default=str),
    ]


def assert_redacted(err: EmailAwesomeError, want: str, *leaked: str) -> None:
    assert str(err) == f"HTTP 400: {want}"
    assert err.messages == [want]  # type: ignore[attr-defined]
    assert err.body == want  # type: ignore[attr-defined]
    for s in surfaces(err):
        for bad in leaked:
            assert bad not in s


def test_header_value_with_double_quote() -> None:
    err = run('ab"cd-secret', f"{TRUNC}ab" + '\\"' + "cd-secret")
    assert_redacted(err, WANT, "cd-secret")


def test_header_value_with_backslash() -> None:
    err = run("C:\\tok\\x", f"{TRUNC}C:\\\\tok\\\\x")
    assert_redacted(err, WANT, "tok")


def test_header_value_with_tab() -> None:
    err = run("ab\tcd-secret", f"{TRUNC}ab\\tcd-secret")
    assert_redacted(err, WANT, "cd-secret")


def test_header_value_with_newline() -> None:
    err = run("ab\ncd-secret", f"{TRUNC}ab\\ncd-secret")
    assert_redacted(err, WANT, "cd-secret")


def test_header_value_with_control_character_as_u001f() -> None:
    err = run("ab\x1fcd-secret", f"{TRUNC}ab\\u001fcd-secret")
    assert_redacted(err, WANT, "cd-secret")


def test_api_key_with_backslash_echoed_json_escaped() -> None:
    key = "ea_key\\SECRET_123456"
    err = run("unrelated-value", f"{TRUNC}ea_key\\\\SECRET_123456", key)
    assert str(err) == f"HTTP 400: {WANT}"
    assert err.body == WANT  # type: ignore[attr-defined]
    for s in surfaces(err):
        assert "SECRET_123456" not in s


def test_body_made_unparseable_by_over_limit_number() -> None:
    # Python's int max-str-digits default is 4300, so the number needs more than that many digits
    # for json.loads to raise; the escaped echo must then be redacted as plain text.
    prefix = '{"n":' + "1" * 4301 + ',"errors":[{"code":"c","message":"bad header '
    err = run('ab"cd-secret', prefix + 'ab\\"cd-secret"}]}')
    assert_redacted(err, prefix + '[REDACTED]"}]}', "cd-secret")


def test_every_form_under_four_characters_is_skipped() -> None:
    err = run("ab", f"{TRUNC}ab")
    assert str(err) == f"HTTP 400: {TRUNC}ab"
    assert err.messages == [f"{TRUNC}ab"]  # type: ignore[attr-defined]
    assert err.body == f"{TRUNC}ab"  # type: ignore[attr-defined]


def test_raw_a_quote_b_is_redacted_when_escaped_form_is_four_characters() -> None:
    # raw `a"b` (3) is skipped; escaped `a\"b` (4) is matched
    err = run('a"b', f"{TRUNC}a" + '\\"' + "b")
    assert str(err) == f"HTTP 400: {WANT}"
    assert err.messages == [WANT]  # type: ignore[attr-defined]
    assert err.body == WANT  # type: ignore[attr-defined]


def test_raw_a_quote_with_both_forms_under_four_is_not_redacted() -> None:
    # raw `a"` (2) and escaped `a\"` (3): nothing is redacted
    body = f'{TRUNC}a\\" here'
    err = run('a"', body)
    assert str(err) == f"HTTP 400: {body}"
    assert err.messages == [body]  # type: ignore[attr-defined]
    assert err.body == body  # type: ignore[attr-defined]


def test_guard_parsed_json_body_still_redacts_decoded_value() -> None:
    body = json.dumps({"errors": [{"code": "BAD", "message": 'bad ab"cd-secret'}]})
    err = run('ab"cd-secret', body)
    assert str(err) == "HTTP 400: bad [REDACTED]"
    assert err.messages == ["bad [REDACTED]"]  # type: ignore[attr-defined]
    for s in surfaces(err):
        assert "cd-secret" not in s


# --- forms are matched after step-1 decoding and NFC (step 6 clarification) -------------------


def test_quote_and_control_character_without_short_escape() -> None:
    err = run('ab"cd\x01-secret', f"{TRUNC}ab" + '\\"' + "cd\\u0001-secret")
    assert_redacted(err, WANT, "-secret")


def test_secret_with_literal_backslash_u_0041_echoed_escaped() -> None:
    err = run("x\\u0041yz-secret", f"{TRUNC}x\\\\u0041yz-secret")
    assert_redacted(err, WANT, "yz-secret")


def test_nfd_header_value_with_quote_echoed_escaped() -> None:
    nfd = "Cafe\u0301"
    err = run(f'{nfd}"-7f3a9c', f"{TRUNC}{nfd}" + '\\"' + "-7f3a9c")
    assert_redacted(err, WANT, "7f3a9c")


def test_nfc_echo_of_nfd_header_value_with_quote_echoed_escaped() -> None:
    err = run('Cafe\u0301"-7f3a9c', f"{TRUNC}Caf\u00e9" + '\\"' + "-7f3a9c")
    assert_redacted(err, WANT, "7f3a9c")


def test_lone_surrogate_echoed_as_lowercase_escape() -> None:
    # The client cannot send a lone surrogate (UTF-8 request encoding raises), so this goes
    # through the redactor directly.
    assert redact_text(f"{TRUNC}tok\\ud800en-secret", ["tok\ud800en-secret"]) == WANT


# The client rejects quote/control characters in an API key (it is sent as an HTTP header), so
# these go through the redactor directly.


def test_redactor_api_key_with_quote_and_control_character() -> None:
    key = 'ea"key\x01SECRET_123456'
    assert redact_text(f"{TRUNC}ea" + '\\"' + "key\\u0001SECRET_123456", [key]) == WANT


def test_redactor_secret_with_literal_backslash_u_0041() -> None:
    assert redact_text(f"{TRUNC}x\\\\u0041yz-secret", ["x\\u0041yz-secret"]) == WANT


@pytest.mark.parametrize(
    ("secret", "echoed"),
    [
        ('ab"cd-secret', 'ab\\"cd-secret'),
        ("C:\\tok\\x", "C:\\\\tok\\\\x"),
        ("a\bb\fc-secret", "a\\bb\\fc-secret"),
        ("a\rb-secret", "a\\rb-secret"),
        ("tok\ud800en-secret", "tok\\ud800en-secret"),
        ("a\U0001f600b-secret", "a\U0001f600b-secret"),  # valid pair left unchanged (raw guard)
    ],
)
def test_redactor_json_escaping_matches_json_stringify(secret: str, echoed: str) -> None:
    out: Any = redact_text(f"{TRUNC}{echoed}", [secret])
    assert out == WANT


# A secret that needs JSON escaping (quote, backslash, U+0001), echoed escaped in an error body
# that is not valid JSON, is redacted on every surface.

NEEDS_ESCAPING = 'ab"cd\\ef\x01gh-secret'
ESCAPED_ECHO = 'ab\\"cd\\\\ef\\u0001gh-secret'


def test_header_value_needing_quote_backslash_and_u0001_escaping_end_to_end() -> None:
    err = run(NEEDS_ESCAPING, f"{TRUNC}{ESCAPED_ECHO}")
    assert_redacted(err, WANT, "cd", "gh-secret", "u0001")


def test_same_secret_echoed_raw_and_escaped_in_one_body() -> None:
    err = run(NEEDS_ESCAPING, f"{TRUNC}{ESCAPED_ECHO} then {NEEDS_ESCAPING}")
    want = f"{WANT} then [REDACTED]"
    assert str(err) == f"HTTP 400: {want}"
    assert err.body == want  # type: ignore[attr-defined]
    for s in surfaces(err):
        assert "gh-secret" not in s


@pytest.mark.parametrize("echo", ["\\ud800", "\\uD800"])
def test_lone_surrogate_echo_in_either_hex_case_through_the_redactor(echo: str) -> None:
    assert redact_text(f"{TRUNC}tok{echo}en-secret", ["tok\ud800en-secret"]) == WANT


def test_redactor_secret_needing_every_kind_of_escaping() -> None:
    assert redact_text(f"{TRUNC}{ESCAPED_ECHO}", [NEEDS_ESCAPING]) == WANT
