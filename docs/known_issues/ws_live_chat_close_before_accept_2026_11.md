# `/ws/chat/live` rejected connections before accept (2026-11)

**Status:** Fixed 2026-11-25 (T4 bug sweep, `api/` slot). Severity S4.

## Symptom

A wrong/missing token, or Live Chat / AI generation switched off, closed `/ws/chat/live` before `accept()`. The
ASGI server then answers the handshake with a plain HTTP 403, which a browser reports only as close code 1006,
the same as "server down", so a client cannot tell it was rejected and keeps retrying. This is the 2026-10-02
failure that `_reject_ws` was written for; `/ws/ticks` and `/ws/training/status` used it, `/ws/chat/live` did not.

## Fix

Both rejection branches call `_reject_ws` (accept, then close with 4003).

## Test

`tests/test_ws_api_live_chat_reject_visible.py`: no token, a wrong token and the disabled switch all reach the
client as close code 4003 (all three failed before the fix).
