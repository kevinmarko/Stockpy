# M1: does each signal module beat a random pick

Status: **REGISTERED 2026-11-27 (operator sign-off; no data had been read).**
Template and rules: [README.md](README.md). This is a **sleeve read**, not a
rule study: it is outside `MAX_ACTIVE_STUDIES` and never queues.

## Question

Does buying the names a signal module ranks highest earn more per round trip,
after costs, than buying random names from the same universe?

## Evidence source

Paper-capital sleeves that already trade every cycle
(`execution/module_sleeves.py`, `ModuleSleeveStep`):

- One sleeve per registered `SignalModule`, `strategy_id` `module/<name>`.
  Once per ET session it holds the `MODULE_SLEEVE_TOP_K` (5) names with the
  highest strictly positive raw module score. A name leaves when it drops out
  of the top K or after `MODULE_SLEEVE_MAX_HOLD_DAYS` (10) weekdays.
- One control, `module/control_random`: `K` random names from the session's
  scored universe, drawn with a RNG seeded by the session date, independent of
  any score (`select_control`).
- Each new entry buys `equity / K` of the sleeve's own equity
  (`MODULE_SLEEVE_CASH` 15,000 plus its P&L). The sleeves share the paper
  account, the gates and the quote book. They never count toward the feature
  freeze or Kelly and never reach `transactions_store`.

No new trading is needed. The read is a query over `paper_closed_trades`.

## Compared groups

For each registered module m, the round trips of `module/<m>` against the
round trips of `module/control_random`. The one thing that differs is how the
names were chosen (module score versus random draw).

The registered module list is the 18 modules in
`signals/registry.py::global_registry` today: `aroon_trend`,
`cross_sectional_momentum`, `dividend_quality`, `edge_garch`,
`forecast_alignment`, `graham_value`, `lgbm_ranker`, `macd_momentum`,
`macro_regime`, `multifactor`, `news_catalyst`, `regime_multiplier`,
`relative_strength`, `rsi2_mean_reversion`, `rsi_extremes`,
`sector_quality_rank`, `sortino_drawdown`, `timeseries_momentum`.

**m = 18, fixed at sign-off.** A module added later is not in this study (it
needs a dated amendment and a larger m). A module with no round trips at the
read counts as p = 1 and stays in m. Two modules (`macro_regime`,
`regime_multiplier`) are market-level, so the sleeve skips them for lack of
cross-sectional dispersion (`_NO_DISPERSION`); they will most likely be
UNDERPOWERED. Keeping them in m is the conservative choice.

## Primary metric

**Net paper return per round trip, on the round trip's entry notional**, in
percent: (realized P&L after commission and the cost model, both sides) /
(entry price × quantity). This is `paper_closed_trades.realized_pnl_pct`'s
definition. Partial closes of one position (same strategy, symbol, side,
`entry_ts`) are rolled up into one round trip.

Why a return and not dollars. The operator asked for "profit per trade". A
sleeve sizes each entry as its own equity / K, so sleeves of different size
earn different dollars from the same skill. A return on entry notional makes
the module and the control comparable. Mean dollars per round trip is reported
as a secondary, exploratory number so the operator's literal question is
still answered.

## Which round trips count

Only round trips **entered after M1's registration date**, meaning on an ET
session later than the date of the sign-off note below. The Experiments screen
has already shown sleeve metrics, so every earlier round trip is seen data and
is excluded, whatever its outcome. The count is by entry, not exit: a trip
entered after the date and closed later counts when it closes, and the read
only includes closed trips (an open trip is never marked in).

## Unit of analysis and inference

- **Unit:** one round trip.
- **Test:** one-sided, "module beats random": the difference of mean returns,
  module minus control. Inference is a **week-clustered bootstrap**: draw
  entry ISO weeks with replacement (10,000 draws, seeded), taking both the
  module's and the control's trips from each drawn week. That keeps the
  cross-correlation of the two sleeves (same market, same week). The p-value
  is the share of draws, centered on the observed difference, at or above it.
  A bootstrap is used over Welch's t because trips in one week share market
  moves, so the trip count overstates the independent n; Welch's t is
  reported as an exploratory cross-check.
