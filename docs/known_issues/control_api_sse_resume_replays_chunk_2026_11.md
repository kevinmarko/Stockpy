# Control API job-log stream replayed a whole chunk on reconnect (2026-11)

**Status:** Fixed 2026-11-25 (T4 bug sweep, `api/` slot). Severity S4.

## Symptom

`GET /jobs/{id}/stream` (SSE) gave every line of a read chunk (up to 1000 lines) the same `id:`, the offset the
chunk *started* at. A browser `EventSource` reconnect (network blip, backgrounded tab) sends that id back as
`Last-Event-ID`, which the endpoint uses as the resume offset, so the whole last chunk was sent again and the log
view showed duplicated lines.

## Fix

`_read_lines_chunked` returns each line with its own end offset (`f.tell()` after the `readline`), and each event's
`id` is that end offset: the exact place a resume should start. `?offset=` keeps its meaning (a byte offset to
start from).

## Test

`tests/test_control_api.py::...test_stream_*` (the content-level stream test): ids are now 9 and 18 for two
9-byte lines, and a `Last-Event-ID: 9` reconnect returns only the second line. The reconnect assertion fails on the
old code ("line one" replayed). The old assertions pinned `id: 0` for both lines.
