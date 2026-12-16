"""Cross-SDK redaction hardening, data-model.md "Cross-SDK decisions for the
follow-ups". Cases that already hold in Python are kept as guards; the rest pin the
newer rules. Items: case-insensitive and percent-encoded secrets,
under-4 skip by code points, no secret match inside an inserted placeholder, ``messages`` for
errors[] without a message, deep JSON never truncated, honest OPS counting with secrets, download
link query values redacted and the link-host error body capped at 64 KiB, huge-integer fallback.
"""

from __future__ import annotations

import gzip
import json
import sys
import zlib
from typing import Any
from urllib.parse import quote

import httpx
import pytest
import respx
from _lists_server import StubServer, reply_bytes, reply_json

from emailawesome import Callback, EmailAwesome, EmailAwesomeError, _redact
from emailawesome._redact import redact_json, redact_text

KEY = "ea_live_SECRET_0123456789"
BASE = "https://api.emailawesome.com"
CREATE_URL = f"{BASE}/api/validations/email_validation"


def fail(
    response: httpx.Response, key: str = KEY, headers: dict[str, str] | None = None
) -> EmailAwesomeError:
    with respx.mock() as router:
        router.post(CREATE_URL).mock(return_value=response)
        client = EmailAwesome(api_key=key, _sleep=lambda _s: None, _random=lambda: 0.0)
        cb = Callback(url="https://hooks.example.com/cb", headers=headers) if headers else None
        with client, pytest.raises(EmailAwesomeError) as info:
            client.validations.create("sent@sent.test", callback=cb)
    return info.value


def text_response(status: int, text: str) -> httpx.Response:
    return httpx.Response(
        status, content=text.encode("utf-8"), headers={"content-type": "text/plain"}
    )


# 1. case-insensitive matching and the percent-encoded API key (guards) -------------------------


def test_secret_matching_is_case_insensitive() -> None:
    assert redact_text("tok ABCDEFGH-secret end", ["abcdefgh-SECRET"]) == "tok [REDACTED] end"


def test_header_value_is_matched_case_insensitively_end_to_end() -> None:
    err = fail(text_response(400, "bad Abc-Secret-77 here"), headers={"X-T": "aBC-sECRET-77"})
    assert str(err) == "HTTP 400: bad [REDACTED] here"


@pytest.mark.parametrize("echo", ["ea_live%2FSECRET%2B0123", "ea_live%2fsecret%2b0123"])
def test_percent_encoded_api_key_is_redacted(echo: str) -> None:
    key = "ea_live/SECRET+0123"
    assert quote(key, safe="") == "ea_live%2FSECRET%2B0123"
    err = fail(text_response(400, f"bad {echo} end"), key=key)
    assert str(err) == "HTTP 400: bad [REDACTED] end"
    assert err.body == "bad [REDACTED] end"  # type: ignore[attr-defined]


# 2. under-4 skip counts code points ------------------------------------------------------------


def test_two_emoji_secret_is_under_four_code_points_and_skipped() -> None:
    assert redact_text("a \U0001f600\U0001f600 b", ["\U0001f600\U0001f600"]) == (
        "a \U0001f600\U0001f600 b"
    )


def test_three_emoji_secret_is_still_skipped() -> None:
    assert redact_text("a \U0001f600\U0001f600\U0001f600 b", ["\U0001f600" * 3]) == (
        "a \U0001f600\U0001f600\U0001f600 b"
    )


def test_four_code_point_emoji_secret_is_redacted() -> None:
    assert redact_text("a " + "\U0001f600" * 4 + " b", ["\U0001f600" * 4]) == "a [REDACTED] b"


# 3. never match a secret inside an inserted placeholder ------------------------------------------


def test_secret_inside_redacted_placeholder_leaves_it_alone() -> None:
    out = redact_text(
        "k ea_live_SECRET_0123456789 and EDACTE", ["EDACTE", "ea_live_SECRET_0123456789"]
    )
    assert out == "k [REDACTED] and [REDACTED]"


def test_secret_inside_email_placeholder_leaves_it_alone() -> None:
    assert redact_text("mail bob@x.com MAIL", ["MAIL"]) == "[REDACTED] [EMAIL] [REDACTED]"


def test_header_value_mail_does_not_alter_email_placeholder_end_to_end() -> None:
    err = fail(text_response(400, "bad bob@x.com end"), headers={"X-T": "MAIL"})
    assert str(err) == "HTTP 400: bad [EMAIL] end"
    assert err.messages == ["bad [EMAIL] end"]  # type: ignore[attr-defined]
    assert err.body == "bad [EMAIL] end"  # type: ignore[attr-defined]


def test_header_value_edact_leaves_the_redacted_placeholder_intact_end_to_end() -> None:
    err = fail(text_response(400, f"bad {KEY} end"), headers={"X-T": "EDACTE"})
    assert str(err) == "HTTP 400: bad [REDACTED] end"
    assert err.body == "bad [REDACTED] end"  # type: ignore[attr-defined]


# 4. messages: top-level message when errors[] has no non-empty message --------------------------


@pytest.mark.parametrize(
    "errors",
    [[{"code": "X"}], [{"code": "X", "message": ""}], [{"message": 5}, "str", None]],
)
def test_messages_is_top_level_message_when_errors_have_none(errors: list[Any]) -> None:
    body = {"errors": errors, "message": "top level"}
    err = fail(httpx.Response(400, json=body))
    assert err.messages == ["top level"]  # type: ignore[attr-defined]
    assert str(err) == "HTTP 400: top level"


def test_messages_prefers_errors_over_top_level() -> None:
    body = {"errors": [{"message": ""}, {"message": "second"}], "message": "top"}
    err = fail(httpx.Response(400, json=body))
    assert err.messages == ["second"]  # type: ignore[attr-defined]
    assert str(err) == "HTTP 400: top"


