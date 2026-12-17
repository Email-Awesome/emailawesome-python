# Changelog

All notable changes to this project are documented here.

## [Unreleased]

## [0.1.0] - 2026-12-17

First release.

- Async validation with a callback (single and bulk, recommended), `validations.get`, `parse_callback` and
  `is_final`.
- Lists: upload, get, export link and streamed download.
- Realtime validation and account status.
- Typed errors, safe-operation retries with backoff, timeouts, and redaction of API keys and email addresses.
- README, docstrings and a live smoke suite (`pytest -m smoke`).
