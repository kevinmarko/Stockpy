# A non-ASCII auth token crashed the API guards with a 500 (2026-11)

**Status:** Fixed 2026-11-25 (T4 bug sweep, `api/` slot). Severity S4.

## Symptom

A request whose bearer token (or `?token=` query parameter, or WebSocket token) held a non-ASCII character got an
unhandled 500 with a `TypeError` traceback in the log, instead of a 401 / WebSocket rejection.

## Root cause

`hmac.compare_digest` on two `str` raises `TypeError: comparing strings with non-ASCII characters is not
supported`. Starlette decodes request headers as latin-1, so `Authorization: Bearer <any byte >= 0x80>` reached
every guard in `api/auth.py` (`require_read_token`, `require_stream_token`, `require_write_token`, every
`make_command_token_guard` guard) and `api/ws_api.py::_check_ws_token` as a non-ASCII str. The request was still
refused (no access was granted), but as a crash.

## Fix

`api/auth.py::tokens_match` compares the UTF-8 bytes with `hmac.compare_digest` (still constant-time, never
raises); every guard and `_check_ws_token` use it.

## Test

`tests/test_auth_non_ascii_token.py`: a non-ASCII bearer is 401 on the read, write, stream and command guards; a
non-ASCII `?token=` is 401; the WebSocket check returns False; a matching token is still accepted. Three of these
failed with a 500 / `TypeError` before the fix.
