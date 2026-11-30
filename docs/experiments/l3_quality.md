# L3: a sector-neutral quality tilt

Status: registered 2026-11-25. Backtest in phase 1 (Dec 7 to 23, 2026);
paper trading starts 2027-01-04 if both arms pass the gate. Shared lab rules:
[lab_README.md](lab_README.md). Template: [README.md](README.md).

## Question

Does a sector-neutral quality composite pick better stocks from the lab
universe than the current Multifactor (low volatility plus size) rule?

## Evidence source

(d) Lab sleeves `lab/l3_quality/multifactor` and `lab/l3_quality/quality`,
$5,000 each, plus their backtests. Universe: the lab universe.

Backtest span: 2010 to 2026, not 2005, because the quality inputs come from
EDGAR XBRL facts, which start around 2010
(`scripts/refresh_validations.py::SNEQR_BACKTEST_START`). Facts are used as
of their SEC filed date, so no fact is used before it was public.

## Arms

Both arms rebalance quarterly, on the first regular-hours cycle of January,
April, July and October, equal weight, long only.

| Arm | Rule | Role |
|-----|------|------|
| multifactor | The current `multifactor_lowvol_size` adapter's book, run on the lab universe | control |
| quality | Within each sector, z-score four inputs and average them: gross profitability (gross profit ÷ total assets) and accrual quality (the two existing SNEQR inputs), low leverage (−debt-to-equity) and low earnings volatility (−sd of the last 8 reported quarterly EPS values' changes); hold the top 20% overall, exit only below the top 40% (buy/hold band) | treatment |

The one thing that differs is the selection signal. A sector with no gross
profit line (banks, insurers, utilities) is ranked on the inputs it has;
a name missing every input is left out, never given a filler score.

Inputs: gross profitability and accrual quality come from the SNEQR EDGAR
facts; leverage and EPS come from the point-in-time `fundamentals_history`
rows (`get_fundamentals_asof`). Those rows may not reach back to 2010; for
any date they don't cover, the composite uses the inputs that exist, and
phase 1 records each input's coverage by year as a dated note here before
the backtest result is read.

Builds on `signals/sector_quality_rank.py` and
`data/sneqr_quality_facts.py`. It uses the backtest-path EDGAR facts, so it
does not need `SNEQR_LIVE_QUALITY_FACTS_ENABLED` turned on for main_pipeline.

## Primary metric

d_t = quality's net daily return − multifactor's net daily return
(lab_README.md rule 6).

Exploratory: EDGAR coverage by sector, turnover, each arm against
`lab/control/random`, and the 2015 to 2026 sub-period on its own.

## Unit of analysis and inference

One trading day, paired; moving-block bootstrap, 20-day blocks, one-sided
(lab_README.md rule 7).

## Minimum n, with the power math

Two different selection rules on one universe overlap less than L1's arms:
ρ ≈ 0.8 is assumed, to be measured.

- Backtest, 2010 to 2026 (17 years): detects ΔSR ≈ 2.487 × √0.4 / √17 ≈ 0.38.
  Quality-minus-junk studies (Asness, Frazzini and Pedersen 2019) report a
  long-short Sharpe well above that, but a long-only top-quintile tilt
  against another factor book captures only part of it, so this group may
  well come back inconclusive.
- Paper, 12 months: detects only ΔSR ≈ 1.57; fidelity check only.

**Planned n: the 2010 to 2026 backtest, and 12 months of paper days.**

## One fixed-horizon read

- Backtest read: end of phase 1, as a dated note here.
- Fidelity read: 2027-04-01 (one quarterly rebalance will have happened;
  the read also checks the replay twin across that rebalance).
- Edge read: 2028-01-03.

## Decision rule

Adopt quality only if, per lab_README.md: its backtest passes the harness
gate and beats multifactor on d_t with one-sided p < 0.05, its 12-month
paper d_t is not significantly negative (one-sided p > 0.10 for "worse"),
and its fidelity read passed. Drop if paper d_t is significantly negative or
fidelity fails twice.

## What counts as inconclusive

Anything else. Run 12 more months with no change, read again by the same
rule.

## Dated notes

- 2026-11-25: registered.
- 2026-11-25 (phase 1, before any backtest data was read): the backtest is
  `scripts/lab_backtest.py --study l3`, with the arm rules in
  `validation/lab_quality.py`. Choices the text above leaves open, fixed now:
  1. Control arm. "The one thing that differs is the selection signal", so
     the multifactor arm keeps the adapter's selection signal (the
     cross-sectional z-score, winsorized at ±3, of minus 60-session realized
     volatility, averaged with that of minus log market cap) and takes
     everything else from this study: quarterly, the same 20%/40% buy/hold
     band, equal weight, fully invested. It drops the adapter's daily
     top-half book and its SPY 200-day trend overlay, which would make the
     breadth, the trading frequency and the market timing differ too.
  2. Market cap for the size input comes from the latest point-in-time
     `fundamentals_history` row, not the adapter's current share count
     times old prices, which looks ahead.
  3. Earnings volatility. `fundamentals_history.eps` is trailing-twelve-month
     diluted EPS, one row per filing, so a value repeated on the next row is
     the same report carried again and is dropped. Each of the last 8
     distinct values is divided by the as-traded (non-split-adjusted) close
     on its report date (at most 7 days stale), and the input is minus the
     standard deviation of the 7 changes in that earnings yield. Earnings
     yield instead of EPS because EPS is in dollars per share: raw changes
     would punish high-priced stocks and jump at every split. Fewer than 8
     priced values: the input is missing.
  4. Peer groups are `signals/sector_quality_rank.py::sector_peer_groups`
     (sectors with at least 5 names, plus one pool of thin sectors). An input
     is z-scored within a group only when at least 5 names in it have the
     input. A name with no sector label in `ticker_sectors.csv` gets no
     quality score; the multifactor arm can still rank it. Sector labels are
     today's snapshot applied to all of history, the approximation the SNEQR
     adapter already documents.
  5. Point in time: EDGAR ratios from the row with the latest SEC filed date
     on or before the signal day; fundamentals rows with `report_date` and
     the day the row was written both on or before it.
  6. Timing: signal at the last session of March, June, September and
     December; trade at the next session's close; data from 2009 so the
     universe and volatility windows are warm; the comparison starts at the
     first fill on or after 2010-01-01 where both arms hold names.
  7. Coverage first: `--coverage-only` prints each input's coverage by year
     without computing any return. That table goes here as a dated note
     before the backtest read is run.
