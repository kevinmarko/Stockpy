# A few unpriced paper holdings froze every paper BUY for a session (2026-11-30)

**Status: Fixed in code (2026-11-30), branch `unpriced-marks-haircut`. Paper ledgers only; the
Robinhood queue is unaffected.** Operator approved the plan on 2026-11-30 after a written plan and
review. Code: `execution/unpriced_marks.py`, `execution/risk_gate.py`,
`execution/start_of_day_equity.py`, `data/paper_account_store.py`. Tests:
`tests/test_risk_gate_unpriced_marks.py`, `tests/test_unpriced_marks.py`. Walkthrough:
`.claude/unpriced_marks_haircut_walkthrough.md`.

## What happened

On Monday 2026-11-30 every automated main_pipeline paper BUY was blocked all day.

- Main paper account equity was about $995,169 (`start_of_day_equity.json`, last written for
  2026-11-27).
- `data/paper_account_store.py` values a position with no live quote at its average cost and flags
  it (`PositionSnapshot.mark_is_estimated`; `AccountSnapshot.mark_is_estimated`).
- The unpriced set per cycle (investyo.log "no live mark for"): 04:52–09:16 `[STLY]`; 10:07–10:09
  `[FUNR, STLY, MFIN, CRAC, VECA×5]` (one batch miss); 10:48–12:51 `[FUNR, STLY, CRAC]`; 13:50–17:50
  `[FUNR, CRAC]`. Intermittent quote gaps on illiquid small caps, not dead names. At its worst the
  whole set was worth about $3k at cost, about 0.3% of equity.

Three checks blocked every BUY:

1. `PreTradeRiskGate.max_position_size_check` failed closed for a BUY if ANY open position in the
   context was `mark_is_estimated`.
2. `portfolio_heat_check`: the same rule.
3. `daily_loss_limit_check`: the start-of-day equity for 2026-11-30 was never recorded, because all
   six writers (`main_orchestrator.py`, `broker_live_execution_mcp.py`, the forward-test, module,
   rule-arm and lab sleeves) recorded only from a book with zero estimated marks. With no start-of-day
   value the check fails closed for a BUY. The file still said `session_date: 2026-11-27`.

The paper lab (from 2026-12-01) has its own ledger and its own start-of-day file with the same rule,
so from its second day one unpriced lab holding would have blocked every lab BUY.

## Root cause

"Any estimated mark → fail closed" treats a $3k unknown in a $995k account the same as a $300k
unknown. The safe fact is bounded: a long position cannot be worth less than $0.

## Fix: write unpriced holdings down to $0, block above a small fraction

For a risk-increasing order only (`_increases_risk`; SELLs and exits are unchanged). U is the
ledger's unpriced value (what the store put into equity for the positions it valued at cost) and E
the account's reported equity.

- **Block, as before,** when U cannot be measured, when an unpriced position is short (no bounded
  worst case), when E is not a finite number > 0, or when
  `U / E > RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION` (new setting, default **0.005**; equal passes).
- **Otherwise:** size against `E − U`; count the context's unpriced cost as lost in the heat check,
  against `E − U`; compare `E − U` with start-of-day equity in the daily loss check.

This is strictly more conservative than "an unpriced holding is worth $0".

Why 0.5% and not 2%: `DAILY_LOSS_LIMIT_PCT` is 2% and the daily loss check now counts U as a loss,
so a 2% threshold would still freeze BUYs through the daily loss check.

**Two scopes.** The account carries the whole ledger's U (`AccountSnapshot.unpriced_value`,
`unpriced_symbols`, `unpriced_has_short`, filled by the paper store from the same marking as
`equity`). The context's positions may be a subset (main_pipeline's context excludes the sleeves)
and may come from a second marking. The ledger value used for `E − U` and the threshold is the larger
of the account's value and the context's flagged cost; the heat numerator adds only the context's
own flagged cost.

**Start-of-day equity.** One helper, `start_of_day_equity.for_risk_gate`, replaces the six writers'
copies. It records the reported E when nothing is unpriced, or when the unpriced part is measurable,
long-only and within the threshold; otherwise it only reads, as before. Why E and not E − U: with
the daily loss check comparing `E − U` now,

- a name unpriced at the start and still unpriced is counted as lost (conservative);
- a name priced at the start and unpriced now is counted as lost (conservative);
- a name unpriced at the start and priced later at value v went into the record at cost c. That
  understates the day's loss by `v_start − c` when the name was above cost at the start. To close
  this, the record lists `unpriced_symbols`, and the value returned to the gate adds
  `Σ max(0, unrealized P&L)` of those names that are priced now (their gain is treated as having
  happened before the open, so it can never hide a loss). An unreadable P&L there → no start-of-day
  value → the check fails closed.

## Residual risk (disclosed)

- A name unpriced when the start-of-day value was recorded and **closed** since is not covered by the
  adjustment: its realized P&L is in cash. If it was above cost at the start, the day's loss is
  understated by up to that gain. Bounded by the threshold at record time plus the name's move.
- The repriced-gain adjustment treats the whole gain over cost as pre-open, which can overstate the
  day's loss (conservative).
- Sizing in `main_orchestrator._execute_broker_orders` still converts Kelly weights against E, not
  E − U. At most 0.5% apart; with `MAX_POSITION_WEIGHT` 1.0 the gate's limit is the tighter one.

## Changed behaviour

- Paper BUYs resume while at most 0.5% of a ledger is unpriced (default changed: new setting).
- Sleeves, rule arms and lab arms build per-sleeve contexts on the whole ledger's account, so they now
  also see the ledger's unpriced value, threshold and unpriced shorts: stricter for them (before, only
  their own positions' flags counted for size and heat).
- Real money: no change. Only the paper store sets the new fields; `execution/queue_builder.py` and
  `execution/flatten_proposal.py` contexts never carry them, and the queue skips the account-level
  checks anyway (pinned by `TestRealMoneyContextsCarryNoUnpricedFields`).
- A context with nothing unpriced is judged byte-identically, reasons included (pinned on a grid).

## Follow-ups (not in this fix)

- Why FUNR and CRAC had no quote for a whole regular session (marking reliability; delisted or
  halted?).
- The sleeve planners still skip a sleeve whose OWN holdings are unpriced (`lab_sleeves`,
  `module_sleeves`, `forward_test_sleeves`, `rule_arm_sleeves`): sleeve-level rebalancing, unchanged.
- Closing FUNR/STLY: the operator's call.
- An alternative marking change: fall back to the last real mark (flagged stale) instead of cost.
