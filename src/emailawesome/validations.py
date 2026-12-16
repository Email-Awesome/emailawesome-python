"""``client.validations``: create, bulk create (``create_bulk``) and get validations."""

from __future__ import annotations

from collections.abc import Mapping, Sequence, Sized
from typing import TYPE_CHECKING
from urllib.parse import quote

from ._body import json_object, list_or_empty, malformed
from ._text import is_blank
from ._types import BulkValidationResult, Callback, Validation, freeze
from .callback import validation_or_none
from .errors import BadRequestError

if TYPE_CHECKING:
    from .client import EmailAwesome

_METHODS = frozenset({"GET", "POST", "PUT", "DELETE", "HEAD", "PATCH"})
_PATH = "/api/validations/email_validation"
_MAX_BULK = 200


def _apply_callback(
    payload: dict[str, object], callback: Callback | None
) -> Mapping[str, str] | None:
    """Validate ``callback`` and add it to ``payload``; return its headers (secrets)."""
    headers: Mapping[str, str] | None = None
    if callback is None:
        return None
    method = str(callback.method).upper()
    if method not in _METHODS:
        raise BadRequestError(
            "Invalid callback method: must be one of GET, POST, PUT, DELETE, HEAD, PATCH",
            http_status=400,
        )
    if not isinstance(callback.url, str) or is_blank(callback.url):
        raise BadRequestError("Invalid callback: a non-blank url is required", http_status=400)
    headers = callback.headers
    results_callback: dict[str, object] = {"url": callback.url, "method": method}
    if headers is not None:
        for name, value in headers.items():
            if not isinstance(name, str) or not isinstance(value, str):
                raise BadRequestError(
                    "Invalid callback headers: names and values must be strings",
                    http_status=400,
                )
        results_callback["headers"] = dict(headers)
    payload["results_callback"] = results_callback
    return headers


def _check_line_breaks(value: object) -> None:
    if isinstance(value, str) and ("\r" in value or "\n" in value):
        raise BadRequestError("Invalid contact list id", http_status=400)


class Validations:
    def __init__(self, client: EmailAwesome) -> None:
        self._client = client

    def create(
        self, email: str, callback: Callback | None = None, force_cache_refresh: bool = False
    ) -> Validation:
        """Recommended. Most accurate result.

        Creates an asynchronous validation; the result is delivered to ``callback`` (see
        ``parse_callback``) or can be fetched with ``get``. Never retried: on a timeout, network
        failure or 5xx the error has ``outcome_unknown`` set to true.
        """
        if not isinstance(email, str) or is_blank(email):
            raise BadRequestError("Invalid email: a non-blank string is required", http_status=400)
        payload: dict[str, object] = {"email": email, "force_cache_refresh": force_cache_refresh}
        headers = _apply_callback(payload, callback)
        response = self._client._request(
            "POST",
            _PATH,
            safe=False,
            json=payload,
            secrets=list((headers or {}).values()),
        )
        raw = json_object(response)
        # Raised outside the except block so __context__ is None.
        result = validation_or_none(raw)
        if result is None:
            raise malformed(response)
        return result

    def create_bulk(
        self,
        emails: Sequence[str],
        callback: Callback | None = None,
        contact_list_id: str | None = None,
    ) -> BulkValidationResult:
        """Recommended. Most accurate result.

        Creates asynchronous validations for 1 to 200 emails in one request (no chunking); the
        count is checked locally. Results are delivered to ``callback``. Never retried: on a
        timeout, network failure or 5xx the error has ``outcome_unknown`` set to true.
        """
        if isinstance(emails, str | bytes | bytearray):
            raise BadRequestError(
                "Invalid emails: a sequence of emails is required, not a single string",
                http_status=400,
            )
        if not isinstance(emails, Sized):
            raise BadRequestError(
                "Invalid emails: a sequence of emails is required", http_status=400
            )
        if not 1 <= len(emails) <= _MAX_BULK:
            raise BadRequestError(
                "Invalid emails: between 1 and 200 emails are required", http_status=400
            )
        _check_line_breaks(contact_list_id)
        payload: dict[str, object] = {"emails": list(emails)}
        headers = _apply_callback(payload, callback)
        if contact_list_id is not None:
            payload["contact_list_id"] = contact_list_id
        response = self._client._request(
            "POST",
            _PATH + "_bulk",
            safe=False,
            json=payload,
            secrets=list((headers or {}).values()),
        )
        raw = json_object(response)
        if raw is None:
            raise malformed(response)
        # A missing or null list means empty.
        accepted = list_or_empty(raw.get("accepted_validations"))
        rejected = list_or_empty(raw.get("rejected_validations"))
        if not isinstance(accepted, list) or not isinstance(rejected, list):
            raise malformed(response)
        validations = [validation_or_none(v) for v in accepted]
        if None in validations or not all(isinstance(v, dict) for v in rejected):
            raise malformed(response)
        return BulkValidationResult(
            accepted_validations=tuple(v for v in validations if v is not None),
            rejected_validations=tuple(freeze(v) for v in rejected),
            raw=freeze(raw),
        )

    def get(self, id: str) -> Validation:
        """Fetch a validation by id. Retried as a safe operation."""
        if id in ("", ".", ".."):
            raise BadRequestError("Invalid validation id", http_status=400)
        response = self._client._request("GET", f"{_PATH}/{quote(id, safe='')}", safe=True)
        raw = json_object(response)
        result = validation_or_none(raw)
        if result is None:
            raise malformed(response)
        return result
