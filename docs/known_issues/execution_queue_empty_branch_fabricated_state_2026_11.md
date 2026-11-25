# `GET /execution-queue` reported "kill switch inactive / mode off / $0 cap" with no queue file (2026-11)

**Status:** Fixed 2026-11-25 (T4 bug sweep, `api/` slot). Severity S3. Display only: nothing gates on this response.

## Symptom

Before any `execution_queue.json` existed (cold start, or queue mode off), `GET /execution-queue` returned
`kill_switch_active: false`, `mode: "off"` and `max_notional_per_order: 0.0` whatever the real state was. With the
kill switch engaged (e.g. after `POST /automation/pause`) the queue screen said it was off, while
`GET /agentic/status` (which reads the switch) said it was on.

## Root cause

The `snapshot is None` branch returned hard-coded literals for three values it never measured (CONSTRAINT #4).

## Fix

That branch now reads `GlobalKillSwitch().is_active()` (an unreadable switch reports **active**, the same
fail-closed direction `execution/queue_builder.py` uses) and reports `settings.ROBINHOOD_EXECUTION_MODE` and
`settings.ROBINHOOD_MAX_NOTIONAL_PER_ORDER`. Response types are unchanged. No gating or queue behaviour changed.

## Test

`tests/test_pilots_api_execution_queue_empty_state.py`: an active switch, an unreadable switch (both report
active, both failed before the fix) and an inactive switch, with the configured mode and cap echoed.