- **Multiple modules:** Holm step-down across m = 18 one-sided p-values
  (family-wise 0.05). The control is shared by all 18 comparisons, which
  makes the tests positively correlated. Holm needs no independence, so it is
  valid, only a little conservative.

## Minimum n, with the power math

- Per-trip sd about 7.9%. This is main_pipeline's measured per-trade sd
  (README.md); sleeves hold up to 10 weekdays, so their true sd is probably
  lower, and 7.9% is the cautious choice. It is not measured for sleeves.
- Holm's strictest step is 0.05 / 18 = 0.0028 one-sided, z = 2.77. With 80%
  power, z = 0.84.
- Unpaired groups of n trips each: n = (2.77 + 0.84)² × 2 × (σ / δ)² =
  13.0 × 2 × (7.9 / δ)².
  - δ = 3.0 points: n = 180.
  - δ = 3.7 points: n = 120.
  - δ = 5.0 points: n = 65.
- **Planned n: 120 closed round trips per module sleeve and 120 for the
  control**, a minimum detectable edge of about 3.7 points per trip. A smaller
  true edge will usually go unseen. That is a stated limit, not a defect.
- **Verdict floor: 60 trips.** A sleeve below 60 at the read is UNDERPOWERED
  ("not measured", never "no effect") and counts p = 1.
- Pace: a full sleeve turns about 5 names every 2 weeks, so roughly 2.5 to 5
  round trips a week. 120 trips is 24 to 48 weeks. Modules with few positive
  scores will take longer. The week clustering costs more power than this
  calculation counts.

## One fixed-horizon read

- **Read point:** the first day on which the control has at least 120 closed
  round trips entered after the registration date. Each module is read at
  that same day with whatever it has.
- **Hard stop:** 52 weeks after the sign-off date. If the read point has not
  come, read then.
- **Before the read point**, `scripts/module_sleeve_read.py` (a later PR)
  prints progress only: trips per sleeve, weeks elapsed. No mean, no
  difference, no verdict. Same rule as the other studies.
- **The read is frozen once** in `OUTPUT_DIR/module_sleeves/m1_read.json`. Later
  runs print that file. It is pushed when frozen. The reader is on the nightly
  timer. An unreadable file is reported and never overwritten.
- No safety stop is needed beyond the sleeves' existing gates: they already
  trade, and M1 changes nothing about what they do.

## Decision rule

For module m: **PASS** if its Holm-adjusted p < 0.05 and the mean difference
is above 0. Everything else is not a pass.

**No automatic adoption.** The sleeves already trade, so there is nothing to
switch on. A passing module is a candidate for a `SIGNAL_WEIGHTS` change that
the operator decides. A pass on this read alone is not a deployability
verdict (`validation/harness.py`'s gate still applies).

## What counts as inconclusive

- Holm leaves no module with p < 0.05: no module is shown to beat random. That
  is the expected result for a small edge at this n. State it as "not
  detected at about 3.7 points", not "modules do not work".
- A module below 60 trips: UNDERPOWERED.
- A larger n or a pre-registered pair of modules can be a new, separate study.
  It is never a re-read of this one.

## Honest data gaps and threats to validity

- **Seen data.** The Experiments screen has shown sleeve metrics since the
  module sleeves began. Excluding earlier trips removes that, but the operator
  has seen how the sleeves were going, which may have shaped this proposal.
- **Overlap of names.** Several sleeves can hold the same stock on the same
  day. Their returns are not independent, so the 18 comparisons are
  correlated (Holm remains valid).
- **Cash and cap effects.** `MODULE_SLEEVE_MAX_ACCOUNT_FRACTION` (0.40) and
  the cash left after main_pipeline and the forward-test sleeves can skip an
  entry for one sleeve and not another. Skips are not logged per sleeve as a
  paired outcome, so a sleeve that is skipped more often is a different
  sample. The read reports each sleeve's entries against its plan as context.
- **Selection of the exit.** Exits come from leaving the top K or the
  10-weekday cap, so a module's trips are not a fixed-horizon return. This is
  the rule as deployed, and the study measures it.
- **Control is a single random draw path.** Its RNG is seeded by session
  date, so there is one realized control, not a distribution. Its own luck is
  a risk to every comparison, and Holm does not address it. L9's idea (many
  seeded random strategies) is the remedy if the control looks lucky: a later,
  separate study.
