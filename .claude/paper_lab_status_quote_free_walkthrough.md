# paper_lab_ledger `--status` quote-free: plan, task tracker and walkthrough

Branch `goteamgo/hopeful-wright-5wloq0`. Tier: runtime (`scripts/` + `execution/`), so targeted tests plus
`scripts/local_ci.py --profile quick`.

## Problem
`scripts/paper_lab_ledger.py --status` called `store.get_account()` on the lab store, which marks every open
position at a live quote. After the first lab fill (2026-12-02: 975 positions, 499 symbols) one status run was a
~500-symbol provider pull that spilled onto yfinance, and the JSON was lost among the warnings. The
`paper-lab-ops` skill tells agents to run it after every fill day.

## Plan / task tracker
- [x] `--status` quote-free by default: cash from the `paper_account` row; positions (count, symbols, cost
      basis); equity from the latest stored `lab_sleeve_marks`, labelled `as of <date>`, `null`/`unmarked`
      when absent (never 0, CONSTRAINT #4).
- [x] `--live-marks`: the old behaviour, opt-in, documented as a quote pull.
- [x] The JSON prints even when live quoting fails (equity becomes `unmarked` with the reason); warnings go to
      stderr only (stdout handlers on the root logger are dropped for `--status`).
- [x] `paper-lab-ops` skill (First fills): `--status` is quote-free, how to check cash moved by about the filled
      cost.
- [x] Tests in `tests/test_paper_lab_ledger.py::TestStatusIsQuoteFree`.
- [x] Documentation step: `.claude/skills/paper-lab-ops/SKILL.md` and the script docstring. No `CLAUDE.md` /
      `docs/` change: no rule, command or top-level fact changed.

## What changed
- `execution/paper_lab_ledger.py::stored_snapshot(store)`: raw reads of `paper_account` and `paper_positions`.
- `execution/lab_sleeve_store.py::latest_marks_total()`: latest session's pooled NAV, `n_sleeves`, `as_of`.
  Only the pooled total leaves it: no per-sleeve NAV, so no treatment-vs-control difference can be derived
  (no-peek rule). The old status showed no per-sleeve figure either, so nothing new is exposed.
- `scripts/paper_lab_ledger.py`: `_status(live_marks=False)`, `--live-marks`, stderr routing.
- Not touched: `--set-starting-cash` path, `set_starting_cash()`, `cash_changes()` (the log is returned as before).

## Output shape (`--status`)
`quote_free`, `cash`, `positions{count,n_symbols,symbols,cost_basis}`, `equity`, `equity_label`
(`as of YYYY-MM-DD` | `unmarked` | `live quotes (--live-marks)`), `marks{state,...}`, `cash_changes`, plus the
existing `lab_status()` keys.

## Verification
See the PR's Test plan.
