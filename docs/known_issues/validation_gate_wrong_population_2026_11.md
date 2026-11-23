# Validation gate judged the wrong population (2026-11)

**Status:** Fixed in code (2026-11-21, PR `validation-gate-trading-scope`). The preflight
change is live as soon as it merges (and honestly FAILs today — see below); the order-time half
ships behind `RISK_GATE_VALIDATION_OWNER_ENABLED`, **default off** as an operator-approved
exception to the features-ship-on policy, until the live config has a replayed variant.

## Symptom

On the operator's Mac, `python scripts/preflight_check.py` failed exactly one check,
`validation_reports`, every day, with a reason listing a dozen strategies at
`deployable=False`. Nothing could make it pass short of re-tuning research strategies until
they passed — which is the overfitting the gate exists to prevent.

## Root cause — two opposite failures

1. **The preflight judged too much.** `check_validation_reports` required every one of the ~30
   `scripts/refresh_validations.py::STRATEGY_REGISTRY` entries to be deployable and fresh. Most
   of those place no orders: research candidates that honestly FAIL
   (`docs/VALIDATION_STRATEGY_FIX_LOG.md`), control variants built to be compared against
   (`paper_rules_no_regime`, `paper_rules_naive_sma200_vix`), and per-variant rows whose own
   `deployable` the registry marks as not authoritative. A check that is always red is a
   check nobody reads.
2. **The order-time check judged nothing.** `execution/risk_gate.py::minimum_validation_check`
   reads `RiskContext.validation_reports`, but none of the four production `RiskContext(...)`
   sites (`main_orchestrator.py`, `execution/queue_builder.py`, `execution/flatten_proposal.py`,
   `broker_live_execution_mcp.py`) filled it, so every order passed "not in registry — pass
   conservatively". `main_pipeline`, the one strategy that places orders automatically, had
   never been judged against its validation, and `docs/HOW_TO_GUIDE.md` said the opposite.

A subtler point: `paper_rules_family`'s `deployable=True` means *some* variant survives the
multiple-testing correction. It does not mean the configuration that is live passes on its own
(when this was diagnosed that was V0, all rules off — the one losing money,
`paper_pipeline_losses_regime_flip_entries_2026_11.md`).

## Fix

- **`execution/validation_owner.py`** (new, pure, never raises): `resolve_validation(strategy_id)`.
  For `main_pipeline` it matches the live settings to a pre-registered
  `validation/paper_rules_replay.VARIANTS` entry (regime raw/calibrated plus T/k/w, entry cap,
  sector cap, ATR stop and cooldown, run-up filter) and returns `deployable=True` only when the
  family report is deployable and ≤ 30 days old **and** that variant's own family-deflated DSR,
  Sharpe and MaxDD clear `validation/thresholds.py` (PBO is family-level, so it isn't re-used per
  variant). Missing / stale / corrupt / non-finite / unmatched → `False` with the exact reason.
  The earnings blackout and probe weight can't be replayed; when on they are disclosed after
  `| not replayed:`. Any other strategy id → `None` ("no validation owner").
- **Preflight:** `validation_reports` (blocking, name kept) judges only that verdict;
  `validation_reports_research` (new, warning-only) lists every other registered problem by name
  and names the unowned order sources. `--validation-staleness-only`: CRITICAL on the scoped
  check; WARNING with its own dedup key only for research *upkeep* problems (stale / missing /
  unreadable), never an honest FAIL.
- **Order time:** with `RISK_GATE_VALIDATION_OWNER_ENABLED` on, `main_orchestrator` resolves the
  verdict once per cycle and passes `{"main_pipeline": verdict is True}`; a non-pass withholds
  every `main_pipeline` BUY. `minimum_validation_check` now passes every SELL, so exits, ATR stops
  and RISK REDUCE always run. Flag off = no data, exactly the old behavior (golden test).

## Not changed (disclosed)

- The Robinhood `advisory`/`composed` queue, `flatten_on_kill` and MCP agent orders have **no**
  validation owner — no backtest covers the weighted-sum ensemble. Blocking them on "no owner"
  would stop the real-money path, so they are named on the research line instead of passed.
- No strategy was re-tuned. Honest FAILs stay FAILs.

## What the check says today, and why the flag ships off

