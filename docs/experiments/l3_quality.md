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

- 2026-11-30 (operator: the paper start moves to 2026-12-01; no rule, arm, gate or statistic
  changes). The backtest read named under "One fixed-horizon read" is frozen; the scheduler's
  draft note, recorded verbatim:
  L3: "2026-11-28 (backtest read, frozen by scripts/lab_scheduler.py): `python -m scripts.lab_backtest --study l3 --freeze`, data 2009-01-01 to 2026-11-27, comparison from 2010-04-01. d_t mean 5.47%/yr, one-sided p 0.0031, n 4191; gate: control pass, multifactor pass, quality pass. Guards: Holm pass, lottery fail (exploratory input, not an adoption)."
  The gate decides paper-trading eligibility only; the Holm and lottery guards are adoption
  conditions for later reads, never trading conditions. Paper trading therefore starts
  2026-12-01 (Planned start 2026-12-01, instead of 2027-01-04), earlier than the registered
  phase-1 window, because the read had frozen on 2026-11-28. The fidelity and edge reads move
  by the same amount (34 days, per the dates-move rule in lab_README.md):
  Fidelity read: 2027-02-26. Edge read: 2027-11-30. They replace 2027-04-01 and 2028-01-03
  above.

- 2026-11-30, later (amendment, operator decision: L3's reads count from its first paper fill; no
  rule, arm, gate, metric, statistic or decision rule changes, and the frozen backtest read is
  untouched). L3 rebalances quarterly (first regular-hours cycle of January, April, July and
  October), so the 2026-12-01 paper start gives it no fill before 2027-01-04 (signal day
  2026-12-31). Counting its three-month fidelity read and twelve-month edge read from 2026-12-01
  would read one month of a quarterly book at the fidelity read. So L3's fidelity and edge reads
  count from its first paper fill, 2027-01-04, which restores the registered dates:
  Fidelity read: 2027-04-01. Edge read: 2028-01-03. They replace 2027-02-26 and 2027-11-30 in the
  note above. What does not change: L3 is still eligible from 2026-12-01 (its eligibility record
  and `PAPER_LAB_START_DATE` stand), its targets, its safety stops (they start at its first fill,
  as for every sleeve) and every other group's dates. `execution/lab_registry.py` carries the
  restored dates; `tests/test_lab_registry.py` pins them.