def test_messages_empty_without_any_message() -> None:
    err = fail(httpx.Response(400, json={"errors": [{"code": "X"}]}))
    assert err.messages == []  # type: ignore[attr-defined]
    assert str(err) == "HTTP 400"


# 5. deep JSON ------------------------------------------------------------------------------------


def nested(depth: int, leaf: Any) -> Any:
    value = leaf
    for _ in range(depth):
        value = {"a": value}
    return value


def descend(value: Any, depth: int) -> Any:
    for _ in range(depth):
        assert isinstance(value, dict)
        assert list(value) == ["a"]
        value = value["a"]
    return value


@pytest.mark.parametrize("depth", [65, 66, 100, 200, 900])
def test_redact_json_keeps_deep_structure_and_redacts_the_leaf(depth: int) -> None:
    out = redact_json(nested(depth, "bob@x.com"))
    assert descend(out, depth) == "[EMAIL]"


def test_redact_json_redacts_a_secret_at_depth_200_and_a_key() -> None:
    value = nested(200, {"k bob@x.com": "ea_live_SECRET_0123456789"})
    out = redact_json(value, [KEY])
    assert descend(out, 200) == {"k [EMAIL]": "[REDACTED]"}


def test_redact_json_redacts_list_nesting_at_depth_200() -> None:
    value: Any = "bob@x.com"
    for _ in range(200):
        value = [value]
    out = redact_json(value)
    for _ in range(200):
        assert isinstance(out, list)
        assert len(out) == 1
        out = out[0]
    assert out == "[EMAIL]"


def test_200_level_error_body_keeps_structure_end_to_end() -> None:
    raw = '{"a":' * 200 + '"bob@x.com"' + "}" * 200
    err = fail(
        httpx.Response(400, content=raw.encode(), headers={"content-type": "application/json"})
    )
    assert descend(err.body, 200) == "[EMAIL]"  # type: ignore[attr-defined]
    assert str(err) == "HTTP 400"


def test_100000_level_body_does_not_crash() -> None:
    raw = "[" * 100_000 + '"bob@x.com"' + "]" * 100_000
    err = fail(
        httpx.Response(400, content=raw.encode(), headers={"content-type": "application/json"})
    )
    body = err.body  # type: ignore[attr-defined]
    assert isinstance(body, str)  # plain-text fallback, capped
    assert len(body) <= 65_536
    assert "@" not in body
    assert "@" not in str(err)
    assert "@" not in repr(err)


def test_100000_level_body_with_leading_email_is_redacted() -> None:
    raw = "bob@x.com " + "[" * 100_000 + "]" * 100_000
    err = fail(
        httpx.Response(400, content=raw.encode(), headers={"content-type": "application/json"})
    )
    body = err.body  # type: ignore[attr-defined]
    assert isinstance(body, str)
    assert body.startswith("[EMAIL] [[[")


# 6. OPS honesty with secrets ----------------------------------------------------------------------

SECRETS = [KEY, "Another-Secret-9", 'quo"te\\back']