- **Short regime sample.** The window will cover one market regime at most.
  Report each group's HMM regime share as context. It does not change the
  rule.
- **Costs.** Net returns use the paper cost model and real quotes, regular
  hours only. Sleeves trade in regular hours only (the module sleeve gate).

## Dated notes

- 2026-11-27: proposed. Operator answer 2 chose the metric ("profit per
  trade"); this file fixes it as a return on entry notional, with dollars per
  trip as a secondary. Awaiting operator sign-off. On sign-off, add a dated
  note here with the date; round trips entered after that session's date are
  the study's sample.
- 2026-11-27: **signed off by the operator** ("Sign off all four"), before any M1 data was read. Registered as written above; nothing above is edited by this note. The registration date is 2026-11-27, so only round trips **entered on or after 2026-11-28** (the first ET session after sign-off) count toward the read.
- 2026-11-27, later: **method details the file left to the code, fixed before any M1 data was read**
  (written on 2026-11-27, before the first counting session, 2026-11-30; the reader's tests run on
  synthetic trips only, and before its read point the reader shows counts only). Nothing above is edited by this note. Code: `execution/module_sleeve_study.py`,
  `scripts/module_sleeve_read.py` (study automation D1 PR 1).
  - **Empty-group bootstrap draws (operator answer, 2026-11-27).** A draw whose weeks hold no trip of
    the module or no trip of the control is undefined: it is dropped and counted. A module with more
    than 1% of its 10,000 draws undefined is UNDERPOWERED (p = 1 in Holm).
  - **The read day and its window.** The read day is the ET exit date of the control's 120th closed
    round trip (by exit time, then trade id), or the hard stop 2027-11-26 if that comes first. The read
    freezes on the first run after that day and uses only trips that exited on or before it, so a late
    timer run gives the same read and a close in that day's after-hours session is not missed.
  - **A control under 60 trips** (only possible at the hard stop) makes every module UNDERPOWERED:
    there is no measured control to compare with.
  - **Which trips count.** Partial closes are merged into one round trip. A trip whose last close row
    is a partial close is still open and is left out. A trip with no entry time, a short, or a return
    that cannot be measured is left out and counted by reason, never counted as 0. The entry date is
    the America/New_York date of `entry_ts`.
  - **Seed:** 20261127, with each module's draws seeded by `[20261127, its index in the list above]`.
    The p-value is the share of defined draws with D_b − D ≥ D.
  - **Disclosures (operator, 2026-11-27):**
    - `signals/dynamic_weights.py` already feeds each module sleeve's excess over the control into the
      live signal weights (a factor within 0.75 to 1.25). The sleeves pick names by raw module score
      (`execution/module_sleeves.py::select_top_k`), so this does not change M1's sample, but it is a
      machine use of M1's data before the read.
    - The sleeves trade the pre- and post-market paper sessions too (since 2026-11-25), not regular
      hours only as "Costs" above says. The read reports each group's trips by entry session as an
      exploratory split; it does not change the rule.
    - Two context items asked for above cannot be measured, and the read says "unavailable": each
      sleeve's entries against its plan (the targets file keeps only the latest session) and each
      group's HMM regime share (no dated regime series is stored).
  - **Screens (operator answer, 2026-11-27).** Until this read is frozen, the module-sleeve screens
    will show module-vs-control numbers only on trips entered by 2026-11-27, labelled as already-seen
    data (a later PR, server-side).
- 2026-11-28: **the screens are blinded server-side (operator answer 5; study automation D1 PR 3).**
  No M1 outcome was read to write this note. Nothing above is edited by it. Until
  `OUTPUT_DIR/module_sleeves/m1_read.json` exists and is this study's read, every API response that
  serves module-sleeve outcomes computes them only over round trips **entered on an ET date on or
  before 2026-11-27**, and labels them (`basis: "seen_before_m1"`, `as_of_cutoff: "2026-11-27"`, or an
  `m1_blinding` block). Later trips are M1's sample: their count is shown, their outcome is not. The
  cutoff and the frozen check live in one place, `execution/module_sleeve_study.py` (`BLIND_CUTOFF`,
  `frozen_state`, `blinding`, `withhold`). A read file that exists but is not a usable M1 read keeps the
  blinding on, and so does any failure of the check (fail closed). A trip with no entry time is withheld.
  The blinded responses: `GET /strategy/paper-outcomes`; `GET /strategy/experiments` (module rows; it
  also gains an `m1` block: progress counts before the freeze, the verdicts from the frozen file after);
  `GET /strategy/experiments/detail` for a `module/*` sleeve (trades, its curve and the control's curve);
  `GET /pilots/paper-broker/closed-trades` and the closed trades in
  `GET /pilots/paper-broker/positions/{symbol}/detail` (a later module trip is listed with its P&L,
  return, exit price and exit quote null); `GET /diagnostics/sleeve_ic` (withheld whole: its window is
  recent sleeve trips); `GET /strategy/dynamic-weights` and the state API's `GET /state` (each module's
  paper excess, paper factor and the reason text quoting them are null). The dynamic weights' machine
  input is not blinded (operator): `signals/dynamic_weights.py` still reads every trip, so the live
  weights, which those served payloads still show, move with M1's sample. Not blinded, by design:
  the hand-run CLIs `scripts/paper_outcome_report.py` and `scripts/sleeve_ic_crosscheck.py`, the order
  blotter's fill prices, open positions' marks, and the account-wide realized totals of
  `GET /pilots/paper-broker/portfolio` (all strategies together). The walkthrough
  `.claude/study_automation_d1_pr3_walkthrough.md` lists why each of these is or is not a leak.
- 2026-11-29: **three more screens blinded, and a correction to the 2026-11-28 note (batch review
  11).** No M1 outcome was read to write this note. Nothing above is edited by it. A review found
  three operator paths that still served M1's sample; they are now blinded the same way, through
  `pilots/m1_blind.py`, which only applies `execution/module_sleeve_study.py`'s cutoff and check.
  When the check itself fails, every `module/*` trip is withheld, pre-cutoff ones too (as the
  paper-broker blotter already did).
  - `GET /pilots/paper-broker/trades/{id}/retrospective`: a later module trip keeps the record's
    shape, with `exit_price`, `realized_pnl`, `realized_pnl_pct` and `exit_context` null, the
    excursion (`evaluation_status: "withheld"`; MAE, MFE, edge ratio, slippage null), a narrative
    with no outcome in it, and `outcome_withheld`.
  - `GET /pilots/paper-broker/retrospective/insights`: later module trips are left out of every
    cohort, with or without a `strategy_id` filter; `m1_withheld_trips` counts them and
    `m1_withheld_reason` says why.
  - `GET /strategy/report-card`: later module trips are dropped before the per-bucket statistics,
    so each `module/*` row (the control included) covers already-seen trips only, with an
    `m1_blinding` block (`withheld_trade_count`, the reason, a note). Every other row is unchanged.
  - **Correction.** The 2026-11-28 note calls the portfolio's realized totals "all strategies
    together". That is incomplete. `GET /pilots/paper-broker/portfolio`'s `realized` block also has
    `by_close_reason`, the realized P&L and trade count per close reason over every closed trip. The
    close reasons `left_top_k`, `not_in_universe` and `max_hold` are written only by
    `execution/module_sleeves.py`, so those three rows are the module-sleeve family's aggregate over
    all its trips: every module and the control together, M1's sample included. They are not per
    module and not module against control. This was disclosed in review and accepted; it stays
    unblinded.
- 2026-11-30: **Amendment, operator-approved 2026-11-30 (option "amend M1, deploy now"): the sleeves' selection now covers the
  binary / few-valued stock pickers** (branch `module-sleeve-coverage`,
  `.claude/module_sleeve_coverage_walkthrough.md`). No M1 outcome was read to write this note (the
  diagnosis used only the latest day's score distribution per module, which is an input, and the
  fact that five sleeves had never traded). Nothing above is edited by it.
  - **Observed.** Only 8 of the 18 sleeves had ever traded. `aroon_trend`, `macd_momentum`,
    `relative_strength` (+1/-1), `dividend_quality` (+0.4/0/-1) and `graham_value` (+1/-0.67/-0.33)
    were skipped every session as "no cross-sectional dispersion": the rule compared the positive
    scores only, which all tie, although these modules separate positives from zeros and negatives.
  - **What now happens.** Only a module that scores EVERY symbol the same is market-level (the body's
    note on `macro_regime` and `regime_multiplier` still holds). Otherwise the K names come from the
    tied top score: names the sleeve already holds first, then the existing per-session hash. A held
    name in an exact tie is kept first for every sleeve (it only matters on exact ties). The sleeves'
    gross cap (`MODULE_SLEEVE_MAX_ACCOUNT_FRACTION`) now admits new orders round-robin by rank across
    sleeves (the order loop already paid cash that way), so a tight cap no longer starves the sleeves
    that sort last; this can change which entries a binding cap skips, for the control too. Skip
    reasons now name why a sleeve did not trade (overlay notes, the `unscored` reason).
  - **Unchanged.** m = 18 and the module list, the metric, the sample rule (trips entered on or after
    2026-11-28), the read point, the hard stop, the bootstrap, Holm, the floor and the decision rule.
    The five modules had no trips before this change, so for them the sample starts at the first
    session after it is deployed; they reach 60 trips later than the others and may be UNDERPOWERED
    at the read (p = 1). Trips entered between 2026-11-28 and the deployment were made under the
    old rule; for the 13 other sleeves selection differs only on exact ties and under a binding cap.
- 2026-11-30: **note only (no M1 outcome was read; nothing above is edited).** The module sleeves'
  risk-gate checks now see the main ledger's unpriced holdings (positions with no live quote, valued
  at cost): a sleeve BUY is refused while they are short, unmeasurable or more than
  `RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION` (0.5%) of the account's equity, and otherwise sized and
  heat- and loss-checked with them written down to $0 (`execution/unpriced_marks.py`,
  `docs/known_issues/unpriced_marks_froze_paper_buys_2026_11.md`). Before, only a sleeve's own unpriced
  holdings counted for size and heat, and the session's start-of-day equity was never recorded while
  any holding in the account was unpriced (so the daily loss check refused every sleeve BUY then).
  This applies to every module sleeve and the random control alike, so it changes no comparison rule.
  Unchanged: the groups, the metric, which trips count, n, the read point and the decision rule; a
  sleeve whose own holding is unpriced still makes no plan that cycle.

