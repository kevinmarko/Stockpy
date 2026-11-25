# Plan: register paper-rules variant V3X (the configuration that's actually live)

Slug `paper-rules-v3x-variant`, branch `paper-rules-v3x-variant`, one PR. This is the follow-up the operator chose on 2026-11-21 ("Off now + add variant").

## Context
PR #1254 made preflight `validation_reports` judge `main_pipeline` by matching the live paper-rules settings to one entry of `validation/paper_rules_replay.VARIANTS` (via `execution/validation_owner.py::match_variant`).

Since #1249, the live defaults are:
- the calibrated HMM;
- 3 new entries per day;
- 2 positions per sector;
- a 2.5× ATR stop with a 5-day cooldown;
- the 0.10 20-day run-up filter;
- the earnings blackout, which can't be replayed and is only disclosed.

No variant has that combination. V3 is calibrated but has no run-up filter. V3RX has the run-up filter but uses the raw HMM. So preflight honestly FAILs with "matches no pre-registered variant", and `RISK_GATE_VALIDATION_OWNER_ENABLED` can't be turned on.

Goal: replay exactly what trades, so the operator's Mac run can give it a real verdict.

## Design

### 1. Add V3X (`validation/paper_rules_replay.py`)
```python
"V3X": VariantSpec("V3X", "paper_rules_v3x_caps_stop_runup", "calibrated",
                   entry_cap=MAX_NEW_ENTRIES_PER_DAY, sector_cap=MAX_POSITIONS_PER_SECTOR,
                   atr_stop_multiple=ATR_STOP_MULTIPLE, cooldown_days=STOP_REENTRY_COOLDOWN_DAYS,
                   max_runup_20d=MAX_RUNUP_20D,
                   description="V3 + skip BUYs whose 20-day run-up (ROC_20) is above 0.10 (the live defaults since #1249)"),
```
- It goes right after V3 in the dict (the order matters only for the display).
- It reuses the existing constants and mechanics, so no new code paths are needed:
  - the run-up skip already exists for V0X and V3RX;
  - the calibrated regime and its `calibration_cell` already exist for V1, V2 and V3.
