# `PUT /llm/setting` ignored a stored runtime-flags override (2026-11)

**Status:** Fixed 2026-11-25 (T4 bug sweep, `api/` slot). Severity S3.

## Symptom

An AI Control Center write (`PUT /llm/setting`) reported success and took effect in the API process, but the
old value came back on the daemon's next runtime-flags refresh and after every restart.

## Root cause

Settings precedence is shell env > runtime-flags store (`output/runtime_flags.json`) > `.env` > default. The
endpoint wrote `.env` through `shared/env_io.write_setting` and patched the in-process `settings` singleton, but
never touched the store. Several of its keys are also written to the store by other editors:
`SENTIMENT_LLM_VERIFICATION_ENABLED` / `_PROVIDER` by `PUT /settings/sentiment`, and `LLM_COMMENTARY_ENABLED`,
`OPAL_RESEARCH_ENABLED`, `RAG_PORTFOLIO_CONTEXT_ENABLED`, `GRAVITY_AI_RUNNER_ENABLED` by `PUT /settings/reference`
(both live-apply via `runtime_flags_writer.write_override`). Once a key had a stored override, a later
`/llm/setting` write to it was silently shadowed. This broke the CLAUDE.md rule "a `.env` write of a key must
also update or clear that key's runtime-flags store override", which `PUT /data/universe` already followed.

## Fix

After the `.env` write, `set_llm_setting` calls `runtime_flags_writer.sync_override_after_env_write(key, value)`:
it rewrites the stored override when one exists and does nothing otherwise. A sync failure is logged and never
fails the write (the `.env` write stands).

## Test

`tests/test_pilots_api_llm_setting_store_sync.py`: seeds a store override `True`, writes `False` through the
endpoint, and asserts the store now says `False` (it said `True` before the fix); also that no override is
created when none existed, and that a sync failure still returns 200.

## Related

The same shape on `PUT /observability/macro-gate` (`MACRO_REGIME_GATE_ENABLED`, a `DANGEROUS_KEYS` member) is
left as an operator item, O1 in `.claude/bug_sweep_api_2026_11_findings.md`. The interval and strategy-modules
writers have it too but their keys are not writable to the store through any API editor (P1 there).
