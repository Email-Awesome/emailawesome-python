"""Smoke-suite guard (D29: no pre-prod host, the base URL is required, never
defaulted): ``check_smoke_env(env)`` in tests/smoke/conftest.py refuses an unsafe or incomplete
environment before any request by raising; the live smoke checks assert real values.
"""

from __future__ import annotations

import importlib.util
import re
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
KEY = "test-key-not-real"
SAFE = "https://smoke.example.test"


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _production_host() -> str:
    """Host of the first ``servers`` url in the vendored OpenAPI document."""
    m = re.search(
        r"^servers:\s*\n-\s*url:\s*https?://([^\s/:]+)", _read("openapi/public-sdk-v1.yaml"), re.M
    )
    assert m, "servers url in openapi/public-sdk-v1.yaml"
    return m.group(1)


@pytest.fixture(scope="module")
def check() -> Callable[[Mapping[str, str]], None]:
    spec = importlib.util.spec_from_file_location(
        "smoke_conftest_under_test", ROOT / "tests" / "smoke" / "conftest.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    fn = getattr(module, "check_smoke_env", None)
    assert callable(fn), "tests/smoke/conftest.py must define check_smoke_env(env)"
    return fn


def _env(base_url: str | None) -> dict[str, str]:
    env = {"EMAIL_AWESOME_API_KEY": KEY}
    if base_url is not None:
        env["EMAIL_AWESOME_BASE_URL"] = base_url
    return env


class TestCheckSmokeEnv:
    def test_accepts_an_https_non_production_base_url(self, check) -> None:  # type: ignore[no-untyped-def]
        check(_env(SAFE))

    @pytest.mark.parametrize("value", [None, "", "  "])
    def test_refuses_to_run_without_the_base_url(self, check, value) -> None:  # type: ignore[no-untyped-def]
        with pytest.raises(Exception, match="EMAIL_AWESOME_BASE_URL"):
            check(_env(value))

    def test_refuses_to_run_without_the_api_key(self, check) -> None:  # type: ignore[no-untyped-def]
        with pytest.raises(Exception, match="EMAIL_AWESOME_API_KEY"):
            check({"EMAIL_AWESOME_BASE_URL": SAFE})

    @pytest.mark.parametrize("url", ["http://smoke.example.test", "ftp://smoke.example.test"])
    def test_refuses_a_non_https_base_url(self, check, url) -> None:  # type: ignore[no-untyped-def]
        with pytest.raises(Exception, match="https"):
            check(_env(url))

    @pytest.mark.parametrize(
        "build",
        [
            lambda h: f"https://{h}",
            lambda h: f"https://{h.upper()}",
            lambda h: f"https://{h}.",
            lambda h: f"https://{h.upper()}./api",
            lambda h: f"https://{h}:443",
        ],
        ids=["plain", "upper case", "trailing dot", "upper case, dot, path", "with a port"],
    )
    def test_refuses_the_production_host(self, check, build) -> None:  # type: ignore[no-untyped-def]
        with pytest.raises(Exception, match=re.compile("production", re.I)):
            check(_env(build(_production_host())))

    def test_never_prints_the_api_key_in_a_refusal(self, check) -> None:  # type: ignore[no-untyped-def]
        with pytest.raises(Exception) as info:
            check(_env("http://smoke.example.test"))
        assert KEY not in str(info.value)


@pytest.fixture(scope="module")
def smoke_error(check) -> type[Exception]:  # type: ignore[no-untyped-def]
    """The SmokeEnvError class of the same module instance that ``check`` belongs to."""
    return check.__globals__["SmokeEnvError"]  # type: ignore[no-any-return]


def _refusal(check, error_type, env):  # type: ignore[no-untyped-def]
    """The refusal: always a SmokeEnvError (never a raw ValueError), with no chained cause."""
    try:
        check(env)
    except error_type as error:
        assert not isinstance(error, ValueError)
        assert error.__cause__ is None
        assert error.__context__ is None
        return error
    pytest.fail("the guard accepted an unsafe environment")


class TestRefusalsAreClean:
    """Every refusal is a SmokeEnvError, so ``--showlocals`` never prints the
    environment from a raw ``ValueError`` out of ``urlsplit``, and the key is in no message."""

    MALFORMED = [
        "https://[::1",
        "https://[::1/path",
        "https://[",
        "https://]",
    ]

    @pytest.mark.parametrize("url", MALFORMED)
    def test_a_malformed_base_url_is_a_clean_refusal(self, check, smoke_error, url) -> None:  # type: ignore[no-untyped-def]
        _refusal(check, smoke_error, _env(url))

    @pytest.mark.parametrize(
        "build",
        [
            lambda h: f"https://user:pw@{h}",
            lambda h: f"https://user@{h}/api",
            lambda h: f"https://{SAFE.split('//')[1]}@{h}",
            lambda h: f"https://user:pw@{h}.",
        ],
        ids=["user:pw", "user and path", "safe-looking userinfo", "userinfo and trailing dot"],
    )
    def test_a_userinfo_url_for_the_production_host_is_refused_as_production(  # type: ignore[no-untyped-def]
        self, check, smoke_error, build
    ) -> None:
        error = _refusal(check, smoke_error, _env(build(_production_host())))
        assert re.search("production", str(error), re.I)

    @pytest.mark.parametrize(
        "url",
        ["https://user:pw@smoke.example.test", "https://user@smoke.example.test/api"],
        ids=["user:pw", "user only"],
    )
    def test_a_userinfo_base_url_is_refused_and_never_echoed(self, check, smoke_error, url) -> None:  # type: ignore[no-untyped-def]
        error = _refusal(check, smoke_error, _env(url))
        assert "pw" not in str(error)
        assert "user:" not in str(error)

    @pytest.mark.parametrize(
        "env",
        [
            {"EMAIL_AWESOME_BASE_URL": "https://marker-url.example.test"},
            {
                "EMAIL_AWESOME_API_KEY": KEY,
                "EMAIL_AWESOME_BASE_URL": "http://marker-url.example.test",
            },
            {"EMAIL_AWESOME_API_KEY": KEY, "EMAIL_AWESOME_BASE_URL": "https://u:p@marker-url.test"},
            {"EMAIL_AWESOME_API_KEY": KEY},
        ],
        ids=["missing key", "not https", "userinfo", "missing url"],
    )
    def test_no_refusal_frame_holds_the_base_url_or_key(self, check, smoke_error, env) -> None:  # type: ignore[no-untyped-def]
        """``--showlocals`` prints frame locals: no frame may hold either value."""
        error = _refusal(check, smoke_error, env)
        frame = error.__traceback__.tb_next if error.__traceback__ else None
        assert frame is not None
        while frame is not None:
            for name, value in frame.tb_frame.f_locals.items():
                text = repr(value)
                assert "marker-url" not in text, (name, frame.tb_frame.f_code.co_name)
                assert KEY not in text, (name, frame.tb_frame.f_code.co_name)
            frame = frame.tb_next

    @pytest.mark.parametrize("dots", [".", "..", "...", "....."])
    @pytest.mark.parametrize("upper", [False, True])
    def test_every_number_of_trailing_dots_is_the_production_host(  # type: ignore[no-untyped-def]
        self, check, smoke_error, dots, upper
    ) -> None:
        host = _production_host().upper() if upper else _production_host()
        error = _refusal(check, smoke_error, _env(f"https://{host}{dots}/api"))
        assert re.search("production", str(error), re.I)

    @pytest.mark.parametrize(
        "env",
        [
            {},
            {"EMAIL_AWESOME_API_KEY": KEY},
            {"EMAIL_AWESOME_BASE_URL": SAFE},
            {"EMAIL_AWESOME_API_KEY": KEY, "EMAIL_AWESOME_BASE_URL": ""},
            {"EMAIL_AWESOME_API_KEY": KEY, "EMAIL_AWESOME_BASE_URL": "  "},
            {"EMAIL_AWESOME_API_KEY": KEY, "EMAIL_AWESOME_BASE_URL": "http://smoke.example.test"},
            {"EMAIL_AWESOME_API_KEY": KEY, "EMAIL_AWESOME_BASE_URL": "ftp://smoke.example.test"},
            {"EMAIL_AWESOME_API_KEY": KEY, "EMAIL_AWESOME_BASE_URL": "https://[::1"},
            {"EMAIL_AWESOME_API_KEY": KEY, "EMAIL_AWESOME_BASE_URL": f"https://[::1/{KEY}"},
            {"EMAIL_AWESOME_API_KEY": KEY, "EMAIL_AWESOME_BASE_URL": f"http://x/{KEY}"},
            {"EMAIL_AWESOME_API_KEY": KEY, "EMAIL_AWESOME_BASE_URL": f"https://{KEY}@x.test"},
            {"EMAIL_AWESOME_API_KEY": KEY, "EMAIL_AWESOME_BASE_URL": "https://u:p@smoke.test"},
            {
                "EMAIL_AWESOME_API_KEY": KEY,
                "EMAIL_AWESOME_BASE_URL": "https://api.emailawesome.com",
            },
            {
                "EMAIL_AWESOME_API_KEY": KEY,
                "EMAIL_AWESOME_BASE_URL": "https://api.emailawesome.com..",
            },
        ],
        ids=[
            "empty env",
            "no base url",
            "no key",
            "empty base url",
            "blank base url",
            "http",
            "ftp",
            "malformed",
            "malformed carrying the key",
            "http carrying the key",
            "key as userinfo",
            "userinfo",
            "production",
            "production with dots",
        ],
    )
    def test_the_api_key_is_in_no_refusal_message(self, check, smoke_error, env) -> None:  # type: ignore[no-untyped-def]
        error = _refusal(check, smoke_error, env)
        assert KEY not in str(error)
        assert KEY not in repr(error)
        assert KEY not in repr(error.args)


class TestLiveSmokeChecks:
    src = _read("tests/smoke/test_live.py")

    def test_asserts_ids_are_non_empty_strings(self) -> None:
        for name in ("validation", "uploaded"):
            assert re.search(rf"isinstance\({name}\.id, str\)", self.src), name
            assert re.search(rf"assert {name}\.id != \"\"", self.src), name

    def test_allows_a_none_balance(self) -> None:
        body = re.search(r"def test_account_status\w*\(.*?(?=\ndef |\Z)", self.src, re.S)
        assert body, "account status smoke check"
        assert not re.search(r"balance,\s*int\)", body.group(0))
        assert re.search(
            r"balance\s+is\s+None|balance,\s*\(?int,\s*type\(None\)|None", body.group(0)
        )

    def test_never_defaults_the_base_url_or_names_the_production_host(self) -> None:
        assert _production_host() not in self.src
        assert not re.search(
            r"BASE_URL[\"']\s*(,|\))\s*[\"']|BASE_URL[\"']\]?\s*(or|\|\|)", self.src
        )