@pytest.fixture
def ops_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turn the internal OPS hook on (off by default; ``OPS.enabled`` switches it on)."""
    monkeypatch.setattr(_redact.OPS, "enabled", True, raising=False)


def _ops(text: str, secrets: list[str]) -> int:
    _redact.OPS.count = 0
    redact_text(text, secrets)
    return int(_redact.OPS.count)


def _echo(times: int) -> str:
    return ("word " + KEY + ' another-secret-9 quo\\"te\\\\back, ') * times


def test_secret_replacement_is_counted(ops_on: None) -> None:
    text = _echo(2000)
    assert _ops(text, SECRETS) >= _ops(text, []) + len(text)


def test_replacements_are_counted_per_secret_form(ops_on: None) -> None:
    text = _echo(2000)
    one = _ops(text, [KEY])
    three = _ops(text, SECRETS)
    assert three > one


@pytest.mark.parametrize("secrets", [[KEY], SECRETS])
def test_linearity_bounds_hold_with_secrets_present(secrets: list[str], ops_on: None) -> None:
    full_text = _echo(4000)
    half_text = _echo(2000)
    n_full = _ops(full_text, secrets)
    n_half = _ops(half_text, secrets)
    assert n_half > 0
    assert n_full <= 64 * len(full_text)
    assert n_full / n_half <= 2.2


def test_linearity_with_many_adjacent_secret_hits(ops_on: None) -> None:
    text = "abcd" * 50_000
    n_full = _ops(text, ["abcd"])
    n_half = _ops(text[: len(text) // 2], ["abcd"])
    assert n_full >= len(text)
    assert n_full <= 64 * len(text)
    assert n_full / n_half <= 2.2


# 7. download link redaction and the 64 KiB cap on a link-host error body ----------------

SIG = "abcd1234efgh"
CRED = "AKIA1234EXAMPLE"
QUERY = f"X-Amz-Signature={SIG}&X-Amz-Credential={CRED}&X-Amz-Expires=900"


def _download_error(api: StubServer, link: StubServer, status: int, body: bytes, tmp: Any) -> Any:
    api.behavior = reply_json(201, {"id": "e-1", "download_link": f"{link.url}/e-1.csv?{QUERY}"})
    link.behavior = reply_bytes(status, body, "text/plain; charset=utf-8")
    client = EmailAwesome(
        api_key=KEY, base_url=api.url, _sleep=lambda _s: None, _random=lambda: 0.0
    )
    with client, pytest.raises(EmailAwesomeError) as info:
        client.lists.download("l-1", tmp / "o.csv")
    assert not (tmp / "o.csv").exists()
    return info.value


@pytest.fixture
def api() -> Any:
    server = StubServer()
    yield server
    server.close()


@pytest.fixture
def link() -> Any:
    server = StubServer()
    yield server
    server.close()


def test_link_host_error_redacts_the_links_query_values(
    api: StubServer, link: StubServer, tmp_path: Any
) -> None:
    echo = f"denied: X-Amz-Signature={SIG} credential {CRED} expires in 900s"
    err = _download_error(api, link, 403, echo.encode(), tmp_path)
    want = "denied: X-Amz-Signature=[REDACTED] credential [REDACTED] expires in 900s"
    assert err.messages == [want]
    assert err.body == want
    assert str(err) == "download link rejected (expired or invalid)"
    for surface in (
        str(err),
        repr(err),
        json.dumps(err.body),
        json.dumps(err.messages),
        str(err.request_id),
    ):
        assert SIG not in surface
        assert CRED not in surface


def test_link_host_error_redacts_the_json_escaped_echo(
    api: StubServer, link: StubServer, tmp_path: Any
) -> None:
    body = json.dumps({"message": f"bad signature {SIG}", "errors": [{"message": CRED}]})
    api.behavior = reply_json(201, {"id": "e-1", "download_link": f"{link.url}/e-1.csv?{QUERY}"})
    link.behavior = reply_bytes(403, body.encode(), "application/json")
    client = EmailAwesome(
        api_key=KEY, base_url=api.url, _sleep=lambda _s: None, _random=lambda: 0.0
    )
    with client, pytest.raises(EmailAwesomeError) as info:
        client.lists.download("l-1", tmp_path / "o.csv")
    err: Any = info.value
    assert err.body == {
        "message": "bad signature [REDACTED]",
        "errors": [{"message": "[REDACTED]"}],
    }
    assert err.messages == ["[REDACTED]"]


def test_link_host_error_redacts_a_percent_decoded_query_value(
    api: StubServer, link: StubServer, tmp_path: Any
) -> None:
    api.behavior = reply_json(
        201,
        {"id": "e-1", "download_link": f"{link.url}/e-1.csv?X-Amz-Credential=AKIA%2F2026%2Fs3req"},
    )
    link.behavior = reply_bytes(403, b"bad credential AKIA/2026/s3req here", "text/plain")
    client = EmailAwesome(
        api_key=KEY, base_url=api.url, _sleep=lambda _s: None, _random=lambda: 0.0
    )
    with client, pytest.raises(EmailAwesomeError) as info:
        client.lists.download("l-1", tmp_path / "o.csv")
    err: Any = info.value
    assert err.body == "bad credential [REDACTED] here"
    assert err.messages == ["bad credential [REDACTED] here"]
    assert str(err) == "download link rejected (expired or invalid)"
    assert "AKIA" not in str(err)
    assert "s3req" not in str(err)
    assert "AKIA" not in str(err.request_id)


def test_link_host_error_redacts_a_raw_percent_encoded_query_value(
    api: StubServer, link: StubServer, tmp_path: Any
) -> None:
    api.behavior = reply_json(
        201,
        {"id": "e-1", "download_link": f"{link.url}/e-1.csv?X-Amz-Credential=AKIA%2F2026%2Fs3req"},
    )
    link.behavior = reply_bytes(403, b"bad credential AKIA%2F2026%2Fs3req here", "text/plain")
    client = EmailAwesome(
        api_key=KEY, base_url=api.url, _sleep=lambda _s: None, _random=lambda: 0.0
    )
    with client, pytest.raises(EmailAwesomeError) as info:
        client.lists.download("l-1", tmp_path / "o.csv")
    err: Any = info.value
    assert err.body == "bad credential [REDACTED] here"
    assert err.messages == ["bad credential [REDACTED] here"]
    assert str(err) == "download link rejected (expired or invalid)"
    assert "AKIA" not in str(err)
    assert "s3req" not in str(err)
    assert "AKIA" not in str(err.request_id)


def test_link_host_error_body_is_read_up_to_exactly_64_kib(
    api: StubServer, link: StubServer, tmp_path: Any
) -> None:
    # D22: after the cut, the final partial token is dropped, but a truncated body with NO separator
    # is kept as is. The payload is therefore separator-free so the capped text stays whole.
    # "START-MARKER" is 12 bytes, then 40,000 two-byte characters. A read of exactly 65,536 bytes
    # holds the marker, 32,762 whole characters and no split byte: 12 + 32,762 characters. The
    # 65,536-character message cap alone would let all 40,013 through; reading less than 64 KiB
    # (or nothing) gives fewer than 32,774.
    err = _download_error(api, link, 500, b"START-MARKER" + "\u00e9".encode() * 40_000, tmp_path)
    assert err.body.startswith("START-MARKER\u00e9")
    assert str(err).startswith("HTTP 500: START-MARKER")
    assert err.messages[0].startswith("START-MARKER")
    assert 12 + 32_762 <= len(err.body) <= 12 + 32_762 + 1


def test_link_host_error_content_past_64_kib_is_never_read(
    api: StubServer, link: StubServer, tmp_path: Any
) -> None:
    # 33,000 two-byte characters (66,000 bytes) then the marker and the signature: both sit past
    # byte 65,536 but well inside the 65,536-character text cap: only the byte read cap hides them.
    # D22: separator-free after the marker so the no-separator truncation branch keeps the
    # capped text.
    body = b"START" + "\u00e9".encode() * 33_000 + b" PASTCAP " + SIG.encode()
    err = _download_error(api, link, 403, body, tmp_path)
    assert err.body.startswith("START\u00e9")
    assert "PASTCAP" not in err.body
    assert SIG not in err.body
    assert "PASTCAP" not in str(err)


def test_api_host_error_body_is_not_capped_at_64_kib_bytes() -> None:
    text = "é" * 40_000
    err = fail(text_response(400, text))
    assert err.body == text  # type: ignore[attr-defined]


# 8. huge-integer fallback ----------------


def test_4301_digit_number_falls_back_to_plain_text_and_is_redacted() -> None:
    digits = "1" * 4301
    raw = '{"errors": [{"message": "bob@x.com"}], "n": ' + digits + "}"
    err = fail(
        httpx.Response(400, content=raw.encode(), headers={"content-type": "application/json"})
    )
    want = '{"errors": [{"message": [EMAIL]}], "n": ' + digits + "}"
    assert err.body == want  # type: ignore[attr-defined]
    assert str(err) == f"HTTP 400: {want}"
    assert err.messages == [want]  # type: ignore[attr-defined]
    assert err.codes == []  # type: ignore[attr-defined]


def test_4301_digit_number_body_redacts_a_header_secret_too() -> None:
    raw = '{"n": ' + "1" * 4301 + ', "m": "tok-abcdef"}'
    err = fail(
        httpx.Response(400, content=raw.encode(), headers={"content-type": "application/json"}),
        headers={"X-T": "tok-abcdef"},
    )
    assert isinstance(err.body, str)  # type: ignore[attr-defined]
    assert "tok-abcdef" not in err.body  # type: ignore[attr-defined]
    assert err.body.endswith('"m": "[REDACTED]"}')  # type: ignore[attr-defined]


def test_4300_digit_number_still_parses_as_json() -> None:
    raw = '{"message": "ok", "n": ' + "1" * 4300 + "}"
    err = fail(
        httpx.Response(400, content=raw.encode(), headers={"content-type": "application/json"})
    )
    assert isinstance(err.body, dict)  # type: ignore[attr-defined]
    assert str(err) == "HTTP 400: ok"


# encodeURIComponent safe set (cross-SDK): unescaped A-Za-z0-9 - _ . ! ~ * ' ( ); rest UTF-8 %XX.
EUC_KEY = 'ea/live!(x)*\'~+k/"SECRET"'
EUC_UPPER = "ea%2Flive!(x)*'~%2Bk%2F%22SECRET%22"
EUC_LOWER = "ea%2flive!(x)*'~%2bk%2f%22secret%22"


@pytest.mark.parametrize("echo", [EUC_UPPER, EUC_LOWER])
def test_percent_encoded_api_key_uses_the_encode_uri_component_safe_set(echo: str) -> None:
    err = fail(text_response(400, f"bad {echo}_end"), key=EUC_KEY)
    assert str(err) == "HTTP 400: bad [REDACTED]_end"
    assert err.body == "bad [REDACTED]_end"  # type: ignore[attr-defined]


# Parity rulings ---------------------------------------------------------------------------
# 1. OPS hook: off by default, on through an internal hook, counts the placeholder pass ----------


def test_ops_hook_is_off_by_default_and_production_paths_do_not_count() -> None:
    assert _redact.OPS.enabled is False  # type: ignore[attr-defined]
    _redact.OPS.count = 0
    big = ("word " + KEY + ' another-secret-9 jo@hn.test quo\\"te\\\\back, ') * 20_000
    assert len(big) > 1_000_000
    redact_text(big, SECRETS)
    redact_json({"errors": [{"message": big}], big[:40]: "v"}, SECRETS)
    assert _redact.OPS.count == 0


def test_ops_hook_counts_when_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_redact.OPS, "enabled", True)  # raising: the hook must exist
    _redact.OPS.count = 0
    redact_text("saw abcd here", ["abcd"])
    assert _redact.OPS.count > 0


def test_ops_counts_the_placeholder_span_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_redact.OPS, "enabled", True)
    n = 5000
    base = "[EMAIL] " * n
    hit = base + "abcd"
    miss = base + "abce"
    _redact.OPS.count = 0
    redact_text(hit, ["abcd"])
    with_hit = _redact.OPS.count
    _redact.OPS.count = 0
    redact_text(miss, ["abcd"])
    without_hit = _redact.OPS.count
    # the extra pass over a text that holds placeholders is visited once per character
    assert with_hit - without_hit >= len(hit)


def test_ops_stays_linear_for_a_1_mb_case_with_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_redact.OPS, "enabled", True, raising=False)
    unit = "word " + KEY + " [EMAIL] another-secret-9 a@b.test "
    times = 1_048_576 // len(unit) + 1
    full, half = unit * times, unit * (times // 2)
    n_full = _ops(full, SECRETS)
    n_half = _ops(half, SECRETS)
    assert len(full) >= 1_048_576
    assert n_half > 0
    assert n_full <= 64 * len(full)
    assert n_full / n_half <= 2.2


# 2. D19: body nested deeper than 1,000 levels is plain text, still redacted ---------------------


def _deep_list_body(depth: int, leaf: str) -> bytes:
    return ("[" * depth + json.dumps(leaf) + "]" * depth).encode()


def test_d19_body_nested_1001_levels_is_plain_text_and_redacted() -> None:
    raw = _deep_list_body(1001, "jo@hn.test " + KEY)
    err = fail(
        httpx.Response(400, content=raw, headers={"content-type": "application/json"}),
    )
    assert isinstance(err.body, str)  # type: ignore[attr-defined]
    assert "@" not in err.body  # type: ignore[attr-defined]
    assert KEY not in err.body  # type: ignore[attr-defined]
    assert "[EMAIL]" in err.body or "[REDACTED]" in err.body  # type: ignore[attr-defined]


@pytest.mark.skipif(
    sys.version_info < (3, 12),
    reason="Python 3.11's JSON parser stops at the recursion limit, slightly below 1,000 levels",
)
def test_d19_body_nested_exactly_1000_levels_still_parses_as_json() -> None:
    raw = _deep_list_body(1000, "x " + KEY)
    err = fail(
        httpx.Response(400, content=raw, headers={"content-type": "application/json"}),
    )
    node: Any = err.body  # type: ignore[attr-defined]
    assert isinstance(node, list)
    for _ in range(999):
        assert isinstance(node, list) and len(node) == 1
        node = node[0]
    assert node == ["x [REDACTED]"]


# 3. D22: the final partial token of a cut link-host body is dropped ----------------------------


def test_d22_link_body_cut_inside_a_secret_drops_the_partial_token(
    api: StubServer, link: StubServer, tmp_path: Any
) -> None:
    # 65,530 bytes of "word " then the signature: the cut at 65,536 leaves "abcd12", a 6-char
    # prefix of the secret that is not itself a whole secret and would leak.
    body = b"word " * 13_106 + SIG.encode()
    err = _download_error(api, link, 403, body, tmp_path)
    assert "abcd" not in err.body
    assert "1234" not in err.body
    assert err.body.startswith("word word")
    assert err.body.rstrip().endswith("word")
    assert err.messages == [err.body]


def test_d22_link_body_cut_inside_an_email_drops_the_partial_token(
    api: StubServer, link: StubServer, tmp_path: Any
) -> None:
    body = b"word " * 13_106 + b"john.smith@example.com"
    err = _download_error(api, link, 403, body, tmp_path)
    assert "john" not in err.body
    assert err.body.rstrip().endswith("word")


def test_d22_a_link_body_below_the_cut_keeps_its_last_token(
    api: StubServer, link: StubServer, tmp_path: Any
) -> None:
    err = _download_error(api, link, 403, b"denied for now", tmp_path)
    assert err.body == "denied for now"


# 4. D32: first key's position kept when two keys redact to the same text ----------------------


def test_d32_colliding_keys_keep_the_first_position_and_the_later_value() -> None:
    out = redact_json({"a@b.test": 1, "mid": 2, "c@d.test": 3})
    assert list(out) == ["[EMAIL]", "mid"]
    assert out == {"[EMAIL]": 3, "mid": 2}


def test_d32_colliding_secret_keys_keep_the_first_position() -> None:
    out = redact_json({"xx-abcd": 1, "mid": 2, "yy-abcd": 3, "end": 4}, ["abcd"])
    assert list(out) == ["xx-[REDACTED]", "mid", "yy-[REDACTED]", "end"]
    out = redact_json({"abcd1": 1, "mid": 2, "abcd2": 3}, ["abcd1", "abcd2"])
    assert list(out) == ["[REDACTED]", "mid"]
    assert out["[REDACTED]"] == 3


def test_d32_end_to_end_body_key_order() -> None:
    body = {"first@x.test": 1, "uuid": "u", "second@y.test": 3, "errors": []}
    err = fail(httpx.Response(400, json=body))
    assert list(err.body) == ["[EMAIL]", "uuid", "errors"]  # type: ignore[attr-defined]
    assert err.body["[EMAIL]"] == 3  # type: ignore[attr-defined]
    assert json.dumps(err.body).startswith('{"[EMAIL]": 3, "uuid"')  # type: ignore[attr-defined]


# 5. D20: "+" in a link query value, redacted in both the "+" and the space forms -----------------


def _link_error(api: StubServer, link: StubServer, tmp: Any, query: str, echo: bytes) -> Any:
    api.behavior = reply_json(201, {"id": "e-1", "download_link": f"{link.url}/e-1.csv?{query}"})
    link.behavior = reply_bytes(403, echo, "text/plain; charset=utf-8")
    client = EmailAwesome(
        api_key=KEY, base_url=api.url, _sleep=lambda _s: None, _random=lambda: 0.0
    )
    with client, pytest.raises(EmailAwesomeError) as info:
        client.lists.download("l-1", tmp / "o.csv")
    return info.value


def test_d20_plus_in_a_link_query_value_is_redacted_in_plus_and_space_forms(
    api: StubServer, link: StubServer, tmp_path: Any
) -> None:
    echo = b"one tok+en99 two tok en99 three"
    err = _link_error(api, link, tmp_path, "sig=tok+en99", echo)
    assert err.body == "one [REDACTED] two [REDACTED] three"
    assert err.messages == ["one [REDACTED] two [REDACTED] three"]


def test_d20_percent_2b_in_a_link_query_value_is_redacted_in_every_form(
    api: StubServer, link: StubServer, tmp_path: Any
) -> None:
    echo = b"raw tok%2Ben99 plus tok+en99 space tok en99 end"
    err = _link_error(api, link, tmp_path, "sig=tok%2Ben99", echo)
    assert err.body == "raw [REDACTED] plus [REDACTED] space [REDACTED] end"
    assert "en99" not in str(err.messages)


# Parity rulings for the download link host -----------------------------------------


def test_d22_truncated_link_body_without_any_separator_is_kept_as_is(
    api: StubServer, link: StubServer, tmp_path: Any
) -> None:
    err = _download_error(api, link, 403, b"q" * 70_000, tmp_path)
    assert err.body == "q" * 65_536
    assert err.messages == ["q" * 65_536]


def test_d20_link_value_with_plus_is_redacted_in_its_encode_uri_component_echo(
    api: StubServer, link: StubServer, tmp_path: Any
) -> None:
    err = _link_error(
        api, link, tmp_path, "sig=ab+cd1x", b"one ab%2Bcd1x two ab+cd1x three ab cd1x"
    )
    assert err.body == "one [REDACTED] two [REDACTED] three [REDACTED]"
    assert "cd1x" not in str(err.messages)


def test_d20_link_value_with_percent_2b_is_redacted_in_its_space_echo(
    api: StubServer, link: StubServer, tmp_path: Any
) -> None:
    err = _link_error(api, link, tmp_path, "sig=ef%2Bgh2y", b"one ef gh2y two ef%2Bgh2y three")
    assert err.body == "one [REDACTED] two [REDACTED] three"
    assert "gh2y" not in str(err.messages)


# a link query value is a secret in five forms (parity with the Node SDK) --------


def _link_failure(
    api: StubServer,
    link: StubServer,
    tmp: Any,
    query: str,
    echo: bytes,
    status: int = 500,
    content_type: str = "text/plain; charset=utf-8",
) -> Any:
    api.behavior = reply_json(201, {"id": "e-1", "download_link": f"{link.url}/e-1.csv?{query}"})
    link.behavior = reply_bytes(status, echo, content_type)
    client = EmailAwesome(
        api_key=KEY, base_url=api.url, _sleep=lambda _s: None, _random=lambda: 0.0
    )
    with client, pytest.raises(EmailAwesomeError) as info:
        client.lists.download("l-1", tmp / "o.csv")
    return info.value


def _assert_nowhere(err: Any, fragments: list[str]) -> None:
    surfaces = [json.dumps(err.body), str(err), json.dumps(err.messages)]
    for surface in surfaces:
        for fragment in fragments:
            assert fragment not in surface


@pytest.mark.parametrize(
    ("query", "echo", "fragment", "status"),
    [
        ("sig=sig+a1b2", b"bad sig%2Ba1b2 end", "a1b2", 500),
        ("sig=ab+cd1x", b"bad ab%2Bcd1x end", "cd1x", 404),
        ("sig=ab/cd12", b"bad ab%2Fcd12 end", "cd12", 500),
    ],
)
def test_d20_form_5_encode_uri_component_echo_is_redacted(
    api: StubServer,
    link: StubServer,
    tmp_path: Any,
    query: str,
    echo: bytes,
    fragment: str,
    status: int,
) -> None:
    err = _link_failure(api, link, tmp_path, query, echo, status)
    assert err.body == "bad [REDACTED] end"
    assert err.messages == ["bad [REDACTED] end"]
    assert "[REDACTED]" in str(err)
    _assert_nowhere(err, [fragment])


_MIXED = "sig=ab%2Bcd+ef12"
_MIXED_FORMS = ["ab%2Bcd+ef12", "ab+cd+ef12", "ab+cd ef12", "ab cd ef12", "ab%2Bcd%2Bef12"]


def test_d20_mixed_value_is_redacted_in_each_of_its_five_forms_plain_text(
    api: StubServer, link: StubServer, tmp_path: Any
) -> None:
    echo = f"x {' / '.join(_MIXED_FORMS)} end".encode()
    err = _link_failure(api, link, tmp_path, _MIXED, echo, 500)
    assert err.body == "x [REDACTED] / [REDACTED] / [REDACTED] / [REDACTED] / [REDACTED] end"
    assert err.messages == [err.body]
    _assert_nowhere(err, ["ef12"])


def test_d20_mixed_value_is_redacted_in_each_of_its_five_forms_json_body(
    api: StubServer, link: StubServer, tmp_path: Any
) -> None:
    echo = json.dumps({"forms": _MIXED_FORMS, "note": "ok"}).encode()
    err = _link_failure(api, link, tmp_path, _MIXED, echo, 404, "application/json")
    assert err.body == {"forms": ["[REDACTED]"] * 5, "note": "ok"}
    _assert_nowhere(err, ["ef12"])


@pytest.mark.parametrize(
    "echo",
    [
        b"bad ab%zzcd12+xy / ab%zzcd12 xy end",
        b"bad ab%zzcd12+xy end",
        b"bad ab%zzcd12 xy end",
        b"bad ab%25zzcd12%2Bxy end",
    ],
)
def test_d20_malformed_percent_escape_is_redacted_without_error_or_blanking(
    api: StubServer, link: StubServer, tmp_path: Any, echo: bytes
) -> None:
    err = _link_failure(api, link, tmp_path, "sig=ab%zzcd12+xy", echo, 500)
    assert isinstance(err.body, str)
    assert err.body.startswith("bad [REDACTED]")
    assert err.body.endswith(" end")
    assert err.messages == [err.body]
    _assert_nowhere(err, ["cd12"])


def test_d22_link_body_of_64_kib_plus_100_x_without_separator_is_cut_at_the_limit(
    api: StubServer, link: StubServer, tmp_path: Any
) -> None:
    err = _download_error(api, link, 500, b"x" * (65_536 + 100), tmp_path)
    assert err.body == "x" * 65_536


# compressed link-host error bodies are cut on the DECODED size (D22) ---------


def _gzip(data: bytes) -> bytes:
    return gzip.compress(data)


def _zlib(data: bytes) -> bytes:
    return zlib.compress(data)


def _raw_deflate(data: bytes) -> bytes:
    deflater = zlib.compressobj(wbits=-15)
    return deflater.compress(data) + deflater.flush()


_ENCODINGS = [
    pytest.param("gzip", _gzip, id="gzip"),
    pytest.param("deflate", _zlib, id="deflate-zlib"),
    pytest.param("deflate", _raw_deflate, id="deflate-raw"),
]


def _compressed_failure(
    api: StubServer,
    link: StubServer,
    tmp: Any,
    status: int,
    encoding: str,
    wire: bytes,
) -> Any:
    api.behavior = reply_json(201, {"id": "e-1", "download_link": f"{link.url}/e-1.csv?sig={SIG}"})
    link.behavior = lambda seen, h: h.reply(
        status, wire, "text/plain; charset=utf-8", {"Content-Encoding": encoding}
    )
    client = EmailAwesome(
        api_key=KEY, base_url=api.url, _sleep=lambda _s: None, _random=lambda: 0.0
    )
    with client, pytest.raises(EmailAwesomeError) as info:
        client.lists.download("l-1", tmp / "o.csv")
    return info.value


@pytest.mark.parametrize("status", [500, 404])
@pytest.mark.parametrize(("encoding", "compress"), _ENCODINGS)
def test_compressed_link_body_cut_inside_the_signature_leaks_no_prefix(
    api: StubServer,
    link: StubServer,
    tmp_path: Any,
    status: int,
    encoding: str,
    compress: Any,
) -> None:
    # Decoded: 65,530 bytes of "word " + SIG + padding; the 64 KiB cut lands after "abcd12".
    decoded = b"word " * 13_106 + SIG.encode() + b" tail" * 50
    wire = compress(decoded)
    assert len(wire) < 2_000 and len(decoded) > 65_536
    err = _compressed_failure(api, link, tmp_path, status, encoding, wire)
    surfaces = [err.body, str(err), json.dumps(err.messages)]
    for surface in surfaces:
        for size in range(4, len(SIG) + 1):
            assert SIG[:size] not in surface
    assert err.body.startswith("word word")
    assert err.body.rstrip().endswith("word")
    assert err.messages == [err.body]


@pytest.mark.parametrize(("encoding", "compress"), _ENCODINGS)
def test_compressed_link_body_of_exactly_64_kib_keeps_its_last_whole_token(
    api: StubServer, link: StubServer, tmp_path: Any, encoding: str, compress: Any
) -> None:
    decoded = b"word " * 13_106 + b"abcdef"
    assert len(decoded) == 65_536
    err = _compressed_failure(api, link, tmp_path, 500, encoding, compress(decoded))
    assert err.body.endswith("word abcdef")
    assert err.messages == [err.body]
    assert "abcdef" in str(err)


# multi-member gzip and trailing data after a zlib stream -------------------


def _assert_no_sig_prefix(err: Any) -> None:
    surfaces = [err.body, str(err), json.dumps(err.messages)]
    for surface in surfaces:
        for size in range(4, len(SIG) + 1):
            assert SIG[:size] not in surface


@pytest.mark.parametrize("status", [500, 404])
def test_multi_member_gzip_cut_at_the_cap_inside_the_signature_leaks_no_prefix(
    api: StubServer, link: StubServer, tmp_path: Any, status: int
) -> None:
    first = b"word " * 13_106 + b"abcd12"
    assert len(first) == 65_536
    wire = _gzip(first) + _gzip(b"34efgh tail")
    err = _compressed_failure(api, link, tmp_path, status, "gzip", wire)
    _assert_no_sig_prefix(err)
    assert err.body.rstrip().endswith("word")
    assert err.messages == [err.body]


@pytest.mark.parametrize("status", [500, 404])
def test_multi_member_gzip_split_inside_the_signature_below_the_cap_leaks_no_prefix(
    api: StubServer, link: StubServer, tmp_path: Any, status: int
) -> None:
    wire = _gzip(b"word " * 100 + b"abcd12") + _gzip(b"34efgh tail")
    err = _compressed_failure(api, link, tmp_path, status, "gzip", wire)
    _assert_no_sig_prefix(err)


@pytest.mark.parametrize("status", [500, 404])
def test_multi_member_gzip_below_the_cap_decodes_every_member_and_redacts(
    api: StubServer, link: StubServer, tmp_path: Any, status: int
) -> None:
    wire = _gzip(b"first " + SIG.encode() + b" one ") + _gzip(b"second " + SIG.encode() + b" two")
    err = _compressed_failure(api, link, tmp_path, status, "gzip", wire)
    _assert_no_sig_prefix(err)
    assert "second" in err.body and "two" in err.body
    assert err.messages == [err.body]


@pytest.mark.parametrize("status", [500, 404])
def test_zlib_stream_followed_by_trailing_bytes_continuing_the_signature_leaks_no_prefix(
    api: StubServer, link: StubServer, tmp_path: Any, status: int
) -> None:
    wire = _zlib(b"word " * 100 + b"abcd12") + b"34efgh"
    err = _compressed_failure(api, link, tmp_path, status, "deflate", wire)
    _assert_no_sig_prefix(err)


# Exact-case protected placeholders --------------------------------------------------------
# D18 is exact-case: only the literal "[EMAIL]" and "[REDACTED]" are protected. A lookalike such as
# "[email]" or "[Redacted]" is ordinary text, so a secret inside it is redacted.


@pytest.mark.parametrize(
    ("text", "secret", "want"),
    [
        ("a [email] b", "mail", "a [e[REDACTED]] b"),
        ("a [email] b", "MAIL", "a [e[REDACTED]] b"),
        ("a [email] b", "emai", "a [[REDACTED]l] b"),
        ("a [Redacted] b", "redacted", "a [[REDACTED]] b"),
        ("a [Redacted] b", "edact", "a [R[REDACTED]ed] b"),
        ("a [EMAIL] b", "mail", "a [EMAIL] b"),
        ("a [EMAIL] b", "emai", "a [EMAIL] b"),
        ("a [REDACTED] b", "redacted", "a [REDACTED] b"),
        ("a [REDACTED] b", "edact", "a [REDACTED] b"),
        ("redacted [Redacted]", "redacted", "[REDACTED] [[REDACTED]]"),
    ],
)
def test_d18_placeholder_protection_is_exact_case(text: str, secret: str, want: str) -> None:
    assert redact_text(text, [secret]) == want


def test_d18_lookalike_secret_is_redacted_end_to_end() -> None:
    err = fail(text_response(400, "bad [email] end"), headers={"X-T": "mail"})
    assert str(err) == "HTTP 400: bad [e[REDACTED]] end"
    assert err.body == "bad [e[REDACTED]] end"  # type: ignore[attr-defined]
    assert err.messages == ["bad [e[REDACTED]] end"]  # type: ignore[attr-defined]


def test_d18_exact_placeholder_in_server_text_is_untouched_end_to_end() -> None:
    err = fail(text_response(400, "bad [REDACTED] end"), headers={"X-T": "edact"})
    assert str(err) == "HTTP 400: bad [REDACTED] end"


# lone surrogates: the secret holds one, the server echoes it as an escape (either hex case) -----

_LONE = ["\\ud800", "\\uD800", "\\udc00", "\\uDC00", "\\uDbFf"]


@pytest.mark.parametrize("echo", _LONE)
def test_lone_surrogate_escape_echo_is_redacted_in_either_hex_case(echo: str) -> None:
    secret = "tok" + chr(int(echo[2:], 16)) + "en-secret"
    assert redact_text(f"bad tok{echo}en-secret end", [secret]) == "bad [REDACTED] end"


def test_lone_surrogate_raw_in_text_is_redacted() -> None:
    assert redact_text("x tok\ud800en-secret y", ["tok\ud800en-secret"]) == "x [REDACTED] y"


def test_lone_surrogate_echoed_raw_and_escaped_in_one_text() -> None:
    text = "tok\ud800en-secret | tok\\ud800en-secret | tok\\uD800en-secret"
    assert redact_text(text, ["tok\ud800en-secret"]) == "[REDACTED] | [REDACTED] | [REDACTED]"


def test_valid_surrogate_pair_escape_is_decoded_not_treated_as_lone() -> None:
    assert redact_text("a \\ud83d\\ude00\\uD83D\\uDE00 b", ["\U0001f600" * 2 + "xy"]) == (
        "a \U0001f600\U0001f600 b"
    )
    assert redact_text("a \\ud83d\\ude00\\uD83D\\uDE00xy b", ["\U0001f600" * 2 + "xy"]) == (
        "a [REDACTED] b"
    )


# dotted capital I: lower-casing grows it, so index alignment must survive -----------------------


def test_dotted_capital_i_run_keeps_indices_aligned() -> None:
    assert redact_text("İİİ abcd-secret tail", ["abcd-secret"]) == ("İİİ [REDACTED] tail")


def test_dotted_capital_i_inside_a_secret_and_after_it() -> None:
    assert redact_text("İ abcd-secret İİ x", ["abcd-secret"]) == ("İ [REDACTED] İİ x")


# OPS linearity with secrets present: doubling the input at most doubles the work ----------------

_LOOKALIKES = "[email] [Redacted] [EMAIL] [REDACTED] "


def _doubling(unit: str, secrets: list[str], steps: int) -> list[int]:
    sizes = [_ops(unit * (500 * 2**k), secrets) for k in range(steps)]
    assert sizes[0] > 0
    return sizes


@pytest.mark.parametrize(
    "secrets",
    [
        [KEY],
        SECRETS,
        ["mail", "redacted", "edact", "emai"],
        [KEY, 'quo"te\\back', "tok\ud800en-secret", "İabcd-secret"],
    ],
)
def test_ops_doubles_at_most_twice_per_doubling_with_secrets_present(
    secrets: list[str], ops_on: None
) -> None:
    unit = (
        "word " + KEY + ' quo\\"te\\\\back tok\\ud800en-secret İabcd-secret a@b.test ' + _LOOKALIKES
    )
    sizes = _doubling(unit, secrets, 4)
    for small, big in zip(sizes, sizes[1:], strict=False):
        assert big / small <= 2.2
    assert sizes[-1] <= 64 * len(unit) * 500 * 2**3


def test_ops_with_secrets_is_not_quadratic_on_dense_lookalikes(ops_on: None) -> None:
    unit = "[email][Redacted]"
    sizes = _doubling(unit, ["mail", "redacted"], 4)
    for small, big in zip(sizes, sizes[1:], strict=False):
        assert big / small <= 2.2


def test_d22_cut_that_still_parses_as_json_is_trimmed_before_parsing(
    api: StubServer, link: StubServer, tmp_path: Any
) -> None:
    # The first 65,536 bytes are a complete JSON object whose last token is a signature prefix.
    # Parity ruling: the final partial token is dropped from the text read so far before any JSON
    # parsing, so that token is gone and the body is the trimmed text, not the parsed object.
    head = b'{"message": "'
    tail = b'", "note": "abcd1234"}'
    body = head + b"p" * (65_536 - len(head) - len(tail)) + tail + b"\nmore"
    err = _download_error(api, link, 403, body, tmp_path)
    assert isinstance(err.body, str)
    assert "abcd" not in err.body
    assert "abcd" not in str(err.messages)
    assert err.body.endswith('"note": ')


def test_link_host_5xx_truncated_json_keeps_text_body_without_codes_or_request_id(
    api: StubServer, link: StubServer, tmp_path: Any
) -> None:
    echo = b'{"message": "gateway failed", "errors": [{"message": "x' + b"z" * 70_000
    err = _link_failure(api, link, tmp_path, QUERY, echo, 500, "application/json")
    assert err.codes == []
    assert err.request_id is None
    assert isinstance(err.body, str)
    assert err.messages == [err.body]
    assert err.body.startswith('{"message": "gateway failed"')
    assert "[REDACTED]" not in err.body
    assert err.body in str(err)
