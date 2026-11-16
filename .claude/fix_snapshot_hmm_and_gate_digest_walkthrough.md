# Fix snapshot HMM + gate digest — walkthrough

Branch `fix-snapshot-hmm-and-gate-digest`. Operator-approved bug fix + observability (allowed
under the step 7 feature freeze). No trading behavior changed: risk gate, sizing, queue builder,
broker path untouched.

## FIX 1 — `state_snapshot.json` macro fields

**Root cause.** `main_orchestrator._write_state_snapshot` read `hmm_risk_on_probability`,
`market_regime` and `sahm_rule` from `macro_raw`, the raw FRED dict, which only ever holds
`T10Y2Y`/`BAMLH0A0HYM2`/`UNRATE`/`VIXCLS` (`data_engine.py::fetch_macro_raw_detailed`). So the
live snapshot always showed `null` / `"UNKNOWN"` / `0.0` while `risk_gate.hmm_regime_check` read the
real DTO value (0.0 today → risk-off 1.0 → every BUY blocked). `market_regime` was the same bug;
so was `sahm_rule` (a fabricated 0.0).

**Changes.**
- `main_orchestrator.py`: `_write_state_snapshot` gained `hmm_risk_on_probability`,
  `market_regime`, `sahm_rule`, `macro_fabricated_keys` (all default `None`; the old `macro_raw`
  keys stay as fallbacks so existing callers/tests are unchanged). New helper
  `_snapshot_regime_label`. `vix`/`yield_curve`/`high_yield_oas`/`sahm_rule`/
  `hmm_risk_on_probability` go through `_safe_float_or_none` (missing/NaN/inf → null; real 0.0 kept);
  any key in `macro_fabricated_keys` → null. Per-signal `hmm_risk_on` → `_safe_float_or_none`
  (was a bare `NaN` token when the HMM did not run, or a fabricated 0.0 when the column was missing).
- `dto_models.py`: `MacroEconomicDTO(sahm_used_fallback: Optional[bool] = None)` — reporting-only,
  not read by `killSwitch`/`market_regime`.
- `pipeline/production_steps.py`: `MacroStep` passes `sahm_used_fallback`; `StateSnapshotStep`
  passes the DTO's HMM probability, regime, Sahm (only when `sahm_used_fallback is False`) and
  `ctx.market.last_macro_raw_fabricated_keys`.

**Why a DTO attribute and not `context_extras`.** `MacroStep` runs on `run_pipeline`'s inner
`RunContext`; only `macro_dto` is handed back to the outer context `StateSnapshotStep` runs on, so
an extras key would never reach it.

**Consumers checked** (all already accept `null`): `pilots/observability.py`,
`investyo_mcp_server.py` regime widget, `scripts/daily_briefing.py`, `scripts/export_notebooklm.py`,
`pilots/symbols.py` (`cf`), webapp `types.ts` / Observability / MacroRegimeBanner / SymbolDetail,
`scripts/snapshot_diff.py`. `api/data_api.py::get_macro_sentiment` still turns null into 0.0 —
same number it got before, so no output change; left as a follow-up (see the known-issues doc).
No top-level snapshot key was added or removed: the parity schema pin is unchanged.

**Effects to expect after merge + daemon restart.** Snapshot shows the real HMM probability
(today 0.0), the real regime and Sahm. `pilots/scoring.py` now uses regime-specific weights for its
read-side ranking (what `strategy_engine.py` actually used); `snapshot_diff` reports one
`UNKNOWN → <regime>` change on the first new snapshot.

## FIX 2 — `execution/gate_digest.py`

`python -m execution.gate_digest [--json] [--queue PATH] [--output-dir DIR] [--history [--days N]]`.
Read-only. Per intent: symbol, side, action, target_notional, qty, gate_allowed, allow_place and
each reason parsed into check / observed / threshold / comparator / unit / fields. Explicit
per-check patterns mirror `risk_gate.py`'s f-strings; unmatched text stays `parsed=False` with no
numbers. Summary: blocked intents per check (each check counted once per intent),
gate-passed-not-placeable, malformed, blocked-without-reason, plus the first-failure note.
`--history` streams `risk_gate_blocks.jsonl` (23k+ lines live) into per-ET-day per-check counts,
counting corrupt lines / bad timestamps. Missing/corrupt/wrong-shape input → `status:
unavailable`, exit 2; unexpected exceptions are caught the same way.

