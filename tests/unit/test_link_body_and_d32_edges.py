"""Compressed link-host error bodies that are corrupt, mislabelled or hostile
(fail-closed, no leak, bounded work) and the D32 discarded-subtree skip.

The link-host helpers are shared with ``test_redaction_hardening``.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from _lists_server import StubServer
from test_redaction_hardening import (
    SIG,
    _assert_no_sig_prefix,
    _compressed_failure,
    _gzip,
    _raw_deflate,
    _zlib,
)

from emailawesome import _redact
from emailawesome._redact import redact_json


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


# -- corrupt or mislabelled bodies fail closed ----------------------------------------------------


@pytest.mark.parametrize("encoding", ["gzip", "deflate"])
@pytest.mark.parametrize("status", [500, 404])
def test_plain_text_labelled_compressed_is_blanked_and_leaks_nothing(
    api: StubServer, link: StubServer, tmp_path: Any, encoding: str, status: int
) -> None:
    wire = b"denied for now, signature " + SIG.encode() + b" end"
    err = _compressed_failure(api, link, tmp_path, status, encoding, wire)
    assert err.body == ""
    assert err.messages == []
    _assert_no_sig_prefix(err)
    assert err.http_status == status


@pytest.mark.parametrize("encoding", ["gzip", "deflate"])
def test_truncated_compressed_body_never_leaks_a_signature_prefix(
    api: StubServer, link: StubServer, tmp_path: Any, encoding: str
) -> None:
    whole = (_gzip if encoding == "gzip" else _zlib)(b"word " * 100 + SIG.encode() + b" tail")
    err = _compressed_failure(api, link, tmp_path, 500, encoding, whole[: len(whole) - 6])
    _assert_no_sig_prefix(err)


def test_gzip_body_with_a_flipped_checksum_never_leaks_a_signature_prefix(
    api: StubServer, link: StubServer, tmp_path: Any
) -> None:
    whole = bytearray(_gzip(b"word " * 100 + b"abcd12"))
    whole[-5] ^= 0xFF
    err = _compressed_failure(api, link, tmp_path, 500, "gzip", bytes(whole) + b"34efgh")
    _assert_no_sig_prefix(err)


def test_a_zlib_body_labelled_gzip_is_still_decoded(
    api: StubServer, link: StubServer, tmp_path: Any
) -> None:
    err = _compressed_failure(api, link, tmp_path, 500, "gzip", _zlib(b"mislabelled but fine"))
    assert err.body == "mislabelled but fine"


def test_a_gzip_body_with_no_content_encoding_is_not_decoded_and_leaks_nothing(
    api: StubServer, link: StubServer, tmp_path: Any
) -> None:
    err = _compressed_failure(
        api, link, tmp_path, 500, "identity", _gzip(b"hidden " + SIG.encode())
    )
    _assert_no_sig_prefix(err)


# -- raw deflate with trailing bytes --------------------------------------------------------------


@pytest.mark.parametrize("status", [500, 404])
def test_raw_deflate_followed_by_trailing_bytes_continuing_the_signature_leaks_no_prefix(
    api: StubServer, link: StubServer, tmp_path: Any, status: int
) -> None:
    wire = _raw_deflate(b"word " * 100 + b"abcd12") + b"34efgh"
    err = _compressed_failure(api, link, tmp_path, status, "deflate", wire)
    _assert_no_sig_prefix(err)
    assert err.body.rstrip().endswith("word")


# -- many tiny gzip members are bounded -----------------------------------------------------------


@pytest.mark.timeout(30)
def test_many_tiny_gzip_members_are_bounded_in_output_and_time(
    api: StubServer, link: StubServer, tmp_path: Any
) -> None:
    member = _gzip(b"w ")
    wire = member * (200_000 // len(member))
    assert len(wire) > 65_536
    err = _compressed_failure(api, link, tmp_path, 500, "gzip", wire)
    assert len(err.body) <= 65_536
    assert err.body.startswith("w w w")


def test_many_tiny_gzip_members_below_the_raw_cap_decode_fully(
    api: StubServer, link: StubServer, tmp_path: Any
) -> None:
    wire = _gzip(b"a ") * 100 + _gzip(b"end")
    err = _compressed_failure(api, link, tmp_path, 500, "gzip", wire)
    assert err.body == "a " * 100 + "end"


# -- D32: the discarded subtree is skipped, not walked --------------------------------------------


def _count_redact_text_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []
    real = _redact.redact_text

    def counting(text: str, secrets: Any = ()) -> str:
        seen.append(text)
        return real(text, secrets)

    monkeypatch.setattr(_redact, "redact_text", counting)
    return seen


def test_d32_discarded_subtree_strings_are_not_redacted(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _count_redact_text_calls(monkeypatch)
    discarded = {"deep": [f"DISCARDED-{i}" for i in range(50)], "k": {"x": "DISCARDED-nested"}}
    out = redact_json({"a@b.test": discarded, "mid": "kept", "c@d.test": {"v": "winner"}})
    assert out == {"[EMAIL]": {"v": "winner"}, "mid": "kept"}
    assert not [s for s in seen if s.startswith("DISCARDED")]
    assert "winner" in seen
    assert "kept" in seen


@pytest.mark.timeout(30)
def test_d32_discarded_subtree_is_not_traversed_even_when_enormous() -> None:
    deep: Any = "leaf"
    for _ in range(50_000):
        deep = [deep]
    out = redact_json({"a@b.test": deep, "c@d.test": 1})
    assert out == {"[EMAIL]": 1}


def test_d32_survivor_is_still_fully_redacted_and_keeps_the_first_position() -> None:
    out = redact_json({"a@b.test": {"x": "old"}, "mid": 1, "c@d.test": {"e": "who@x.test"}})
    assert list(out) == ["[EMAIL]", "mid"]
    assert json.dumps(out) == '{"[EMAIL]": {"e": "[EMAIL]"}, "mid": 1}'