- **Multiple testing, done honestly:**
  - `N_VARIANTS` goes from 9 to 10, so `EFFECTIVE_TRIALS` goes from 14 to 15. Every variant's diagnostic DSR now deflates for one more trial.
  - The family's CPCV DSR and PBO automatically count `n_trials=10`, because the family `strategy_fn` returns every variant.
  - V3X is added **after** results were seen (post-#1249, post-#1251), so it is **not pre-registered**. All of its inputs were fixed before any result:
    - the 0.10 ceiling was declared 2026-11-20;
    - the caps, the stop and the calibration grid are unchanged.
    It is the existing V3 plus the existing filter, chosen because it is what ships, not because of how it performed. The module docstring and comments say exactly that.
  - Nothing is re-tuned. If V3X fails on its own, the FAIL stands.
- Update the docstring "VARIANTS" paragraph and the `GRID_EXTRA_TRIALS` comment, from "nine / 14" to "ten / 15", with the V3X note.

### 2. The registry follows automatically
`scripts/refresh_validations.py` registers one entry per `VARIANTS` item, plus `paper_rules_family`.
- I'll confirm this by reading the registration loop.
- I'll update the "Nine PRE-REGISTERED variants…" comment block (around `:2702`) and the "all nine" docstrings at `:2746` and `:2964`.
- Then I'll regenerate `cli_introspect/command_manifest.json` and `completions/investyo.zsh` if their strategy lists change.

### 3. The resolver already handles it
No code change is needed in `execution/validation_owner.py`.
- `match_variant` compares regime, caps, stop, cooldown and run-up, so the live defaults resolve to **V3X**.
- `_calibration_mismatch` checks the live (T, k, w) against the replay's chosen cell. If the pre-2025 calibration picks a different cell from the shipped settings, preflight says so: "live calibration differs from the validated cell", an honest FAIL.
- **Until the Mac re-runs the family**, the existing report has no V3X diagnostics. The resolver fails closed with "paper_rules_family: no diagnostics for variant V3X". The FAIL message changes from "matches no variant" to that, and it names the next step.

## Tests
- **`tests/test_paper_rules_replay.py`:**
  - V3X equals V3 plus the 0.10 ceiling, and is calibrated. Extend `test_v0x_and_v3rx_are_v0_and_v3r_plus_the_pre_declared_ceiling` to three pairs.
  - The `max_runup_20d == 0` invariant now excludes V3X too.
  - The registered strategy-ID list at `:741` gains `paper_rules_v3x_caps_stop_runup`.
  - `N_VARIANTS == 10` and `EFFECTIVE_TRIALS == 15`.
- **`tests/test_refresh_validations.py:204`:** `len(paper) == N_VARIANTS + 1 == 11`, and `EFFECTIVE_TRIALS == 15`. Add V3X to the registered-pairs check at `:197`.
- **`tests/test_validation_owner.py`:**
  - **New:** the real `settings.Settings()` defaults resolve to `"V3X"`. That's the key regression: it fails on today's code, which returns None.
  - **New:** an end-to-end check with a fixture family report that has no V3X diagnostics gives False, "no diagnostics for variant V3X". With V3X diagnostics that pass, and a calibration cell equal to the live (T, k, w), it gives True.
  - Update any existing test that asserted the live defaults are unmatched.
- **`tests/test_preflight.py`:** update any assertion that expects the "matches no pre-registered variant" text for today's defaults.
- **Revert check:** the new tests fail with the `VARIANTS` entry removed.

## Documentation
- **`docs/signals/regime_multiplier.md`:** add a V3X row to the variants table (no result yet: "pending Mac replay") and a short note that it was added after results, plus the trial count going to 10/15.
- **`docs/VALIDATION_STRATEGY_FIX_LOG.md`:** a 2026-11-21 entry. V3X was registered so the live configuration has an owner. It was not run in the cloud, because the replay needs the network and the full history. The trial count rose, so the published 9-trial numbers are superseded at the next run.
- **`docs/known_issues/validation_gate_wrong_population_2026_11.md`:** in "What the check says today", the config now maps to V3X; preflight FAILs until the Mac re-run, then reports V3X's own verdict.
- **`docs/RUNBOOK.md` §3.4 (`:504`):** the same update, plus the exact re-run command:
  `python -m scripts.refresh_validations --strategies paper_rules_family,paper_rules_v3x_caps_stop_runup --start 2005-01-01 --workers 1 --json`
- **`docs/known_issues/README.md`:** refresh that row's status text.
- **`.claude/paper_rules_v3x_variant_{implementation_plan,task,walkthrough}.md`.**
- `CLAUDE.md` is unchanged (no rule changes).

## Defaults changed by a `git pull`
None. Live trading behavior is untouched; this only adds a replay variant. `RISK_GATE_VALIDATION_OWNER_ENABLED` stays off; turning it on is the operator's call after the Mac result.

## Verification
1. Targeted: `test_paper_rules_replay`, `test_refresh_validations`, `test_validation_owner`, `test_preflight`, `test_pipeline_validation_owner_wiring`, `test_agent_docs_sync`.
2. Revert check, as above.
3. `scripts/preflight_check.py` here against the real reports dir. Expect `validation_reports` FAIL with "no diagnostics for variant V3X".
4. A small offline smoke test: run the replay for V3X on a synthetic panel, the same way the existing `test_paper_rules_replay` fixtures do. It should give finite returns and apply the run-up skip, proving the calibrated + run-up combination executes.
5. `make local-ci ARGS="--profile pr"`, with the table in the PR. Then a ready PR, self-review, merge and sync.

**On your Mac afterwards:** run the re-run command above (about 1/9 longer than the last family run), then `python scripts/preflight_check.py`.
- **V3X PASS:** turning `RISK_GATE_VALIDATION_OWNER_ENABLED` on is safe to consider.
- **V3X FAIL:** the live configuration isn't validated, and the flag would stop paper BUYs. That's a decision for you, with the numbers in hand.
