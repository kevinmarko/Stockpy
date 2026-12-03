# Batch review 15, br016 and br017: walkthrough (2026-12-02)

Follow-up to `docs/known_issues/batch_review_15_fixes_2026_12.md` (PR #1618), which left br016
and br017 open. Both come from the paper-sleeves ledger PR #1617 and have no live effect today
(the sleeves switch is 2026-12-07, and the runners refuse to re-buy on the sleeves ledger a name an
arm still holds on main). Plan, as agreed with the operator in the task prompt: key the merges by
ledger, add the default-database guard, one test file, doc rows and footer, quick-tier gate.

## br016: one arm, one name, two ledgers

`execution/rule_study_read.py::_load_sleeve_legs` merged each ledger's open-position entry time,
entry fees, market cap and sleeve cash into dicts keyed `(strategy_id, SYMBOL)` with `setdefault`,
main first, and flattened both ledgers' open positions into one list per arm. An arm holding ZZZ on
both ledgers produced two open legs that both carried main's values.

- The read now tags each open position with `ledger` and keys the four maps
  `(ledger, strategy_id, SYMBOL)`.
- `sleeve_legs_from_rows` looks an open leg up by `(ledger, sid, SYMBOL)` when the position carries
  `ledger`, else by the old `(sid, SYMBOL)`. The fallback keeps the existing single-ledger callers
  and tests working; in the pooled read every position is tagged, so the two key shapes never mix.

`pipeline/advisory_inputs.py::_rule_arm_sleeve_symbols` did the same with entry times, so the
universe's newest-first order used main's older entry. It now keeps `("main"|"sleeves", sid, sym)`
keys; the existing `max()` per symbol then picks the newer entry.

## br017: a non-default database never reads the production sleeves ledger

`pilots/paper_outcomes.py` already read the sleeves ledger only when its `db_url` was the main
ledger. Three readers did not: `execution/module_sleeve_study.py::load_rows` (M1; what
`pilots/experiments.py` calls with the caller's `db_url`), `pilots/forward_tests.py::forward_test_rows`,
and `execution/paper_sleeves_ledger.py::reader_stores` (the shared pooled-read helper, same gap).

- New `paper_sleeves_ledger.is_main_database(url)` / `is_main_store(store)`: None, or a URL naming
  the resolved main paper database (string match, or `db_config.same_database` for two parseable
  URLs, so a relative and an absolute path to one SQLite file match). An unparsable URL, or a store
  with no resolved `_db_url` (a test fake), is not main: it is read alone.
- The three readers check it before opening the sleeves ledger; `paper_outcomes._is_main_default`
  delegates to it.
- `pilots/paper_portfolio.py::compute_portfolio(store=...)` has the same shape. Left to br015
  (sleeves PR 3 reworks that payload for webapp ledger awareness); noted in the doc row.
- Other `sleeves_reader_store` callers (report card, rule-study reads, universe) always build the
  default main store themselves, so they cannot hit this.

## Tests

`tests/test_batch_review_15_br016_br017.py` (9 tests, real SQLite stores: the conftest-redirected
main ledger and `psl.open_sleeves_store()`). Run against `origin/main` (eaca787) code with the new
test file: 7 fail, 2 pass. The two that pass there are deliberate regression pins (the untagged
two-part key, and `paper_outcomes`' guard behavior).

Two existing tests in `tests/test_paper_sleeves_ledger_switch.py` built "main" on a temp database
and expected the sleeves ledger to be pooled with it. They now declare that temp database the main
ledger (`_as_main_ledger`, a monkeypatch of `main_paper_database_url`); their assertions are
unchanged.

## Verification

See the PR body for the targeted test run and the `scripts/local_ci.py --profile quick` table.

## Defaults changed

None.
