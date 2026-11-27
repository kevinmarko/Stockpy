# S1: the 20-day run-up cap

Status: registered 2026-11-23. Waiting for the entry-decision log PR to merge
and for data to accrue. Template and rules: [README.md](README.md).

## Question

Do BUY candidates withheld as `runup_20d_above_max` have lower forward excess
return (versus SPY) than candidates that were taken?

The rule under test is `PAPER_PIPELINE_MAX_RUNUP_20D` (default 0.10). A BUY is
withheld when `ROC_20` is above the threshold. A value equal to it passes.

## Evidence source

The entry-decision log only. No arm is needed, because the run-up cap is a
pure entry filter.

## Compared groups

- Skipped: rows with reason `runup_20d_above_max`.
- Taken: rows with outcome `taken`.

The one thing that differs is whether the 20-day run-up was above the cap.

Rows with reason `runup_20d_unavailable` are reported separately. They are
never pooled into either group, because the run-up was not measured for them.

## Primary metric

Mean 10-trading-day excess return (stock minus SPY), skipped minus taken.

Secondary, exploratory only: the same difference at 5 and 20 trading days.

## Unit of analysis and inference

The daemon logs a decision every cycle, so a name skipped all day appears
many times. The unit is one row per symbol per trading day: if the name was
taken that day, its taken row; otherwise its first skip of the day.

Difference in means with date-clustered standard errors, two-sided test.
Names skipped on the same day are correlated, so the effective n is close to
the number of distinct decision dates.

## Minimum n and planned read

Read once, when both groups have at least 40 distinct decision dates and at
least 100 rows each.

- The 40-date figure treats distinct days as the effective n. It matches the
  roughly 40 per arm needed for 95% confidence and 80% power on a 5-point
  edge (per-trade sd about 7.9%).
- The 100-row floor keeps a few crowded days from carrying a group.
- Fill lag: the 10-day horizon needs 10 sessions after the last decision
  date, so the read cannot happen before then. Rows whose 10-day return is
  not filled yet are excluded, never treated as 0.

Before both floors are met, `scripts/entry_decision_report.py` shows counts
only. No verdict.

## Decision rule

Let D = skipped minus taken, in percentage points, at the 10-day horizon.

- D <= -2.0 and p < 0.05: the cap is withholding names that do worse. Keep
  the cap. A later study may test tightening it.
- D >= +2.0 and p < 0.05: the cap is withholding winners. Propose raising or
  removing it to the operator.
- Anything else: inconclusive. Keep 0.10 and say so.

Changing the setting is always the operator's call.

## Threats to validity

- Survivorship: none. These are live decisions, logged as they happen.
- Same-day correlation: handled by date-clustered standard errors.
- Interaction with other caps: the run-up cap works alongside the daily and
  sector caps. A taken name may have displaced another candidate, so the
  taken group is not a clean "no cap" control.
- Forward returns ignore the ATR stop and exits. This measures signal
  quality, not full trade P&L.
- Regime mix: the market regime over the window may favor one group. Report
  the HMM regime share of each group as context. It does not change the
  decision rule.

## Amendment 2026-11-23 (before any data; from the pre-PR design review)

Made before the first row was logged, so it is a design change, not a
post-hoc one. Where this section and the text above disagree, this section
governs.

- **Survivorship.** "None" above was wrong. A skipped name can rotate out of
  the tracked universe, and its bars then stop being refreshed, so its
  forward return would go missing more often than a taken name's. The fill
  job fetches bars for every logged symbol, held or not, and marks a row
  `no_bars` only when the vendor has none. The read also requires each group's
  `no_bars` share at the 10-day horizon to be at most 10%. Above that the
  report shows counts only.
- **Horizon.** 5, 10 and 20 days count SPY trading sessions after the decision
  date, not the symbol's own rows. A row fills only when the symbol and SPY
  both have a finite close on the exact base date and the exact horizon date.
  The base is the close of the decision's ET session, so a decision made
  intraday is measured from that day's close (known limit: the entry price is
  not the base).
- **Unit and inference.** These replace "one row per symbol per day" and
  "date-clustered standard errors":
  - Collapse each symbol-day to one row with priority taken, then
    `runup_20d_above_max`, then the first other skip.
  - Thin each symbol to non-overlapping 10-session windows, keeping the
    first row in each window.
  - Standard errors are two-way clustered (symbol, and 10-session time
    block) with the CR1 small-sample correction. The test uses a t
    distribution with min(G) − 1 degrees of freedom.
  - The 40-date and 100-row floors apply to the thinned rows.
- **Read discipline.** Before both floors are met, no tool prints S1's
  skipped-minus-taken difference. That covers the report (including
  `--all-reasons`) and `scripts/entry_rule_snapshot_replay.py`. The replay is
  a separate counterfactual pre-read over stored dashboards, labeled as such.
  It never substitutes for this study's read.
- **Columns.** `kelly_target` is the dashboard's raw Kelly Target, or None
  when it is missing. `effective_weight` is the weight actually sized, Kelly
  or probe. Kelly strata use `kelly_target`. Rule-verdict columns read
  "not_evaluated" when a verdict was never computed, so NULL always means
  "passed". `regime_multiplier` is logged per row for the regime-share
  context row.

### Added threats

- **Collapse priority.** A name that was both skipped and later taken on the
  same day counts as taken. That moves borderline names into the taken group
  and biases D toward 0, which is conservative for the "keep the cap" branch.
- **Other skip reasons.** Rows skipped for `kill_switch`, `cycle_error`, `order_error`,
  `kelly_unmeasured` or `risk_gate:*` are in neither group. Report their
  counts, so a large share is visible.

Shown in the webapp: Strategy Report Card → Rule testing (read-only).

## Dated notes

- 2026-11-27: **Retired by the operator.** No read will be made.
  - Why: the run-up cap (`PAPER_PIPELINE_MAX_RUNUP_20D`) has defaulted to 0
    (off) since the S3 no-caps re-base on 2026-11-25. With the cap off, no BUY
    is withheld as `runup_20d_above_max`, so the skipped group gets no new
    rows and the study cannot reach its floors.
  - S3's arm C already tests putting the cap back (0.10), on the shadow
    ledger and as a paper sleeve, with its own pre-registered read.
  - Nothing above is edited. No arm, metric or threshold changed, and no
    outcome was read. Rows already logged stay in the entry-decision log.