#1249 (merged the same day, ahead of this PR) turned the paper rules on by default: calibrated HMM,
3 entries/day, 2 per sector, 2.5× ATR stop with 5-day cooldown, the 0.10 20-day run-up filter and a
5-day earnings blackout. That combination is **not** one of the nine replayed variants — V3RX has the
run-up filter on the raw HMM, V3 is calibrated without it — so the honest verdict is
`live paper-rules config {...} matches no pre-registered variant (unvalidated)`, and preflight
`validation_reports` FAILs with that reason until a matching variant is replayed and passes (or the
config changes to one of the nine).

The repo's default-value policy (2026-11-21) is that features ship on. This flag is a stated
exception, chosen by the operator: on, it would withhold every `main_pipeline` paper BUY from the
next cycle on (exits still run) because the live config is unvalidated by construction, stalling the
feature-freeze count at 26/30.

**Follow-up done (2026-11-21, PR `paper-rules-v3x-variant`):** V3X
(`paper_rules_v3x_caps_stop_runup` = V3 + the 0.10 run-up filter) is registered in
`validation/paper_rules_replay.VARIANTS`, and the shipped defaults now resolve to it
(`tests/test_validation_owner.py::TestShippedDefaultsHaveAnOwner`). The family grew to 10 trials
(effective 15), so every variant's DSR deflates for one more trial. The replay needs the network
and the full 2005+ history, so it was not run in the cloud: until the operator's Mac re-runs
`paper_rules_family,paper_rules_v3x_caps_stop_runup`, preflight FAILs with
`paper_rules_family: no diagnostics for variant V3X` — a more specific reason that names the next
step. After the re-run it reports V3X's own verdict (and `live calibration differs` if the
pre-2025 calibration picked a cell other than the shipped T/k/w). The flag stays off until then.

**Re-run done (2026-11-21, Mac): V3X FAILS.** Single-variant harness entry: CPCV Sharpe 0.326
(< 0.50), one-trial DSR 0.919 (< 0.95), PBO 0.000, MaxDD 2.1%. Preflight's owner judges different
numbers from the diagnostics side report: the full-sample Sharpe (0.107 on this run) and the DSR
deflated for 15 effective trials. On the 2026-11-23 re-run, preflight printed Sharpe 0.134 and
DSR(15) 0.132. The two sets don't compare. No `live calibration differs` warning. The live configuration is not validated, so the
flag stays off. Details: `docs/VALIDATION_STRATEGY_FIX_LOG.md`.

**Follow-up bug (2026-11-23): the owner looked for the diagnostics in the wrong file.**
`execution/validation_owner.py` read `paper_rules_diagnostics` from
`reports/paper_rules_family_validation_summary.json`. That file is written by the harness
(`_write_json_summary`, from `to_summary_dict()`), which never includes the diagnostics.
`scripts/refresh_validations.py::_validate_single_strategy` adds them only to its in-memory summary
and saves them to the side report `reports/paper_rules_family_paper_rules_diagnostics.json`. So on
real reports the owner always FAILed with "paper_rules_diagnostics missing", whatever variant was
live and however it scored. It could never PASS. The V3X verdict above came from reading that side
report by hand, not from preflight.
**Fix:** the owner reads an embedded key if one is present, else the side report
(`validation_owner.diagnostics_path`), and accepts it only when its `replay_span` equals the
summary's `start_date`..`end_date`. Both are the replay's own first and last dates, so equal spans
mean the same run. A missing or mismatched span FAILs closed and names both spans. File mtimes are
not used, because the harness re-writes summaries during the family recompute. **Why tests missed
it:** the reader's fixture embedded the diagnostics in the summary, a layout no writer produces.
The fixture now writes the real layout by default, and
`tests/test_validation_owner.py::TestWriterReaderContract` drives the real `run_validations`
writer and reads its output with the owner. With the old lookup restored, 23 tests fail. No re-run
is needed: existing Mac reports now give V3X's own verdict (a FAIL, per the numbers above).

## Tests

`tests/test_validation_owner.py` (resolver), `tests/test_preflight.py`
(`TestValidationReportsTradingScope`, `TestValidationReportsFireAlert`,
`TestValidationStalenessOnlyFlag`), `tests/test_risk_gate.py` (SELL exemption),
`tests/test_pipeline_validation_owner_wiring.py` (flag off/on golden order lists). Each was
confirmed to fail against the pre-fix source.
