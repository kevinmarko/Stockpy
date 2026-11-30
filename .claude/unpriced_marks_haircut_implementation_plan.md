# Plan: unpriced paper marks — write them to $0 instead of freezing every BUY

Branch `unpriced-marks-haircut` (Mac worktree). Operator approved building it on 2026-11-30 ("please build"),
after a written plan + Fable review. Read at origin/main 570699a5.

## Evidence (2026-11-30, Mac)
- Main paper account equity ≈ $995,169 (start_of_day_equity.json, last written for 2026-11-27).
- `data/paper_account_store.py` values a position with no live quote at its average cost and flags it
  (`PositionSnapshot.mark_is_estimated`, `AccountSnapshot.mark_is_estimated`).
- Unpriced set per cycle today (investyo.log "no live mark for"): 04:52–09:16 `[STLY]`; 10:07–10:09
  `[FUNR, STLY, MFIN, CRAC, VECA×5]` (one batch miss); 10:48–12:51 `[FUNR, STLY, CRAC]`; 13:50–17:50
  `[FUNR, CRAC]`. Intermittent quote gaps on illiquid small caps, not dead names. Cost value of the
  whole set at its worst ≈ $3k ≈ 0.3% of equity.
- **Three checks blocked every main_pipeline BUY all day:**
  1. `PreTradeRiskGate.max_position_size_check` — fails closed for a BUY if ANY context position is
     `mark_is_estimated` (execution/risk_gate.py ~435).
  2. `portfolio_heat_check` — same rule (~500).
  3. `daily_loss_limit_check` — start-of-day equity for 11-30 was never recorded, because every SOD writer
     records only from a book with zero estimated marks; with no SOD the check fails closed for a BUY.
     `start_of_day_equity.json` still says `session_date: 2026-11-27`.
- Main_pipeline's RiskContext = `main_pipeline_risk_positions(open_pos)` (main_pipeline + Manual, no
  sleeves); `account` = whole paper account. The sleeves build their own contexts (own positions, same
  account). The paper lab (from 12-01) has its own ledger/account and its own SOD (`ledger="lab"`) with the
  same "zero estimated marks" rule, so from day 2 one unpriced lab holding would block every lab BUY.

## Rule (strictly conservative relative to "unpriced is worth $0")
For a risk-increasing order only (`_increases_risk`; SELLs/exits unchanged):
- Let U = gross cost value of the ledger's unpriced positions (what the store put into equity for them),
  E = the account's reported equity.
- **Block (fail closed, as today)** when any of: an unpriced position is SHORT (no bounded worst case);
  U cannot be measured (account flagged estimated but no finite value); E is non-finite or ≤ 0 while
  anything is unpriced; **U / E > `RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION`** (new setting, default 0.02).
- **Otherwise write the unpriced positions to $0:**
  - position size: limit = `max_position_size_pct × (E − U)`.
  - heat: adverse = measured adverse P&L of priced context positions + cost value of the context's unpriced
    positions (worst case: worthless); heat = adverse / (E − U).
  - daily loss: current equity = E − U.

### Start-of-day equity (six writers)
`main_orchestrator.py` (~2089), `broker_live_execution_mcp.py` (~245), `execution/forward_test_sleeves.py`
(~743), `execution/module_sleeves.py` (~808), `execution/rule_arm_sleeves.py` (~1711),
`execution/lab_sleeves.py` (~466, lab ledger) each do
`if account and not any(estimated) → record_if_new_session(account.equity) else get()`.
Replace with one helper: record **the reported equity E** when nothing is unpriced, or when U is measurable,
long-only and U/E ≤ the threshold; otherwise `get()` as today.
Why E and not E − U: with the daily-loss check comparing against current **E − U**:
- name unpriced at SOD and still unpriced now → loss overstated by its cost (conservative, ≤ threshold);
- priced at SOD, unpriced now → overstated by its value (conservative);
- unpriced at SOD, priced later at value v → SOD error is (cost − v_sod): conservative when the name is
  below cost; understates the loss by (v_sod − cost) only when an unpriced name sits ABOVE its cost.
  Recording E − U instead would understate by the whole v_sod in that case, so E is the tighter choice.
  This residual is disclosed (doc + docstring), not hidden.