- 2026-11-25 (phase 1 code review, still before any backtest or coverage
  data was read): four corrections to how the inputs are built, so the
  ranking follows the factors and not which data happens to be missing.
  1. Composite spread: the mean of k z-scores has a smaller spread than one
     z-score, so a name with fewer inputs landed in the top 20% more often.
     Each name's mean is now divided by the cross-sectional standard
     deviation of the mean among the names with the same number of inputs
     that day (both arms; the control has one or two inputs). A count held
     by fewer than 5 names that day has no spread to measure, so those
     names are not ranked. Averaging over the inputs a name has is
     unchanged.
  2. Age limit: an EDGAR filing or a fundamentals report more than 400 days
     old on the signal day is missing, not carried (a 10-K cycle plus its
     filing lag). Before this, a name whose data stopped updating was still
     ranked on years-old numbers.
  3. Splits: each EPS is priced in the share units of the day its row was
     written. The as-traded close on the report date is multiplied by the
     split factor between the report date and the write date, with splits
     found where the as-traded move and the adjusted move differ by more
     than 25%. A row written before any later split is priced as before; a
     row backfilled after a split no longer gives a yield a quarter (or 4x)
     of its true value.
  4. EDGAR cache: a symbol whose EDGAR fetch came back empty (which is also
     what a rate limit or outage looks like) is fetched again on the next
     run instead of being cached as having no facts.
  The cost model now prices each trade at the as-traded close, and every
  arm's summary covers the comparison window (see the lab_README.md note of
  the same date).
