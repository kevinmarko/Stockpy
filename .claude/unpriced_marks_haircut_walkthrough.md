# Walkthrough: unpriced paper marks written down to $0

Plan: `.claude/unpriced_marks_haircut_implementation_plan.md` (amendments govern). Issue write-up:
`docs/known_issues/unpriced_marks_froze_paper_buys_2026_11.md`.

## The problem in one line

On 2026-11-30 a few illiquid holdings worth ~0.3% of a ~$995k paper account had no live quote, and
every main_pipeline paper BUY was blocked all day: size and heat failed closed on ANY cost-basis mark,
and start-of-day equity was never recorded (every writer refused such a book), so the daily loss
check failed closed too.

## What changed, by file

- `execution/broker_base.py` — `AccountSnapshot` gains `unpriced_value: Optional[float] = None`,
  `unpriced_symbols: tuple[str, ...] = ()`, `unpriced_has_short: bool = False`. Defaults keep every
  other source unchanged.
- `data/paper_account_store.py` — `_resolve_position_prices` returns a `_MarkedPrices` dict that
  carries its own `unpriced` tuple (the attribute `last_unpriced_symbols` is still set for its
  existing readers). `get_account`, `get_account_and_positions` and `_position_snapshots` take the
  unpriced list from that result, never from the attribute after the fact; a plain dict (a test double
  patched over the method) falls back to the attribute. `_unpriced_exposure_fields` computes
  `unpriced_value` = Σ |qty × the price equity used| over the unpriced rows (None on a non-finite or
  unreadable row; `mark_is_estimated` is then True), the sorted symbols and the short flag. No extra
  quote call.
- `execution/unpriced_marks.py` (new, pure) — `unpriced_exposure(account, positions)` unions the
  account-level fields with the positions' flags into `UnpricedExposure(any, measurable,
  ledger_value, context_value, symbols, has_short, equity, fraction)`. `ledger_value` = max(account
  value, context flagged cost) is used for E − U and the threshold; `context_value` (flagged context
  positions only, each the larger of |qty × avg| and |market value|) is the heat add-on.
  `exposure_block_reason` (unmeasurable → short → equity not > 0 → limit unusable → over the limit →
  nothing left), `sod_equity_to_record` (E, not E − U), `repriced_gain`.
- `execution/risk_gate.py` — `PreTradeRiskGate(max_unpriced_equity_fraction=None)` → settings.
  `_unpriced_verdict` replaces `_estimated_mark_symbols`. Size: limit on E − U; heat: (measured adverse
  of the priced context positions + context_value) / (E − U); daily loss: current = E − U (after the
  existing SOD / current-equity checks). The verdict's block comes before the old "equity ≤ 0 → skip"
  branch. Block wordings that `execution/gate_digest.py` parses are kept (`notional $X > max $Y (...
  of $Z equity ...)`, `portfolio heat X% > limit Y%`, `intraday P&L X% < limit Y%`); new detail is
  appended. When nothing is unpriced the old code path runs unchanged (reasons included).
- `execution/start_of_day_equity.py` — the record gains `unpriced_symbols`; `get_record`;
  `record_if_new_session(..., unpriced_symbols=())`; `for_risk_gate(account, positions, now, *, record,
  synthetic, output_dir, ledger, max_fraction)`: records via `sod_equity_to_record`, then returns the
  saved value + `repriced_gain` (None if that gain is unreadable). An unreadable `unpriced_symbols`
  makes the record unreadable (fail closed), never "none".
- The six writers (`main_orchestrator.py`, `broker_live_execution_mcp.py`,
  `execution/{forward_test,module,rule_arm,lab}_sleeves.py`) call `for_risk_gate`; the may-persist /
  abandoned checks are still evaluated inside the worker thread at write time (`record=`). The lab
  preview still uses no start-of-day value and writes nothing.
- `settings.py` — `RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION: float = 0.005` (ge 0, le 1, finite).
  `shared/env_io.py` ALLOWED_KEYS, `.env.example`, the "Risk Gate" tunables group in
  `api/pilots_api.py`, and the webapp mock fixture (`webapp/src/api/mock.ts`, which mirrors every
  tunable). Not a DANGEROUS key: only the paper store reports unpriced marks.
- `execution/entry_rule_arms.py` — comment only (what `max_position_size`'s account-wide blocks are now).

## Decisions and deviations

- **Unreadable flag row:** counted as estimated AND unmeasurable (fail closed), as amendment 7 asks.
- **Account fields read strictly:** the account flag counts only if `is True`, `unpriced_value` only if a
  real number, `unpriced_symbols` only if a sequence. An untyped stand-in (a `MagicMock` account in a
  test) reports nothing at account level; its positions still count. A real number that is NaN/inf or
  negative is unmeasurable (fail closed).
- **Daily loss also blocks on a bad verdict.** The plan lists the block conditions for the
  risk-increasing order generally; I apply them in all three checks, so a ledger over the limit is
  refused by the daily loss check too even when a start-of-day value exists (before, size/heat blocked
  only when the unpriced name was in the context; now ledger-level). Most conservative reading.
- **Two test doubles fixed, not the rule.** `tests/test_strategy_forward_test.py::_FakeBroker` and
  `tests/test_rule_arm_sleeves.py::_FakeBroker` marked positions at fixed prices but returned the
  store's offline account (which flags every name unpriced). Their `get_account` now reports the same
  marking as their positions.
- **Sizing nit (amendment 6):** `_execute_broker_orders` still converts Kelly weights against E. The
  difference is ≤ 0.5% and the gate's E − U limit binds first at `MAX_POSITION_WEIGHT` 1.0. Not
  changed (it would change paper trade sizes for no safety gain).
- **`GET /thresholds`:** not extended. No risk-gate setting is served there and no help text quotes
  one; the Settings editor shows the new key with its description.
- **Generated settings artifacts** (`docs/settings_field_census.*`, `docs/settings_liveness.json`) are
  not regenerated in the PR (repo rule since 2026-11-25; nightly job).

## Residuals

- A name unpriced when start-of-day equity was recorded and closed since: its gain above cost at the
  start is not added back (realized, in cash).
- The repriced-gain adjustment treats the whole gain over cost as pre-open (conservative).

## Follow-ups (out of scope)

- Why FUNR / CRAC have no quote for a whole regular session (marking reliability; delisted/halted?).
- Sleeve planners still skip a sleeve whose OWN holdings are unpriced (lab_sleeves, module_sleeves,
  forward_test_sleeves, rule_arm_sleeves).
- Closing FUNR/STLY: the operator's call.
- Alternative marking change: fall back to the last real mark (flagged stale) instead of cost.
- Merge after the lab's first day (2026-12-01) is verified; restart the daemon after merge.