Live smoke run (read-only, real `~/.stockpy_local/output`): 3 intents (CRAC/MFIN/WFC, $50 each,
mode=review), all `hmm_regime: observed 1.000 > threshold 0.800`, `blocked_by_check={hmm_regime: 3}`.
`--history --days 30`: 2438 rows, 0 corrupt; portfolio_heat dominated 10-19..11-13, hmm_regime
alone on 11-16.

## Tests (run this session)

- `tests/test_state_snapshot_parity.py` — new `TestMacroFieldsFromLiveDto` (14),
  `TestStateSnapshotStepThreadsLiveDto` (3), `TestMacroStepDisclosesSahmFallback` (2). Snapshot
  files are read with a strict JSON loader that rejects `NaN`/`Infinity`.
- `tests/test_gate_digest.py` — 47 tests, including `TestParsersTrackRiskGateWording`, which builds
  reasons from the real `PreTradeRiskGate` checks (hmm_regime, max_position_size, stress_scenario)
  so a wording change in `risk_gate.py` fails a test. `portfolio_heat` is not generated that way:
  its failing branch sends an alert.
- Targeted run: see the PR body for the verbatim counts.

## Not verified

- No live daemon cycle was run (shared machine; daemon restart is the operator's). The live
  snapshot will only show the fix after merge + `launchctl kickstart -k` of the stack.
- Full `make local-ci` not run here (integrator runs it).

## Index entries for files this agent was told not to edit

- `docs/architecture/testing.md`: add `tests/test_gate_digest.py` — "`execution/gate_digest.py`:
  reason parsing per risk-gate check (incl. reasons generated from the real checks), queue summary,
  `--history` per-day counts, fail-closed unavailable/exit 2". Also note the three new classes in
  `tests/test_state_snapshot_parity.py` (macro fields from the live DTO).
- `CLAUDE.md`/`AGENTS.md` (optional, Commands block): `python -m execution.gate_digest [--json]
  [--history]   # why the queue's intents were gated (read-only)`.

## Follow-up commit — honesty-audit findings on PR #1167

| Finding | Fix |
|---|---|
| F1 `macro_kill_switch` reason showed placeholder VIX/Sahm when the switch fired on `data_unavailable` | `risk_gate.macro_kill_switch_check` wording only (verdict unchanged): `macro kill switch active (macro data unavailable, failing closed; regime=...)`; measured trips append `; inputs measured` (only when `data_unavailable is False`). Digest: `macro_data_unavailable: true` form with no VIX/Sahm; numeric form carries `values_may_be_defaults` (`true` unless the marker is present, so legacy rows are flagged). |
| F2 HTML report fabricated `T10Y2Y 0.5` / `OAS 3.5` / `Sahm 0.3` / real yield `4.0-2.0` / regime `NEUTRAL` | `StateSnapshotStep` uses `_macro_raw_reading` + DTO Sahm (only when real) + real yield `None` + regime from the DTO or `UNKNOWN`; template renders `None` as "unavailable"; `generate_html_report` defaults (-0.25/6.0/0.6/2.5) → `None`. |
| F3 `kelly_target`/`price`/`advisory_conviction`/`advisory_position_pct` `float(x or 0.0)` | `_safe_float_or_none`; whole snapshot through `_json_safe` + `allow_nan=False` (live + history copy). Consumers checked (see the known-issues doc). |
| F4 text digest hid deferred account checks | Prints "account checks not yet run (deferred to <owner>): ..." or "not recorded"; JSON adds `account_checks_owner`. |
| F5 history dropped out-of-window rows silently | `n_before_window` and `n_future_dated` counted and printed; test asserts every line is accounted for. |
| F6 fail-closed `RECESSION` indistinguishable from measured | New snapshot key `macro_data_unavailable` (DTO `data_unavailable`, `null` without a DTO). Additive; parity pin is a subset check, `test_main_orchestrator` key check is a subset check. |
| Broader wording tests | `TestParsersTrackRiskGateWording` now generates real reasons (gate built with `side_effects=False`, so no alerts / block-log writes) for hmm_regime, max_position_size, portfolio_heat, daily_loss_limit, max_correlation, market_hours, stress_scenario and macro_kill_switch (measured, `data_unavailable=True` with a real `MacroEconomicDTO`, and an object without the flag). |
