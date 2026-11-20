# ntfy pushes with emoji or em-dash titles were silently dropped (2026-11)

**Status:** Fixed in code (this PR). Takes effect after the daemon restarts on the merged code.

## Symptom
Phone alerts stopped arriving for any notification whose title held a character outside Latin-1
(🔄, 🎯, ✓, —). The live daemon log (`~/.stockpy_local/logs/investyo.log`) showed
`ntfy notification failed (unexpected): 'latin-1' codec can't encode character ...` 56 times
between 2026-11-16 and 2026-11-18, 13 of them in the 2026-11-18 17:38 ET cycle alone. Plain-ASCII
titles still worked, so pushes did not stop entirely, which hid the problem.

## Root cause
Both ntfy senders put the title in the `Title` HTTP header unchanged:
- `alerting.py::notify`
- `alerting_mcp/notifier.py::_send_ntfy`

`http.client` encodes every header value as Latin-1, so `urlopen` raised `UnicodeEncodeError`
before anything was sent. `notify` caught it in its catch-all and logged a WARNING, so the push was
lost. `_send_ntfy` caught only `URLError`/`OSError`, so the exception escaped to the caller.

## Fix
`alerting.ntfy_header_value(text)`:
- Plain ASCII passes through unchanged.
- Any other text is sent as an RFC 2047 encoded word (`=?UTF-8?B?<base64>?=`), which ntfy decodes
  back to the original title (https://docs.ntfy.sh/publish/, "Message title").
- Line breaks become spaces, since a header cannot span lines.

Both senders use it. `_send_ntfy` also catches every remaining exception, so a failed push can never
raise into its caller. Message bodies were never affected: they are sent as UTF-8 bytes.

## Tests
`tests/test_alerting_ntfy_non_ascii_title.py`:
- `notify` runs end to end against a real local HTTP server, so it goes through the real
  `urllib`/`http.client` encoding that failed; a mock would accept any string. Titles must arrive
  and decode to the original.
- A control test shows the unencoded title still raises.
- `_send_ntfy` is held to the same Latin-1 header check and must swallow unexpected errors.

Mutation check: reverting the `Title` change in both senders fails 6 tests.
