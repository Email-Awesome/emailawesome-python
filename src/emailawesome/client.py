"""The Email Awesome client."""

from __future__ import annotations

import platform
import random as _random_module
import time
from collections.abc import Callable, Mapping, Sequence
from types import TracebackType
from typing import Any

import httpx

from . import _http
from ._config import resolve_api_key, resolve_base_url, validate_max_retries, validate_timeout
from ._deadline import DeadlineTransport
from ._version import __version__
from .account import Account
from .lists import Lists
from .realtime import Realtime
from .validations import Validations

USER_AGENT = f"emailawesome-python/{__version__} (python/{platform.python_version()})"


class EmailAwesome:
    """Synchronous client. Use as a context manager, or call :meth:`close`."""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float = 30.0,
        max_retries: int = 3,
        *,
        _sleep: Callable[[float], None] | None = None,
        _random: Callable[[], float] | None = None,
        _now: Callable[[], float] | None = None,
    ) -> None:
        self._api_key = resolve_api_key(api_key)
        self._base_url = resolve_base_url(base_url)
        self._max_retries = validate_max_retries(max_retries)
        timeout = validate_timeout(timeout)
        self._sleep = _sleep if _sleep is not None else time.sleep
        self._random = _random if _random is not None else _random_module.random
        self._now = _now if _now is not None else time.time
        self._timeout = timeout
        transport = DeadlineTransport()
        self._proxy_secrets: list[str] = transport.secrets
        self._client = httpx.Client(timeout=timeout, follow_redirects=False, transport=transport)
        self.validations = Validations(self)
        self.lists = Lists(self)
        self.realtime = Realtime(self)
        """Realtime validation (:class:`~emailawesome.realtime.Realtime`).

        Faster, but may be less conclusive than async validation. Use async validation when
        accuracy matters.
        """
        self.account = Account(self)

    def __repr__(self) -> str:
        return f"EmailAwesome(base_url={self._base_url!r})"

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> EmailAwesome:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def _request(
        self,
        method: str,
        path: str,
        *,
        safe: bool,
        json: Any = None,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        content: Any = None,
        secrets: Sequence[str] = (),
        timeout: float | None = None,
    ) -> httpx.Response:
        merged = httpx.Headers(headers)
        merged["x-api-key"] = self._api_key
        merged["user-agent"] = USER_AGENT
        return _http.send(
            self._client,
            method,
            self._base_url + path,
            path=path,
            safe=safe,
            max_retries=self._max_retries,
            sleep=self._sleep,
            random=self._random,
            now=self._now,
            api_key=self._api_key,
            headers=merged,
            json=json,
            params=params,
            content=content,
            secrets=[*secrets, *self._proxy_secrets],
            timeout=timeout,
        )
