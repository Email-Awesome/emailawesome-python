"""Smoke suite guard: fails fast, before any request, when the environment is unsafe or incomplete.

Never prints the API key. Only runs when the ``smoke`` marker is selected (``pytest -m smoke``).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from urllib.parse import SplitResult, urlsplit

import pytest

from emailawesome import EmailAwesome

PRODUCTION_HOST = "api.emailawesome.com"  # host of the servers url in openapi/public-sdk-v1.yaml


class SmokeEnvError(Exception):
    """The environment is unsafe or incomplete for the live smoke suite."""


def _host(value: str) -> str:
    return value.lower().rstrip(".")


def _missing(env: Mapping[str, str]) -> list[str]:
    """The names of the missing variables. The API key's value is never read."""
    return [
        name
        for name in ("EMAIL_AWESOME_API_KEY", "EMAIL_AWESOME_BASE_URL")
        if not env.get(name, "").strip()
    ]


def _parse(base_url: str) -> SplitResult | None:
    try:
        return urlsplit(base_url)
    except ValueError:
        return None


def check_smoke_env(env: Mapping[str, str]) -> None:
    """Raise SmokeEnvError before any request when the environment is unsafe or incomplete.

    Messages never contain the API key or the base URL. Every refusal is raised outside an
    ``except`` block (no chained cause), and the environment is dropped from this frame before any
    raise, so ``pytest --showlocals`` cannot print the key.
    """
    missing = _missing(env)
    if missing:
        del env  # the refusal frame holds only the variable names
        raise SmokeEnvError(
            f"set {' and '.join(missing)} (a non-production account; the base URL "
            "comes only from EMAIL_AWESOME_BASE_URL)."
        )
    base_url = env.get("EMAIL_AWESOME_BASE_URL", "").strip()
    del env
    parts = _parse(base_url)
    del base_url
    valid = parts is not None
    https = False
    production = False
    userinfo = False
    if parts is not None:
        try:
            hostname = parts.hostname
        except ValueError:
            hostname = None
        https = parts.scheme == "https"
        production = _host(hostname or "") == PRODUCTION_HOST
        userinfo = "@" in parts.netloc
        del hostname
    del parts
    if not valid:
        raise SmokeEnvError("EMAIL_AWESOME_BASE_URL is not a valid URL.")
    if not https:
        raise SmokeEnvError("EMAIL_AWESOME_BASE_URL must be an https URL.")
    if production:
        raise SmokeEnvError("refusing to run against the production host.")
    if userinfo:
        raise SmokeEnvError("EMAIL_AWESOME_BASE_URL must not contain credentials (userinfo).")


@pytest.fixture(scope="session")
def client() -> EmailAwesome:
    try:
        check_smoke_env(os.environ)
    except SmokeEnvError as error:
        pytest.exit(f"Smoke suite: {error} Nothing was run.", returncode=2)
    with EmailAwesome(base_url=os.environ["EMAIL_AWESOME_BASE_URL"].strip()) as instance:
        yield instance  # type: ignore[misc]