- 2026-11-25 (second code review pass, still before any backtest or
  coverage data was read): four corrections, one of which replaces item 1
  of the note above.
  1. Composite spread (replaces item 1 above): dividing by the spread among
     names with the same input count was measured on too few names when a
     count was rare, and a small, tight group was blown up into the tails.
     The quality composite now divides each name's mean by the spread a
     mean over its own set of inputs S has, `sqrt(sum of rho_ij over S) / |S|`,
     with each correlation `rho_ij` measured that day on all names holding
     both inputs. A pair held together by fewer than 30 names has no
     measured correlation, and a name that needs it is not ranked.
  2. The control is not rescaled. It is the production Multifactor rule, so
     it keeps production's plain mean of the inputs a name has; only the
     treatment's composite is new.
  3. `--coverage-only` builds the rankings and their coverage and stops
     there: no arm is simulated and no return is computed.
  4. Splits: the split factor for an EPS row is read on the session whose
     close prices it (up to 7 days before the report date when bars are
     missing), not on the report date, so the price and the factor are in
     the same share units. The EDGAR facts cache
     records the last bar day it was fetched for, and a read whose bars end
     later fetches every symbol again, so filings made since are not missed.
- 2026-11-27, relative drawdown leg (operator decision recorded in
  [lab_README.md](lab_README.md); nothing above is edited by this note). The
  backtest gate's drawdown leg (rule 4, "max drawdown < 30%") now also
  passes when the arm's max drawdown is no more than 15 points deeper than
  SPY's over the same days.
  The other legs are unchanged, and the decision rule is otherwise as
  written. Recorded before any return of this group was computed.
- 2026-11-27, lab scheduler (before any backtest return of this group was computed;
  nothing above is edited by this note):
  1. **Guard B's input.** The read now also reports
     `guard_inputs.e_t_vs_equal_weight`: the treatment's net daily return minus
     `lab/control/equal_weight`'s (the shared monthly book L5, L6 and L9 use, on this read's
     own bars), from the later of the comparison start and L9's common start
     (`--guard-window-start`, read from L9's frozen coverage) to the read's end. That is the
     window L9's lottery distribution is computed on, so the two can be compared day for
     day. L3's read compares quality against multifactor, so before this note it carried no e_t against the equal-weight control at all and guard B could never be measured for it. This is guard B's input only. The primary d_t, the gate and the
     decision rule above are unchanged (a test pins that the primary read is identical with
     and without it). If the equal-weight book is not invested before that window starts,
     the input says "unavailable" and guard B fails closed.
  2. **The read is run by `scripts/lab_scheduler.py`** ([lab_README.md](lab_README.md),
     operator decision "Auto-run and push"): coverage first where the study has a coverage
     pass, then the one `--freeze` read in the same pass (`LAB_COVERAGE_COOLING_DAYS` = 0),
     both on one candidate list snapshot (`lab_studies/lab_candidates.txt`) and one end date
     (the last NYSE session before the pass, so no forming bar). A coverage short of the
     500-name universe holds the read for the operator. The frozen file's draft dated note is
     written for an agent to add here.
- 2026-11-30, leverage input fix (append-only; nothing above is edited by this
  note; a code-review finding, not a new arm or rule). The "low leverage" input
  was `-(debt_to_equity)`, so a company with NEGATIVE shareholders' equity (a
  negative debt/equity) scored the highest leverage of all, the opposite of
  what the arm means. `validation/lab_quality.py::fundamentals_inputs_asof` now
  treats a negative debt/equity as missing leverage (that name is ranked on its
  other quality inputs, the same as any name with a gap); zero debt/equity
  (no debt) stays the best score and every non-negative value is unchanged.
  **Effect on the book:** it can change the L3 quality book, by removing
  negative-equity names' leverage advantage. A name is affected only if its
  latest fresh report shows a negative debt/equity (rare, mostly buyback-heavy
  names and distressed ones); the arms, the universe, the sector-neutral
  composite, the cost model and the decision rule are unchanged. Any read or
  freeze computed before this date used the old input and is not re-run here;
  reads from this date on use the corrected one. Recorded before any further
  return of this group was computed.