- 2026-12-01: **note only (FMP outage fallback for paper fills).** From the deploy of the
  `fmp-outage-yahoo-fills` change, a regular-hours paper fill whose FMP `/quote` call FAILS with an outage
  (HTTP 429, a usage-limit body, 5xx, transport error, an open FMP cooldown; never a bad key, an out-of-plan
  endpoint or a bad symbol) may be priced at Yahoo's latest 1-minute trade instead of being rejected
  (`PAPER_FILL_FMP_OUTAGE_YAHOO_FALLBACK_ENABLED`, default on). The freshness rule is FMP's: at most
  `PAPER_FILL_MAX_QUOTE_AGE_SECONDS` old and printed today since the 09:30 ET open. Such a fill is tagged
  `quote_source: "yahoo_fmp_unavailable"` in `paper_orders.fill_context_json` and `fill_price_source` in the
  entry/exit context; every other regular fill now carries `quote_source` too (`fmp_quote`,
  `bid_ask_fallback`, `yfinance_stale_fallback`). Extended-hours fills stay FMP-only. Module sleeves (and the
  random control) size through `get_live_quote_price`, which uses the same fallback, so "real quotes" for
  costs may be Yahoo's last trade during an FMP outage. Reads: the primary read includes every fill, as
  before. Every read ALSO reports a by-closed-trade read that excludes trades with any Yahoo-priced leg, plus
  a period flag for the outage window(s) on any NAV-based sleeve figure. Gap: from 2026-11-30 ~12:27 ET (FMP
  data-usage limit) until the deploy, regular-hours paper orders were rejected ("FMP quote failed"). Rejected
  entries are a gap shared by all arms. Rejected EXITS are not arm-neutral: arms that carry stops were
  affected differently from arms that do not, so exits delayed in that window are disclosed in the read rather
  than treated as an arm effect. Yahoo's last trade and FMP's `/quote` can differ by a few bps (a small source
  effect, measurable through the tag), and a Yahoo-priced fill's cost model prices an unknown market cap at
  the mid_cap tier when the FMP profile is also unavailable (net-of-cost returns slightly lower than an
  FMP-priced fill of a large cap). Unchanged: m, the module list, the metric, the sample rule, the read point,
  the hard stop, the bootstrap, Holm and the decision rule. Nothing above is edited by this note.