## Changes
A. `execution/broker_base.py::AccountSnapshot`: add `unpriced_value: Optional[float] = None` (gross
   |qty × avg_entry_price| of the positions valued at cost, whole ledger; None = the source doesn't report
   it), `unpriced_symbols: tuple[str, ...] = ()`, `unpriced_has_short: bool = False`. Defaults keep every
   non-paper source (Robinhood queue, tests) byte-identical.
B. `data/paper_account_store.py`: `get_account()` and `get_account_and_positions()` fill them from the
   same `last_unpriced_symbols` / positions they already have (no extra quote call).
C. New `execution/unpriced_marks.py` (stdlib + broker_base only, pure):
   `unpriced_exposure(account, positions) -> UnpricedExposure(value, symbols, has_short, measurable,
   fraction)` — union of the account-level fields and the given positions' `mark_is_estimated` flags;
   value = max(account.unpriced_value, Σ |qty×avg_entry| of the flagged positions) (whichever is larger:
   conservative); measurable=False when the account is flagged but `unpriced_value` is None/non-finite, or a
   flagged position's qty/avg is non-finite. `sod_equity_to_record(account, positions, max_fraction) ->
   float | None`.
D. `execution/risk_gate.py`: `PreTradeRiskGate(max_unpriced_equity_fraction=None)` → settings default;
   `_unpriced_verdict(context)`; the size / heat / daily-loss checks as above. Reasons name the symbols,
   U, the fraction and the threshold; a pass with U > 0 says "sized against $X priced equity ($Y unpriced
   valued at $0)". Finite, fully priced inputs → byte-identical results (reasons included).
E. The six SOD writers call `unpriced_marks.sod_equity_to_record(...)`.
F. `settings.py`: `RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION: float = 0.02`, ge=0, le=1, finite. Not a
   DANGEROUS key (it can only relax a paper-only condition: no Robinhood source ever flags an estimated
   mark — verify in `execution/queue_builder.py` and pin with a test). Whatever settings-registry tests
   need (keysets / census) updated per repo pattern.

## Out of scope (follow-ups, recorded in the walkthrough)
- Why FUNR / CRAC have no quote for a whole regular session (marking reliability; maybe delisted/halted).
- Sleeve planning rules that skip a sleeve whose OWN holdings are unpriced (lab_sleeves ~496,
  module_sleeves ~384, forward_test ~355, rule_arm ~1561): sleeve-level rebalancing, unchanged.
- Closing FUNR/STLY (operator's call; asked separately).

## Tests
- New `tests/test_risk_gate_unpriced_marks.py`:
  - 0.3% unpriced long → BUY passes size (limit uses E − U), heat includes the cost as adverse, daily loss
    uses E − U; a notional that passes on E but not on E − U is blocked.
  - U/E just over / at / under the threshold (boundary: `>` blocks, `==` passes).
  - unpriced short → blocked; account flagged with `unpriced_value=None` → blocked; non-finite U → blocked.
  - SELL with unpriced positions → passes as today.
  - Context with estimated positions but an account without the new fields (old callers/tests) → value
    from positions; still conservative.
  - Fully priced / no-flag contexts → identical results to the current code on a parametrized grid.
  - `run_all` end-to-end: 0.3% unpriced → BUY approved; 3% → blocked.
- `unpriced_marks` unit tests (exposure union/max, SOD helper incl. lab ledger shape).
- Paper store: `unpriced_value` equals Σ qty×avg_entry of the unpriced positions; `get_account` and
  `get_account_and_positions` agree; short flagged.
- Update existing tests that pin "SOD not recorded when any mark is estimated" (grep tests/ for
  `mark_is_estimated` + `start_of_day`) to the new rule, adding the over-threshold case that still skips.
- Robinhood queue: a test that `queue_builder` contexts never carry estimated marks/unpriced value.

## Docs
- `docs/architecture/execution.md` (risk gate: unpriced-mark rule + SOD rule).
- `docs/known_issues/unpriced_marks_froze_paper_buys_2026_11.md` + README row (evidence above, the
  residual SOD case, follow-ups).
- RiskContext / check docstrings. `docs/RUNBOOK.md`: where to look when BUYs say "unpriced".
- `.claude/unpriced_marks_haircut_{implementation_plan,task,walkthrough}.md`.
- CLAUDE.md/AGENTS.md: no rule changes → no edit (check the sizing/risk paragraphs don't contradict).

## Delivery
Targeted tests: `tests/test_risk_gate*.py`, the new files, `tests/test_paper_account_store*.py`, the sleeve
and orchestrator tests touching SOD, `tests/test_broker_live_execution_mcp*.py`, queue builder tests,
settings tests. Then `make local-ci ARGS="--profile quick"` in a cloud session (not the 16 GB Mac).
PR states: Defaults changed: new `RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION=0.02` — paper BUYs resume
while ≤2% of a ledger is unpriced; real money: no change. Merge after the lab's first day is verified;
daemon restart after merge.

## Amendments after Fable review (2026-11-30) — these OVERRIDE the sections above where they differ
1. **Threshold default 0.005 (0.5%), not 0.02.** `DAILY_LOSS_LIMIT_PCT` is 0.02 and the daily-loss check
   sees U as a loss, so 2% would still freeze BUYs via daily loss. Per-ledger fraction kept. Setting name
   `RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION`, default 0.005. Main account today peaks at ~0.3% → passes.
2. **Close the SOD residual.** `execution/start_of_day_equity.py` record gains `unpriced_symbols` (names
   unpriced when it was recorded; additive JSON field, old files read as empty). The SOD read used by the
   gate callers (via the new helper) returns `recorded E + Σ max(0, unrealized_pl)` over those symbols that
   are priced NOW (current positions, not estimated). Conservative: treats their gains as pre-open.
   Covers main + lab ledgers. Old records without the field behave as today.
3. **Two scopes, two numbers.** `UnpricedExposure` carries `ledger_value` (account-level; used for E − U and
   the threshold; = max(account.unpriced_value, Σ flagged context positions)) and `context_value` (flagged
   context positions only; used as the heat numerator add-on). Heat = (measured adverse + context_value) /
   (E − ledger_value). Test where account and positions flag DIFFERENT symbols (orchestrator marks twice).
4. **Sleeves/lab get stricter** (they now see ledger-level U, threshold and unpriced-short blocks). State it
   in the PR "Defaults changed"; check docs/experiments/ whether S3 rule-arm / lab / M1 docs need a dated
   amendment line (rule-study-amendment skill conventions: append-only, "what is unchanged").
5. **Local state, not `last_unpriced_symbols`.** `_resolve_position_prices` (or a sibling) returns the
   unpriced list; `get_account` / `get_account_and_positions` / `_position_snapshots` derive value, symbols
   and short flag from that return, never from the instance attribute after the fact (keep setting the
   attribute for existing readers). A non-finite qty or avg_entry on an unpriced row → U unmeasurable
   (account field `unpriced_value=None` with `mark_is_estimated=True` → gate fails closed).
6. **Sizing nit:** `main_orchestrator.py` ~2345 / ~3254 and forward_test gross cap size from E. Either size
   from E − U where trivially available or note it in the walkthrough (harmless at MAX_POSITION_WEIGHT=1.0).
7. **Ordering:** in size/heat, "E non-finite or ≤ 0 while anything is unpriced → block" goes BEFORE the
   existing `equity <= 0 → skip` branch. Keep "unreadable row counts as estimated" → unmeasurable.
8. **Extra coverage:** pin `execution/flatten_proposal.py` (~158) and `queue_builder._build_risk_context`
   as never carrying unpriced fields; cover `lab_sleeves.py` ~474 preview path; grep
   `execution/gate_digest.py`, webapp and help text for parsing of the old "no live mark" reason wording;
   decide whether `GET /thresholds` / help content should expose the new setting (follow repo pattern).
9. Walkthrough mentions the alternative follow-up: fall back to the last real mark (flagged stale) instead
   of cost — a marking change, out of scope here.
