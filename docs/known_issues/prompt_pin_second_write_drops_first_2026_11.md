# `PUT /prompts/pin`: a second pin before a restart dropped the first (2026-11)

**Status:** Fixed 2026-11-25 (T4 bug sweep, `api/` slot). Severity S3.

## Symptom

Pinning prompt A, then prompt B, from the webapp's Prompt Registry without restarting the daemon in between left
only B's pin in `.env`. Both calls returned 200 and echoed a `pins` map, so the loss was silent; A reverted to its
latest version on the next restart.

## Root cause

The endpoint writes `.env` only and deliberately never patches the in-process `settings` singleton (`applies:
next_daemon_restart`), but it built the new `PROMPT_REGISTRY_PINS` map by merging onto
`settings.PROMPT_REGISTRY_PINS`, which is stale after the first write. It also never synced a stored
runtime-flags override of the key (CLAUDE.md "Runtime flags store").

## Fix

`_current_prompt_pins()` reads the merge base from `.env` (`env_io.get_value`, JSON-decoded), falling back to
`settings` when `.env` has no value or an unparseable one. After the write, the store override (if any) is synced
with `runtime_flags_writer.sync_override_after_env_write`.

## Test

`tests/test_pilots_api_prompt_pin_merge_base.py`: pin A then B keeps both (failed before: `{'b.step'}` only);
pin then clear removes only that pin; an unparseable `.env` value falls back to `settings`. The existing
`TestPromptsPinWrite` class now stubs `env_io.get_value` so it never reads the operator's real `.env`.
