# Email Awesome Python SDK

`emailawesome` is the official Python client for the Email Awesome API: validate email addresses one by one or
in bulk, upload and download validated lists, and check your account balance.

**Async validation with a callback is the recommended mode and the most accurate one.** You submit an address,
Email Awesome validates it thoroughly, and sends the result to a URL you control when it is ready. The SDK does
not poll or wait for you.

## Quick start

```python
from emailawesome import Callback, EmailAwesome

client = EmailAwesome()  # reads EMAIL_AWESOME_API_KEY

validation = client.validations.create(
    "jane.doe@example.com",
    callback=Callback(url="https://your-app.example.com/hooks/email-validation"),
)
print(validation.id, validation.status)
```

Your callback URL receives the result; see [Handling the callback](#handling-the-callback).

## Install

Requires Python 3.11 or later. The only dependency is `httpx`. The package is fully typed (`py.typed`).

    pip install emailawesome

## Configure

The client reads the API key from the `EMAIL_AWESOME_API_KEY` environment variable. Every option can also be
passed explicitly. The client is a context manager that closes its HTTP connection pool.

```python
import os

from emailawesome import EmailAwesome

with EmailAwesome(
    api_key=os.environ["EMAIL_AWESOME_API_KEY"],  # default: the same variable
    base_url="https://api.emailawesome.com",  # default
    timeout=30.0,  # default 30 s per request (realtime has its own limits)
    max_retries=3,  # default 3; applies to safe operations only
) as client:
    print(client.account.status().subscription is not None)
```

The API key is never logged and is redacted from every error.

### Proxies

The client reads the standard proxy environment variables once, when it is created, upper or lower
case: `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY` and `NO_PROXY` (through Python's `urllib.request`;
proxy variables for other schemes are ignored). `http` requests go to the proxy in absolute form and
`https` requests through `CONNECT`; uploads and downloads use the proxy too. `NO_PROXY` takes a
comma-separated list: `*`, exact hosts or dot-separated subdomains (`example.test` matches `api.example.test`, not
`badexample.test`), IP literals (exact), `.domain` entries, `host:port` entries that match only that
port, and `scheme://host` entries that apply only to that scheme. Downloads from the signed link use
httpx's own `NO_PROXY` handling, which differs slightly: its `.domain` entry does not match the
apex domain, and it accepts CIDR entries, which API calls ignore. Proxy credentials in the URL
(`http://user:pass@host:3128`) are supported. A user name or password of four or more characters,
and the Basic `user:pass` token, are redacted from errors; a user name or password shorter than four
characters is not redacted when it appears on its own, so use proxy credentials longer than that. SOCKS proxies are not supported: a `socks*://` value in `HTTP_PROXY`,
`HTTPS_PROXY` or `ALL_PROXY` raises `ConfigurationError` when the client is created, and so does a
malformed proxy URL. The per-request timeout also covers the proxy hop. DNS resolution is the one
step the timeout cannot interrupt.

## Async validation with a callback (recommended)

`validations.create` is the recommended way to validate an address and gives the most accurate result. It
returns as soon as the request is accepted; the final result is delivered to your callback.

```python
import os

from emailawesome import Callback, EmailAwesome

client = EmailAwesome()

validation = client.validations.create(
    "jane.doe@example.com",
    callback=Callback(
        url="https://your-app.example.com/hooks/email-validation",
        method="POST",  # default
        headers={"x-webhook-secret": os.environ["WEBHOOK_SECRET"]},  # sent back with the callback
    ),
    force_cache_refresh=False,  # optional: skip cached results
)
print(validation.id, validation.status)

# Fetch the current state of a validation at any time (no waiting or polling helper is provided):
current = client.validations.get(validation.id)
print(current.status, current.email_address_status)
```

Callback header values are treated as secrets and redacted from errors.

## Async bulk

`validations.create_bulk` submits several addresses with one callback. A single request accepts 1 to 200 emails.
The SDK does not split larger inputs into chunks: send them in batches of your own, or upload a list instead
(see [Lists](#lists-upload-status-download)).

```python
from emailawesome import Callback, EmailAwesome

client = EmailAwesome()

result = client.validations.create_bulk(
    ["jane.doe@example.com", "john.roe@example.com"],
    callback=Callback(url="https://your-app.example.com/hooks/email-validation"),
    contact_list_id=None,  # optional: add the addresses to a contact list
)

print("accepted", len(result.accepted_validations))
for accepted in result.accepted_validations:
    print("accepted id", accepted.id)
print("rejected", len(result.rejected_validations))  # raw wire objects with snake_case keys
```

## Handling the callback

Pass the raw request body your endpoint received to `parse_callback`. It accepts `str`, `bytes` or an already
parsed `dict`, and returns a typed `Validation`. `is_final` tells you whether a status will no longer change.
Final statuses such as `FAILED` or an expired status can arrive without an email address status, so check it
before use. `PENDING` is not a verdict: it is not a result, so wait for a final status before acting on
the address.

```python
import hmac
import os

from flask import Flask, request

from emailawesome import CallbackParseError, is_final, parse_callback

app = Flask(__name__)
SECRET = os.environ["WEBHOOK_SECRET"]


@app.post("/hooks/email-validation")
def email_validation() -> tuple[str, int]:
    # Verify the header you set in Callback.headers before trusting the request.
    if not hmac.compare_digest(request.headers.get("x-webhook-secret", ""), SECRET):
        return "", 401
    try:
        validation = parse_callback(request.get_data())
    except CallbackParseError:
        return "", 400
    if is_final(validation.status):
        if validation.email_address_status:
            # store it: VALID, INVALID, UNKNOWN or CATCH_ALL
            print(validation.id, validation.status, validation.email_address_status)
        else:
            # final without a verdict (for example FAILED): handle as "not validated"
            print(validation.id, validation.status, "no result")
    return "", 204
```

Status values are open: a value added by a newer API version is passed through as a string, so keep a default
branch in your own `if`/`match`.

## Lists: upload, status, download

Upload a CSV of emails, check progress, then download the results. Uploads are streamed, never loaded whole into
memory. `file` can be a path, a binary file object or `bytes`.

```python
from emailawesome import EmailAwesome

client = EmailAwesome()

# Upload (never retried; see Errors and retries)
uploaded = client.lists.upload("./emails.csv")

# Status and metrics
details = client.lists.get(uploaded.id)
print(details.status, details.progress, details.email_metrics)

# A download link for the results, optionally filtered by status
export = client.lists.export_link(uploaded.id, statuses=["VALID", "CATCH_ALL"])
print(
    "link ready:", bool(export.download_link)
)  # the link is short-lived and signed: do not log it

# Stream the results straight to a file (or to a binary file object)
client.lists.download(uploaded.id, "./results.csv", statuses=["VALID"])
```

`download` does not wait for the list to finish: call it once `lists.get` reports completion. The download
request never carries your API key and never follows redirects. If streaming fails part-way, a file the call
created is removed.

## Realtime validation

Faster, but may be less conclusive than async validation. Use async validation when accuracy matters.

```python
from emailawesome import EmailAwesome

client = EmailAwesome()

result = client.realtime.validate("jane.doe@example.com")
print(result.status, result.classification)

# More checks, longer timeout
extended = client.realtime.validate("jane.doe@example.com", extended=True)
print(extended.status, len(extended.mx_records))
```

The client timeout is 15 s, or 40 s with `extended=True`, whatever `timeout` says. Realtime calls are never
retried because each call may be billed.

## Account status

```python
from emailawesome import EmailAwesome

client = EmailAwesome()

account = client.account.status()
print(account.balance, account.subscription.next_renewal_date if account.subscription else None)
print(account.top_up)
```

## Errors and retries

All errors extend `EmailAwesomeError`. HTTP failures are `ApiError` (with `http_status`, `codes`, `messages`,
`request_id`) and its subclasses `BadRequestError`, `AuthenticationError`, `NotFoundError`,
`DuplicateListUploadError` (a repeat upload of the same content; `earlier_list` may identify the first one),
`RateLimitedError` (`retry_after`) and `ServerError`. Transport problems are `ConnectionError` and
`TimeoutError`; bad setup is `ConfigurationError`; a malformed callback body is `CallbackParseError`. A 2xx
response whose body is empty or malformed raises `ApiError`.

```python
from emailawesome import (
    ConnectionError,
    DuplicateListUploadError,
    EmailAwesome,
    ServerError,
    TimeoutError,
)

client = EmailAwesome()

try:
    client.lists.upload("./emails.csv")
except DuplicateListUploadError as e:
    print("already uploaded", e.earlier_list.id if e.earlier_list else None)
except (ServerError, TimeoutError, ConnectionError) as e:
    if e.outcome_unknown:
        # The request may have been processed: look for the list before uploading again.
        pass
    else:
        raise
```

- Safe operations (`validations.get`, `lists.get`, `lists.export_link`, `account.status`, the download) are
  retried up to `max_retries` times (default 3) on connection errors, 429, 502, 503 and 504, with exponential
  backoff, jitter and `Retry-After` honoured. A 500 is never retried.
- `validations.create`, `validations.create_bulk`, `lists.upload` and realtime calls are never retried. When they
  fail with a timeout, a network error or a 5xx, `outcome_unknown` is `True`. This applies to create and upload
  in particular: check whether the work happened before submitting again.
- Redirects are never followed, so your credentials cannot reach another host. A 3xx raises `ApiError` with its
  `http_status`.
- API keys, the values of your callback headers and email addresses are redacted from error messages and bodies.

## Versioning

The SDK follows semantic versioning. Releases and changes are listed in [CHANGELOG.md](CHANGELOG.md). The current
version is available as `emailawesome.__version__` and is sent in the `user-agent` header.

## Maintainers, support and local development

- Owners: see [OWNERS](OWNERS) and [CODEOWNERS](CODEOWNERS). Work is tracked in Jira project EMA.
- Support: support@emailawesome.com. Security reports: see [SECURITY.md](SECURITY.md).

```sh
python -m venv .venv && source .venv/bin/activate
pip install -e '.[dev]'
pytest                    # unit tests; contract and smoke tests are skipped
PRISM=1 pytest tests/contract   # contract tests against a Prism mock of the OpenAPI document
ruff check . && ruff format --check . && mypy src

# Live smoke (needs a non-production key and base URL; not part of the default run)
export EMAIL_AWESOME_API_KEY=...   # exported rather than typed inline
export EMAIL_AWESOME_BASE_URL=...  # https URL of the target host; there is no default
pytest -m smoke
```

A smoke run leaves its synthetic validations and small uploaded lists in the smoke account; there is no cleanup
step, so use a dedicated non-production account.
