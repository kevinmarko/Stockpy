# Study automation D1 PR 3: the screens (walkthrough)

Plan: `.claude/study_automation_d1_implementation_plan.md` (APPROVED 2026-11-27), Part 3, "PR split"
item 3, and operator answer 5. PR 1 (M1's read) and PR 2 (the rule-study queue) are merged.

## What changed

1. **Rule Tests, the queue.** `pilots/rule_studies.py::queue_block` adds `queue`, `slots` and
   `queue_error` to `GET /strategy/rule-studies`, read-only over `execution/rule_study_queue.py::plan()`
   (and `rule_studies.resolved_queue()` for each activation record's `controls_in_force`). Each row:
   `study_id`, `title`, `doc_path`, `position`, `state`, `reason` (as `plan()` joins it), `reasons` (split
   into codes), `waits_for`, `activated_at`, `start_date`, `controls_in_force`. `slots`: `max`, `held`,
   `holders` (`study_id`, `why`), `over_cap`. Any failure is `queue: null, slots: null` with
   `queue_error`; the study cards are unaffected. `webapp/src/components/RuleStudyQueuePanel.tsx`
   renders it under the study grid, with plain-English labels for every state and reason code.
2. **Experiments, the M1 block.** `pilots/experiments.py::build_m1_block` adds `m1` to
   `GET /strategy/experiments`. Before the freeze it calls `module_sleeve_study.progress()` only
   (counts and dates: trips per sleeve toward 120, drop counts, weeks elapsed / to the hard stop, the
   read point, the control's ETA); it never computes a mean, a difference or a p. Once `m1_read.json`
   is frozen it reads the verdicts from that file only (trades are not even read). States:
   `collecting`, `frozen`, `frozen_unreadable` (progress still shown, blinding stays on),
   `data_unavailable`. Module rows gain `m1_trips`, `m1_verdict`, `m1_verdict_reason` (status
   `decided` once frozen). `webapp/src/components/M1StudyPanel.tsx` renders it.
3. **Operator answer 5, server-side blinding** (below).
4. Webapp types/mock parity (`client.ts` needs no change: same endpoints), screen tests, Python tests,
   docs.

## The one place: `execution/module_sleeve_study.py`

`BLIND_CUTOFF = REGISTERED_ON` (2026-11-27), `frozen_state()` (frozen only when the file exists,
parses and passes `frozen_identity_problem`; an unusable file is `frozen_unreadable` = not frozen),
`blinding()` (the label block every response carries: `blinded`, `basis` `seen_before_m1` /
`all_trips`, `as_of_cutoff`, `m1_read_state`, `detail`, `note`), `entered_by_cutoff()` (ET date of the
entry; an unknown entry time is False, so withheld), `withhold(sid, entry_ts, blind)` (module sleeves
only, control included), `redact_trade_rows()`, `blind_weight_rows()`. Every caller imports it lazily
and fails closed (blinded) if the check itself fails.

## Every blinded endpoint, and how

| Endpoint | Before M1's read is frozen |
|---|---|
| `GET /strategy/paper-outcomes` | `compute_paper_outcomes(blind_m1=True)`: each `module/*` sleeve's round trips are cut to those entered by the cutoff BEFORE any stat is computed, so `strategies[]` rows (win rate, expectancy, Sharpe proxy, total P&L) and `modules[].sleeve` (expectancy, excess vs control) are seen-data only. `n_closed_total` / `n_withheld` are counts; `basis` / `as_of_cutoff` label it; top-level `m1_blinding`. |
| `GET /strategy/experiments` | Loads paper outcomes with `blind_m1=True`, so module rows' metrics and `control.excess_pct` are seen-data only (`metrics_n` counts them; `n_closed` is the all-trips count). Rows carry `basis`, `as_of_cutoff`, `n_withheld`. The `m1` block is counts only. |
| `GET /strategy/experiments/detail` (sleeve drawer), `module/*` | Closed rows entered after the cutoff are dropped before the trade list and the equity curve; the control curve is cut the same way; `m1_blinding` with `n_withheld`; a note in `reason`. Fill impact and partial-fill counts stay (execution cost, as for rule arms). |
| `GET /pilots/paper-broker/closed-trades` and `positions/{symbol}/detail`'s closed trades | A later module trip is still listed (symbol, qty, entry, exit time) but `realized_pnl`, `realized_pnl_pct`, `exit_price`, `exit_ext_quote`, `exit_context_json` are null with `outcome_withheld`. |
| `GET /diagnostics/sleeve_ic` | Unavailable with the reason (never cached). Its window is the last 4 weeks of sleeve exits, i.e. M1's sample, and every number in it (sleeve expectancy, excess, flags, rank correlation) derives from them. |
| `GET /strategy/dynamic-weights` | Each module's `paper.excess_vs_control_pct` and `paper.factor` null with `withheld_reason`; the reason string "paper sleeve excess +x% ... factor y" replaced; `m1_blinding`. The snapshot file is untouched. |
| state API `GET /state` | The same redaction of the snapshot's `dynamic_signal_weights.modules`. (`tests/test_state_api.py`'s import guard now allows exactly `execution.module_sleeve_study`, a file-backed helper with no engine or broker code.) |

After the freeze every one of these serves the full numbers as before (`basis: all_trips`).

## Leak analysis

- **Total minus pre-cutoff.** No blinded response serves an all-trips outcome for a module sleeve
  next to the seen-data one, so there is nothing to subtract. The counts (`n_closed_total`,
  `n_withheld`, `m1_trips`) carry no outcome.
- **The `since` window** on paper outcomes: the cut is on entry, applied after `since`, so
  `since=2026-12-01` leaves only withheld trips and every figure is null (tested).
- **Per-trip lists**: the drawer drops later trips; the broker blotter nulls their outcome fields.
- **Cumulative curves**: both the sleeve's and the control's curve are built from seen trips only.
- **The control's own row/drawer**: the control is a `module/*` id, so it is cut too; a module's
  excess cannot be rebuilt from an unblinded control.
- **Residual, disclosed, not blinded:**
  - *Dynamic weights.* The operator kept the machine input unchanged, so `multiplier`,
    `proposed_weight` and `applied_weight` (served by `/strategy/dynamic-weights`, `/state` and the
    Strategy Matrix) still move with M1's sample. With `gate.factor`, `ic.factor` and `lambda` also
    served, the paper factor (and from it a shrunk, clipped excess) can in principle be solved for when
    the multiplier is not clipped. Hiding the live weights would hide what the pipeline trades on, so
    this PR does not; the operator can decide otherwise.
  - *Order fills and open positions.* `GET /pilots/paper-broker/orders` lists every fill price and the
    positions/portfolio views mark open module positions. Rebuilding a module's excess from them means
    pairing fills by hand across hundreds of orders; they are execution and risk views, not
    module-vs-control numbers, and an open position is not yet a trip.
  - *Account-wide realized totals* in `GET /pilots/paper-broker/portfolio` (`realized`): the
    totals are one sum over every strategy (main, forward tests, rule arms, all module sleeves).
    (Corrected 2026-11-29, batch review 11.) The block also has `by_close_reason`, the realized P&L
    and trade count per close reason over every closed trip, and the close reasons `left_top_k`,
    `not_in_universe` and `max_hold` are written only by `execution/module_sleeves.py`. Those three
    rows are therefore the module-sleeve family's aggregate over all its trips (every module and the
    control together, M1's sample included). It is a family aggregate, not per module and not
    module against control, and it was accepted unblinded.
  - *Closed by batch review 11 (2026-11-29)*: the trade retrospective, its cohort insights and the
    Strategy Report Card also served M1's sample; they are blinded now
    (`.claude/batch_review_11_m1_blinding_gaps_walkthrough.md`).
  - *Hand-run CLIs*: `scripts/paper_outcome_report.py` and `scripts/sleeve_ic_crosscheck.py` keep
    reading every trip. They are not API responses and run only when the operator runs them.
  - *`scripts/module_sleeve_read.py`* shows progress only before the read point (PR 1, unchanged).

## Defaults changed

None. No setting added or changed; no paper or real-money behavior changes. The screens show less
module-sleeve data until M1 freezes (by design).

## Tests

- New `tests/test_m1_blinding.py` (20): each served path, before and after the freeze, the boundary,
  unreadable/failed checks, the `since` window, and that the dynamic weights' machine loader still
  reads every trip.
- Extended: `tests/test_pilots_rule_studies.py` (queue/slots states), `tests/test_pilots_experiments.py`
  (the `m1` block per state, row fields), `tests/test_research_diagnostics.py` (sleeve_ic withheld),
  `tests/test_pilots_api_paper_outcomes.py` (the endpoint passes `blind_m1=True`),
  `tests/test_pilots_dynamic_weights.py` and `tests/test_pilots_strategy_matrix.py` (the lazy
  `execution` import), `tests/test_state_api.py` (the one allowed import).
- Webapp: `RuleTests.test.tsx` ("RuleTests queue"), `Experiments.test.tsx` ("M1 block and the
  module-sleeve blinding"), `StrategyReportCard.test.tsx` (the Paper Outcomes note).