- 2026-12-23 (a separate, exploratory check, fixed here before any of its numbers existed; the frozen read is not
  re-run and nothing above changes). **Why.** The quality arm ranks only names with a sector label, and
  `forecasting/data/ticker_sectors.csv` holds the S&P 500 members on the day it was built: 501 of the 745 names ever in
  L3's universe. A name labelled in 2012 is one that was still in, or later joined, that index. The control can hold any
  name. So quality chose from a pool favoured by hindsight and the control did not (as L8's note of 2026-12-22 and
  L11's exploratory item 4 found). Registration disclosed today's labels, not this effect on d_t.
  1. **Method** (`scripts/lab_l3_label_check.py`): L3's books rebuilt by the read's own code on the read's own cached
     bars and EDGAR facts, in four versions, all judged from 2010-04-01. (a) `as_frozen` must reproduce the frozen d_t to
     1e-7 a year, or the check stops with no result. (b) `rankable_only`: at each signal day both arms choose from the
     names both could rank. **This is the main comparison.** (c) `full_labels`: L2's label map, which covers nearly every
     name, on the full universe. (d) both changes. Each version also compares each arm with an equal-weight book of its
     rankable pool, and each pool with equal weight of everyone.
  2. **How it is read.** On (b)'s net d_t, quality minus multifactor: "mostly the labels" if it is below half of the
     frozen 5.47%/yr; "holds up" if it is at least half and its one-sided p is below 0.05; anything else is
     "unclear". (c) and (d) support or question that and cannot change it.
  3. **What it cannot do.** It decides nothing: no adoption, gate, guard, eligibility or paper date changes because of
     it. It does not remove the survivorship bias of the whole lab (every candidate exists today), and L2's extra labels
     are also today's.
- 2026-12-23, later (corrections to the check above after two independent reviews; still **before any of its numbers
  existed**; no real data had been read by it. The frozen read and everything above it are unchanged).
  1. **The main comparison is now (d)**, both arms choosing from the rankable names under L2's labels, not (b). Inside a
     pool of later index members, the control's tilt to small names picks later winners (a name small in 2012 and in the
     index today mostly grew), so (b) favours the control. A reviewer's simulation with no quality effect showed it. (b)
     is reported as a diagnostic with that bias and decides nothing.
  2. **The reading rule is replaced.** On (d)'s net d_t: "mostly labels or data availability" if it is below half of the
     frozen 5.47%/yr and the 90% interval of the paired daily drop (frozen d_t minus (d)'s) lies above zero; "holds up"
     if it is at least half and its one-sided p is below 0.05; anything else is "unclear". The first name says "data
     availability" because rankable also means having at least one quality input.
  3. **A stricter stop.** `as_frozen` must also give the frozen file's input counts at every rebalance, because d_t alone
     cannot show that facts are missing for names the frozen read never ranked on quality.
- 2026-12-23, result of the label check (exploratory; the frozen read is unchanged and nothing is adopted). Run once to a
  result on the operator's Mac, script as of `41c1cb43`. **Verdict by the rule above: "holds up".** The labels do not
  explain L3's lead over multifactor. The suspicion that led to the check was wrong for this comparison.

  | Version | Quality minus multifactor, net, per year | 90% interval | One-sided p | Quality minus its own pool | p |
  |---|---|---|---|---|---|
  | (a) `as_frozen` (reproduced exactly) | 5.47% | 2.11% to 8.86% | 0.003 | 0.94% | 0.120 |
  | (b) `rankable_only` (diagnostic) | 5.49% | 1.90% to 8.95% | 0.004 | 0.91% | 0.120 |
  | (c) `full_labels` | 5.20% | 1.61% to 8.82% | 0.007 | 1.32% | 0.052 |
  | **(d) both, the main comparison** | **5.41%** | 1.56% to 9.11% | 0.007 | 1.19% | 0.064 |

  1. **The drop from the frozen figure to (d) is 0.06%/yr**, 90% interval -0.84% to 1.18%. From 2015, (d) is 6.01%/yr
     (p 0.023). The label map covers 737 of the 745 names, against 501.
  2. **Most of the lead is the control doing badly.** In (d), multifactor trails an equal-weight book of the same names by
     4.22%/yr, while quality leads it by 1.19%/yr (p 0.064). So the 5.4%/yr says quality beat this low-volatility rule
     by a lot, not that quality beats simply holding the names by a lot. This fits L3's lottery guard failing.
  3. **The labels do help against the whole universe.** The labelled pool alone, equal weight, beat equal weight of everyone
     by 0.86%/yr (p 0.025); the pool under L2's labels did so by 0.21%/yr (p 0.262). So L3's frozen lead over equal weight
     (2.00%/yr) is probably flattered, unlike its lead over multifactor.
  4. **One refused run came first.** On today's database the rebuild gave 5.60%/yr and the check stopped, as designed:
     `fundamentals_history` has grown from 62 to 326 of the candidate names since the read. The run above used that table
     from the operator's backup of 2026-11-22, which held the same 62 names, and matched the frozen d_t and all input
     counts.
  5. **For the paper sleeves:** their first targets (signal 2026-12-31) will use today's table, so leverage, earnings
     volatility and size will cover far more names than in the frozen backtest. The registered rule allows it ("the
     composite uses the inputs that exist"). Expect the paper books to differ somewhat from the backtest's.
  Result file: `LOCAL_DATA_ROOT/lab_caches/l3_label_check/result_2026-12-23.json`, SHA-256
  `2e8a049383881169b588f34e4226880a439e7843ddbc81eaf38b8af778484716`.
- 2026-12-28 (**input rows rewritten; no code, arm, metric, date or rule changes, and no result was looked at**).
  `scripts/backfill_edgar_fundamentals.py --recompute` rewrote the stored SEC rows on 2026-12-28, before the first
  sleeve signal (2026-12-31). EPS is now trailing twelve months in every row (some older rows held one quarter), which
  feeds earnings volatility. Market value will be rewritten once more, from adjusted to as-traded prices
  (`docs/known_issues/edgar_adjusted_price_ratios_2026_12.md`); only each company's latest filing sets size, where the
  two are nearly equal. The frozen backtest used the 2026-11-22 backup and does not change.
