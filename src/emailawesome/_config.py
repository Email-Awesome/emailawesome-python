"""Client configuration resolution."""

from __future__ import annotations

import math
import os
from urllib.parse import urlsplit

from .errors import ConfigurationError

DEFAULT_BASE_URL = "https://api.emailawesome.com"
_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})
API_KEY_ENV = "EMAIL_AWESOME_API_KEY"


def resolve_api_key(api_key: str | None) -> str:
    key = api_key if api_key is not None else os.environ.get(API_KEY_ENV)
    if key is None or not key.strip():
        raise ConfigurationError(f"An API key is required: pass api_key or set {API_KEY_ENV}")
    key = key.strip()
    if any(not 0x21 <= ord(c) <= 0x7E for c in key):
        raise ConfigurationError("The API key contains characters outside visible ASCII")
    return key


def resolve_base_url(base_url: str | None) -> str:
    url = base_url if base_url is not None else DEFAULT_BASE_URL
    try:
        parts = urlsplit(url)
        host = parts.hostname
        if parts.netloc.endswith(":"):
            raise ValueError("empty port")
        _ = parts.port  # raises ValueError for a malformed or out-of-range port
        valid = (
            bool(host)
            and "?" not in url
            and "#" not in url
            and (parts.scheme == "https" or (parts.scheme == "http" and host in _LOOPBACK))
        )
    except ValueError:
        valid = False
    if not valid:
        raise ConfigurationError(
            "base_url must be an https URL (http only for localhost) without query or fragment"
        )
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ConfigurationError("base_url must not contain credentials")
    normalised = parts._replace(scheme=parts.scheme.lower(), netloc=parts.netloc.lower())
    return normalised.geturl().rstrip("/")


MAX_TIMEOUT = 2_147_483.647
MAX_RETRIES = 10


def validate_timeout(timeout: object) -> float:
    message = f"timeout must be a finite number in (0, {MAX_TIMEOUT}] seconds"
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ConfigurationError(message)
    try:
        invalid = not math.isfinite(timeout) or not 0 < timeout <= MAX_TIMEOUT
    except OverflowError:
        invalid = True
    if invalid:
        raise ConfigurationError(message)
    return float(timeout)


def validate_max_retries(max_retries: object) -> int:
    if (
        isinstance(max_retries, bool)
        or not isinstance(max_retries, int)
        or not 0 <= max_retries <= MAX_RETRIES
    ):
        raise ConfigurationError(f"max_retries must be an integer from 0 to {MAX_RETRIES}")
    return max_retries
