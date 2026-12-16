# Changelog

All notable changes to this project are documented here.

## [Unreleased]

### Changed

- Placeholder protection in redaction is exact-case: only `[EMAIL]` and `[REDACTED]` are left
  alone; lookalikes such as `[email]` or `[Redacted]` are ordinary text and a secret inside them is
  redacted.
- Integral numbers written as `10.0` or `1e1` are accepted by value and held as `int` for every integer
  field (list counts, `total_emails`, MX `pref` and `priority`, `balance`). MX `priority` is bounded
  to signed 32-bit like `pref`; counts and `balance` to signed 64-bit.
- When the download link host answers a non-2xx and its error body cannot be fully read (reset, short
  body, idle timeout, corrupt compressed data), the status-mapped error is raised with the text read
  so far, never a `ConnectionError` or `TimeoutError`. A 2xx download keeps its transport errors. For a
  link-host 401/403 the message is always "download link rejected (expired or invalid)", even when the
  body read fails; the text read so far appears only in `body` and `messages`.
- Result models are stricter and safer to hold: list fields (`accepted_validations`,
  `rejected_validations`, `ips`, `mx_records`) are tuples (`Sequence`) instead of lists, and `raw` (and
  `Subscription.plan`, `AccountStatus.top_up`) is a deep-frozen read-only `Mapping` (not a `dict`) that is
  excluded from equality (`parse_callback` included). Results support `dataclasses.asdict`,
  `copy.deepcopy` and `pickle`. Deeply nested bodies are handled without recursion errors.
- A present response field of the wrong type (for example a number where a string is documented, or a
  boolean where an integer is) now raises the same `ApiError` as a malformed body; `parse_callback`
  raises `CallbackParseError`. An absent or null field is `None`, so counts, names, dates and ids on
  lists and exports may be `None` (`Validation.id` and `status` stay required; a missing one is malformed). A boolean is never accepted as an integer.
- Realtime results expose the new realtime and MX fields (`deliverable`, `risk_level`, MX `priority`
  and `exchange`).
- `repr` of result models hides customer data (emails, names, dates, links, credits, balances).
- Redaction of error text: overlapping matches of secrets (and their encoded forms) merge into a single
  `[REDACTED]`, so no tail of a secret can leak; the API key is matched as written and in its
  `encodeURIComponent` form only. Error bodies nested deeper than 1,000 levels are treated as plain text
  (and still redacted); on Python 3.11 the cutoff is slightly lower (about 990 levels) because of the
  interpreter's recursion limit. When a download-link error body is cut at 64 KiB (including a compressed body, in
  any encoding, that inflates past 64 KiB), its final partial token is dropped (a body with no
  separator is kept as is; a secret form that contains a separator can still leave a prefix).
  Case folding is 1:1 so redaction offsets stay aligned, and literal placeholders in the text are protected. When two JSON keys redact to the same text, the later
  value wins and the key keeps the first position.
- Download-link query values are redacted in five forms (as sent, percent-decoded, form-decoded with `+`
  as a space, decoded with `+` read as a space, and the `encodeURIComponent` of the decoded value).

## [0.1.0]

First release.

- Async validation with a callback (single and bulk, recommended), `validations.get`, `parse_callback` and
  `is_final`.
- Lists: upload, get, export link and streamed download.
- Realtime validation and account status.
- Typed errors, safe-operation retries with backoff, timeouts, and redaction of API keys and email addresses.
- README, docstrings and a live smoke suite (`pytest -m smoke`).