- 2026-11-30 (safety-gate sweep, review follow-up; no M1 outcome was read): from this change a BUY is refused while macro data is unavailable (the macro kill switch fails closed; module sleeves already skipped only the regime veto, never the missing-data block). The arms, metric and read rule are unchanged.

- 2026-12-01: **dated note: the module sleeves move to the paper-sleeves ledger (operator, 2026-11-30,
  Q5; no M1 outcome was read; nothing above is edited).** From the ET session of
  `PAPER_SLEEVES_LEDGER_SWITCH_DATE` (2026-12-07) every module sleeve and the random control open new
  positions on a separate paper ledger (`execution/paper_sleeves_ledger.py`, `paper_sleeves.db`, its own
  $1,000,000 of cash; plan `.claude/paper_sleeves_ledger_implementation_plan.md`). **The switch instant is
  the sticky marker's `switched_at_utc`** (`paper_ledger_switches` in the main database, written once by the
  first sleeve cycle on or after the date; `scripts/paper_sleeves_ledger.py --status`); the date alone may be
  moved, the marker may not. What happens:
  - Entries open on the sleeves ledger; names already held on the main account are not moved: they are sold
    there by the same rules (left the top K, max hold counted from the original entry, so the legacy book is
    gone within about 10 weekdays), and a name held on main is never bought again on the sleeves ledger.
    Every sleeve and the control switch at the same instant, so the week-clustered pairing still holds.
  - The gross cap is 0.40 × the sleeves ledger's equity (legacy gross on main included); new buys are paid
    from the sleeves ledger's cash and no longer compete with main_pipeline for the main account's cash; the
    account gates use the sleeves ledger.
  - **The read pools both ledgers.** A trip is one position on one ledger (module sleeves never top up, so a
    trip never spans ledgers). Rows are tagged with their ledger; trade ids are per ledger, so a trip's key is
    `(ledger, trade_id)` and pooled trips are ordered `(exit_ts, ledger, trade_id)` with main first on a tie
    (the read point's "n-th closed trip" uses that order, F4). Per-ledger counts may be shown as context; no
    per-ledger mean is computed before the read. If the sleeves ledger cannot be read after the switch the read
    is unavailable, never a main-only undercount. Blinding (`BLIND_CUTOFF`, `pilots/m1_blind.py`) applies to
    both ledgers' rows.
  - **Participation cap (F8).** The paper broker's per-day volume cap is per ledger, so a name can fill up to the
    cap on each ledger (legacy exits on main, entries on sleeves). Disclosed; it matters only for thin names.
  - **The sleeves account endpoint will show the sleeves ledger's aggregate equity only** (F6), once PR 3 adds it
    (the API ledger parameter is deferred): no per-sleeve or per-module equity will be derived from it.
  - Unchanged: m, the module list and the control, the metric, eligibility, the sample rule, the read point,
    the hard stop, the bootstrap, Holm, the floor, the decision rule and the blinding.
  - Threat added: the cash and cap environment changed mid-sample (more free cash, a new cap base) for every
    sleeve and the control alike, at one instant.

- 2026-12-21: **dated note: the cross-sectional momentum sleeve's Monday picks were made without momentum
  scores (a data bug, not the module; no M1 outcome was read; nothing above is edited).** The live bar window
  (`BARS_BACKFILL_DAYS` = 400) held one close fewer than cross-sectional momentum needs on Monday mornings, so
  its rank was missing for almost every name (`docs/known_issues/xsec_momentum_short_bar_window_2026_12.md`).
  The module sleeves pick once per ET session from the first cycle, so on 2026-12-07, 12-14 and 12-21 this
  sleeve's pick came from a handful of scored names (12-21: 2 scored, 1 positive; the module-score table holds
  271 for that day). What it did, from the ledgers (counts and exit reasons only; no returns were looked at):
  - 2026-12-14: 5 exits tagged `left_top_k` (MSGK and MGRT on main; MRNA, ATEX and KELYB on the sleeves
    ledger). It bought RS from the two-name pick and sold it on 12-15 (`left_top_k`) once scores returned;
    MRNA, KELYB, ATEX and MSGK were bought back on 12-15.
  - 2026-12-21: 6 exit rows tagged `left_top_k` on the sleeves ledger (MRNA, ATEX, PBF, MSGK and KELYB, which
    closed in two rows), and RS was bought again from the degraded pick (open at this note).
  - 2026-12-07 (the ledger switch day): no exits from this sleeve are recorded.
  - These trips were entered after 2026-11-28, so they count under the sample rule as written. 12 of the
    sleeve's 24 closed-trip rows at this note (both ledgers) end in a bug-forced exit (RS on 12-15 included),
    and these exits shorten holds, which the per-trip metric does not adjust for.
  - The fix: the runtime flags store set `BARS_BACKFILL_DAYS` = 504 on 2026-12-21, and #1741 (merged the same
    day) serves at least 450 calendar days whatever the setting. Today's pick was frozen before the daemon
    restarted, so the first pick made under the fix is 2026-12-22's.
  - Unchanged: m, the module list and the control, the metric, eligibility, the sample rule, the read point,
    the hard stop, the bootstrap, Holm, the floor, the decision rule and the blinding. The read discloses these
    trips (for example as a count of `left_top_k` exits on 12-14, 12-15 and 12-21). Leaving them out would
    need a separate amendment decided before the read, never after.
  - Threat added: for this one sleeve, part of the sample reflects a missing input rather than the module.
- 2026-12-28 (**three input fixes in live module scoring; disclosure only, no sleeve return was looked at**):
  - *What changed in live scoring.* (1) A foreign company's earnings and book value per share are now in the currency
    of its price, or unavailable; before, they were in the home currency, so `graham_value` saw a US-listed
    foreign company as far too cheap (`docs/known_issues/foreign_company_per_share_currency_2026_12.md`).
    (2) `macro_regime` recognises "Consumer Defensive" as staples. (3) `multifactor` now has 60-day volatility
    for stocks with 62 to 252 days of history; before it was blank. Volatility is ranked across all names, so every
    name's low-volatility part can move a little. 6-month return is filled in for the same stocks (from 128 days),
    but only trade-quality models read it, and none is deployed.
  - *What it means here.* Picks are made once per session from that cycle's raw scores, so picks from the deploy on
    can differ for sleeves whose module reads these inputs. Positions picked before it stay as they are and leave by
    the normal top-k rule. The seeded random control does not use these inputs.
  - *Unchanged.* m, the module list and the control, the metric, eligibility, the sample rule, the read point, the hard
    stop, the bootstrap, Holm, the floor and the decision rule. The read discloses the deploy date.
