# Paper track record integrity (2026-11): walkthrough

Findings with full evidence: `.claude/paper_track_record_integrity_2026_11_findings.md`.

## What was built

`tests/test_paper_track_record_integrity_e2e.py`: one offline scenario, rebuilt for each of its 15
tests on the root conftest's isolated DBs. These are the paper + `transactions_store` temp file,
which `feature_freeze_status`'s own read-only store also opens, and the rule-shadow temp file.

How it drives the stores, and why:

- **Fills go through `PaperAccountStore.apply_fill`**, the single write path behind the paper
  broker. That is where strategy tagging, position netting, fee proration, the
  `transactions_store` bridge and its exclusion rules all happen. Driving the sleeve runners
  themselves would need market data and add nothing to the ledger-level properties. Their ids come
  from the real constructors (`sleeve_id`, `module_sleeve_id`, `rule_arm_id`), so a change to the
  id convention breaks this test.
- **A fake clock** (`data.paper_account_store.datetime`) puts entries and exits on real dates:
  before and after `KELLY_SAMPLE_START_DATE`, and on the S2 shadow study's start day. That makes
  the date cut and the shadow ledger behave as they do live.
- **The real `EXCLUDED_TRADES` row** (SPY, paper trade #2) is reproduced exactly, so the exclusion
  is matched as it is live. A second, fixture-only exclusion is added after its trade closed. That
  is the order it happens in reality, and it exercises Kelly's read-side exclusion of a row that
  was already bridged.
- **Shadow legs** come from the real `run_rule_shadow` on the real paper store. Each run asserts
  that the paper and Kelly ledgers' row counts did not move.
- **A daemon restart** is simulated by disposing the store and opening a new one on the same DB.
  The close after it is retried with the same order id (a no-op) and again with a new id (refused).

## What it found

One FAIL: the per-strategy Kelly path sampled every row tagged with the strategy id, ignoring
the model-trade policy and the cutover date (n = 7 vs 5). It was latent, because no production
caller passes a `strategy_id`. Fixed in `sizing/kelly.py::_per_strategy_model_sample`; see
`docs/known_issues/per_strategy_kelly_sample_bypassed_model_policy_2026_11.md`.

The other seven properties passed. Mutation checks showed their assertions do bite: dropping the
freeze exclusion, keeping sleeves in the risk filter, or bridging module sleeves each makes a test
fail.

## Small refactor

`main_orchestrator` now builds `RiskContext.open_positions` with
`execution/module_sleeve_ids.py::main_pipeline_risk_positions` (the same filter it had inline).
Three older tests that pinned the inline source string, or tested a hand copy, now call the helper.

## Why the per-strategy fix is safe

- The aggregate path is untouched apart from sharing `_kelly_sample_since()`, the same settings
  read moved into a function. All 111 Kelly tests and the 34 files that import `sizing.kelly` pass.
- The per-strategy weight can only shrink: same or fewer sample trades, and a ramp on the smaller n.
- The tests covering the per-strategy mechanics run on synthetic ids and dates, so they now
  allowlist those ids and lift the date cut in a fixture. The policy is tested separately
  (`TestModelEvidenceOnly`).

## Operator items

1. Partial-close counting (close events vs round trips), before any partial-exit rule ships.
2. `pipeline_owned` keeps option-contract symbols; Kelly's policy drops them. Nothing differs today.
3. Off-limits areas were not touched: the Robinhood queue, `agentic_*`, risk-gate and kill-switch
   decisions, `DANGEROUS_KEYS`, real-money defaults.
