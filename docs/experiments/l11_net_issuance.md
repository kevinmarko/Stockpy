# L11: net share issuance (sector-neutral)

Status: registered 2026-12-08 (operator decision of 2026-12-08: draft the top
three shortlist groups, with the scoring fixes first; see the note of that
date in [lab_README.md](lab_README.md)). **Backtest only. There is no paper
sleeve and no live trading arm, and none is created unless a later dated
amendment, written after a pass, says so. A pass adopts nothing by itself.**
Nothing here touches scoring, sizing, exits, the queue or a setting. The books,
runner and scheduler entry for this group are a later PR and need the
operator's go-ahead as a new strategy. Shared lab rules:
[lab_README.md](lab_README.md). Template: [README.md](README.md).

## Question

Does holding, within each sector, the fifth of lab-universe names whose
split-adjusted shares outstanding grew least over the past year (buybacks
first), at equal weight, earn more net of costs than holding the whole lab
universe at equal weight?

## Evidence source

Backtest only, on the lab universe (lab_README.md rule 1: top 500 by 60-session
dollar volume, rebuilt point in time at each rebalance). Control: the shared
`lab/control/equal_weight` book (as L5, L6 and L8; see
[l5_short_term_reversal.md](l5_short_term_reversal.md)). Same bars,
`TieredCostModel` costs and timing as every other lab group. Inference:
`validation/lab_stats.py`.

Backtest span: 2010 to 2026 if the coverage pass allows it, the same as L3 and
L8 and for the same reason: the inputs are EDGAR XBRL facts, which are
unreliable before about 2010. Because each name needs two share counts a year
apart, the first usable rebalance is later than L8's (see the coverage rule).

## Arms

Both arms are long only and fully invested. They differ in the selection rule
only, so the primary metric is a raw return difference (it is not a
risk-changing treatment; lab_README.md's note of 2026-12-08).

| Arm | Rule | Role |
|-----|------|------|
| equal_weight (shared, `lab/control/equal_weight`) | Every name in the lab universe, equal weight, fully invested, monthly | control |
| low_issuance | Quarterly (first regular-hours cycle of January, April, July and October). Issuance = ln(S_new ÷ S_old adjusted), defined below. Within each sector peer group, enter the 20% of ranked names with the lowest issuance (rounded, at least one name per group), exit only above the group's lowest 40% (buy/hold band, as L3 and L8); equal weight across all held names, fully invested | treatment |

The one thing that differs is selection by past share-count growth. The
20%/40% band, the 12-month gap and the outlier rule are fixed now and not
tuned. Selecting within each peer group keeps the book's sector mix at the
universe's, so the test is about issuance and not about owning whichever
sector is buying back stock.

## Inputs and point-in-time handling (reusing what L8 built)

- **Share counts:** `data/edgar_fundamentals.py::extract_shares`
  (`dei:EntityCommonStockSharesOutstanding`, falling back to
  `us-gaap:CommonStockSharesOutstanding`), as L8 reads them. A fact counts from
  its SEC **filed** date, never its period end.
- **S_new:** the latest filing filed on or before the signal day, at most 400
  days old (L8's age limit; older is unmeasured).
- **S_old:** the latest filing filed on or before (filed date of S_new − 330
  days) and no earlier than (filed date of S_new − 455 days); otherwise the
  name is unmeasured. This pairs filings about a year apart while tolerating
  the filing calendar.
- **Splits:** shares are in the units of their own filing. A split between the
  two filing dates is detected as in L8 and L3 (as-traded against adjusted
  closes more than 25% apart) and S_old is scaled by it; a split whose size
  cannot be determined makes the name unmeasured.
- **Outlier rule:** |ln(S_new ÷ S_old adjusted)| above 1.0 (a count that moved
  by more than 2.7 times in a year) is treated as a share-class, merger or
  data artifact and left unmeasured. The number of names dropped this way is
  reported at each rebalance.
- **Share classes and sectors:** as L8's dated notes of 2026-11-30 and
  `signals/sector_quality_rank.py::sector_peer_groups` (today's
  `ticker_sectors.csv` labels applied to all of history, the approximation L3
  and L8 already document; a name with no sector is not ranked; thin sectors
  are pooled as in L3).
- **Timing:** signal at the last session of March, June, September and
  December; trade at the next session's close; returns from the session after
  (lab_README.md phase-1 choice 2). Facts from 2008 so the first pairs are
  warm; the comparison starts at the first fill on or after 2010-01-01 at
  which both arms hold names.

## Primary metric

d_t = low_issuance's net daily return − equal_weight's net daily return
(lab_README.md rule 6).

Exploratory, cannot change the decision: the opposite tail (the highest-
issuance fifth against equal weight), each arm's beta and alpha against the
other, turnover, overlap with L3's quality book and L8's cheap book, the arm
against `lab/control/random`, and the 2015 to 2026 sub-period (names that no
longer exist are missing before 2015, which flatters any long-only book).

## Unit of analysis and inference

One trading day, paired; moving-block bootstrap, 20-day blocks, one-sided
(lab_README.md rule 7).

## Minimum n, with the power math

A sector-balanced fifth of the universe against all of it: ρ ≈ 0.85 is
assumed, to be measured.

- Backtest, about 15 years (2011 to 2026): detects
  ΔSR ≈ 2.487 × √0.3 / √15 ≈ 0.35.
- A 12-month paper run would detect only ΔSR ≈ 1.36, so paper trading could
  only check fidelity. That is why the group is backtest only until a pass.

Published issuance effects have weakened since they were reported and are
smaller in large caps (McLean and Pontiff 2016 find about a 58% decline after
publication across 97 predictors). A null result is a plausible and real
answer.

**Planned n: the 2011 to 2026 backtest from the first fill with both arms
holding names.**

## One fixed-horizon read

- Coverage-only pass first, as a dated note here.
- Backtest read: frozen by the nightly scheduler once the group's code exists,
  as a dated note here. Nothing is read before then.

## Decision rule

The group **passes** only if: both arms clear the harness gate (DSR > 0.95,
net Sharpe > 0.5, max drawdown < 30% or within 15 points of SPY's on the same
days; PBO not measurable for a single-configuration arm), low_issuance beats
equal_weight on d_t with one-sided p < 0.05, and the wave-2 guards in
lab_README.md's note of 2026-12-08 hold (Holm across L11 to L13, m = 3, and
the lottery guard on its 200-draw definition once that exists; until then the
lottery guard is reported as "unavailable", never as pass or fail). A pass
allows a dated amendment adding a paper arm. It adopts nothing.

## What counts as inconclusive

Anything else. The result is recorded as it stands; no parameter is changed
and the read is never re-run.

## Coverage rule (the STOP rule, fixed before any data is pulled)

A year is usable if at every quarterly signal that year at least 50% of the
universe is measured (both share counts present and not an outlier). The
group stops before any return is computed if fewer than 8 usable years exist,
or if the sector peer groups (after pooling) leave fewer than 25 names ranked
in the median quarter. The thresholds are not changed after the pass; one
repeat is allowed only after a plumbing bug is fixed, never to move a
threshold.

## Honest data gaps

- **No EDGAR before about 2010**, and phase-in of XBRL filing by firm size
  means 2010 to 2011 will be thin; the coverage table will show it.
- **Cover-page counts are noisy.** `dei` shares are the count on the cover
  date, not the period-end weighted average, and share classes (BRK-B and
  similar) report separately. L8 documents the same issue.
- **The signal cannot separate buybacks from stock-based dilution.** It sees
  the net count only.
- **Survivorship before 2015** (lab_README.md rule 1), and sector labels are
  today's.
- **Overlap with L3 and L8:** quality and value tilts also correlate with
  issuance, so these groups are not independent. The wave-2 Holm family
  treats L11 to L13 as one family and reports the lab-wide count beside it.

## Disclosure: what was known when this was written

Written on 2026-12-08 after the frozen reads of L1, L3, L4, L5, L6 and L7 were
public in the repo (L3's quality tilt passed, L1's raw momentum cleared the
gate). No L11 return, coverage count or share-count pairing has been computed
or read. The rule above comes from the published issuance literature
(Pontiff and Woodgate 2008) and L8's existing inputs, not from any lab result.

## Dated notes

- 2026-12-08: registered, backtest only, with the shared
  `lab/control/equal_weight` control.
- 2026-12-08 (later; before any code or data, see lab_README.md's correction note of the same date):
  **split check tightened.** A split between the two filing dates is detected when the as-traded and
  adjusted closes are **20% or more** apart (instead of "more than 25%"), so a 5-for-4 split (exactly
  25%) and a 4-for-3 split are caught and S_old is scaled by it; the undeterminable-size rule is
  unchanged. Share-count change is this group's whole signal, so a missed split would read as heavy
  dilution. L3's and L8's split rules are unchanged.
- 2026-12-16 (before the coverage pass was run on real data; nothing above is edited; written with the
  coverage code in `validation/lab_issuance.py`, plan `.claude/lab_l11_phase1_coverage_implementation_plan.md`):
  **the operator approved phase 1 ("Let's do both", 2026-12-16): the coverage-only pass, no book, no
  return, no sleeve and no scheduler entry.** Four choices the registration left open are fixed here:
  1. **Data start 2005-01-01.** The pass reuses the existing `from2005` bars cache, so it needs no new FMP bulk
     download, and the first 2010 pairs have bars back to their 2008 to 2009 filings, which the split
     check needs. Years before XBRL simply show as unmeasured.
  2. **"The median quarter" of the STOP rule is the median over the quarterly signals of usable years.**
     A median over every quarter would count the pre-XBRL quarters, where nothing can be measured, and stop
     the group for a reason that says nothing about the signal.
  3. **The cover-page multi-class screen applies** (a name with more than one dei count in either filing is
     unmeasured, as L8). **FMP's market-value cross-check does not** in the coverage pass: it checks S_new's
     level only and needs a second vendor fetch. Whether the books use it is a method question for the
     operator, to be answered by a dated note before the books are written. The pass reports, as diagnostics
     that change nothing, how many measured names mix a dei count with a us-gaap count, the median gap between
     the two filings, and each signal's issuance quantiles (a plumbing check, never a comparison).
  4. **The split threshold is "20% or more apart", inclusive**: the as-traded over adjusted move at or beyond
     1.2 either way (`lab_issuance.SPLIT_THRESHOLD`, a hair under 1.2 because `lab_quality.split_index`
     flags a move strictly beyond its threshold), so 6-for-5, 5-for-4 and 4-for-3 splits are all caught.
  Statuses, in order: error, no_facts, multi_class, no_shares, stale_shares, no_prior_shares, no_split_data,
  outlier, ok; `ok` means measured. The STOP rule, the usable-year rule and every threshold are as registered.
  The run: `python scripts/lab_backtest.py --study l11 --coverage-only` (it refuses without
  `--coverage-only` and never freezes). The result goes here as its own dated note.

- 2026-12-20 (batch review 30 br010; nothing above is edited; **no rule, threshold, date or decision changes**).
  - **A failed EDGAR fetch now has its own status, `fetch_failed`, listed right after `error`.** Before this, it was
    counted as `no_facts`. A failed fetch means unknown, not that EDGAR has nothing, so a transient SEC outage could
    pass for thin coverage in the STOP rule.
  - **The STOP verdict now carries `provisional: true` when any member-quarter had a failed fetch**, together with
    `fetch_failed_member_quarters`. The coverage text then says to re-run before reading the verdict.
  - **Unchanged:**
    - a failed name is still unmeasured;
    - the usable-year rule;
    - the STOP rule and its thresholds.
  - **Statuses, in order:** error, fetch_failed, no_facts, multi_class, no_shares, stale_shares, no_prior_shares,
    no_split_data, outlier, ok.

- 2026-12-20 (batch review 30 br015, br016, br019; operator decision of 2026-12-20: "Fix L11 only"). This is a
  **measurement amendment made before any L11 pass has run on real data**: no L11 output exists under
  `LOCAL_DATA_ROOT/output/lab_studies/`. Nothing above is edited.
  - **What changes, and why:**
    - **The share count's fields come from one filing.** `validation/lab_issuance.py::share_count_one_filing`
      replaces L8's `lab_value.share_count` for L11. It uses the same sources: the dei cover page with every
      class record of one filing summed, else the us-gaap instant. But the count, its filed date, its cover
      date and its class count all come from the same filing. L8's helper took the filed date from the latest
      cover date, so a later-filed amendment carrying an older cover date paired one filing's count with
      another's date (br016).
    - **The multi-class screen counts records, not distinct values.** The sum treats two equal-count classes
      (A = B = 50M) as two records and doubles the count, so they are now multi-class and unmeasured, as any
      multi-class filer is (br019).
    - **Splits are taken between the two counts' cover dates**, the dates the counts are as of, not their
      filed dates. A split that went ex between a cover date and its filing would otherwise be applied to a
      count already in pre-split units, which reads as about ±0.69 ln for a 2-for-1 (br015). A count whose
      cover date is before the first bar is `no_split_data`.
  - **What does not change:**
    - what is known on the signal day: the filed date, so no lookahead;
    - the S_new/S_old windows and the 400-day age limit, all on filed dates;
    - the split threshold, the outlier rule, the statuses, the STOP rule and every threshold.
  - **L8 and L2 keep `lab_value.share_count` unchanged.** Their own decision on br016 and br019 is open: see
    `docs/known_issues/batch_review_30_fixes_2026_12.md`.
  - Tests: `tests/test_lab_issuance.py` (br015, br016, br019, the us-gaap fallback, never-zero, and a
    perturbation test where filings after the signal day leave it unchanged).

- 2026-12-20, later the same day (batch review 31; nothing above is edited, and no rule changes). A cover date later
  than the count's filed date (a source-data error) is capped at the filed date in `share_count_one_filing`. The
  cover-date split factor therefore never reads a split index from after the filing.

- 2026-12-21 (operator decision; before the books are written; nothing above is edited): **no FMP market-value
  cross-check.** The books use EDGAR share counts only, as the coverage pass does (the open method question
  of the 2026-12-16 note, choice 3). The multi-class screen, the outlier rule and the 400-day age limit stay
  the only filters. Also recorded: the operator's go-ahead of 2026-12-21 to build L11's books and scheduler
  entry as a new strategy (backtest only; no paper arm).

- 2026-12-21: **coverage pass, run on real data** (coverage only: no book, no return, no ranking read). Command:
  `python scripts/lab_backtest.py --study l11 --coverage-only --json --end 2026-12-18` with the scheduler's
  `from2005` bars snapshot, the lab candidates and exclusions files and a fresh EDGAR facts cache
  (`l11_facts_2026-12-21.pkl`). Output archived as
  `LOCAL_DATA_ROOT/output/lab_studies/l11_net_issuance_coverage_pass_2026-12-21.json`.
  - **STOP rule: not triggered.** 15 usable years (2012 to 2026; at least 8 needed); median names ranked in the
    usable quarters 379 (at least 25 needed); 0 member-quarters with a failed fetch, so the verdict is not
    provisional. EDGAR facts: 784 requested, 724 with facts; names with no CIK or no facts are `no_facts`.
  - Measured share by year (lowest quarter in brackets), mean names ranked: 2010 22% (0%), 104; 2011 60%
    (48%), 266; 2012 75% (73%), 322; 2014 80% (79%), 346; 2016 82% (81%), 362; 2018 83% (83%), 377;
    2020 87% (86%), 390; 2022 87% (87%), 391; 2024 88% (88%), 399; 2026 89% (89%), 396. 2005 to 2009 measure
    nothing (pre-XBRL). Outliers dropped per rebalance: 0.25 to 6.25; 62 distinct names over the sample.
    Share of members with a sector label: 74% (2005) to 90% (2024); unlabelled names are not ranked.
  - So the comparison window under the registered rules starts in 2012, not 2011 as the power math assumed
    (about 15 years; detectable ΔSR ≈ 2.487 × √0.3 / √15 ≈ 0.35 stays as registered).
  - **Disclosed finding: the multi-class screen never fires on this data (0 names in every year).** The SEC
    companyfacts feed omits dimensional facts, so a multi-class issuer's per-class `dei` cover counts are not
    in it; those issuers fall back to the `us-gaap` instant, which is one total across classes. At
    2025-06-30, 702 names used a single `dei` count, 17 the `us-gaap` total (for example GOOGL and NWSA) and 5
    had none. A total across classes still measures net issuance; the risk is a total that mixes classes
    differently between the two filings, which the outlier rule bounds. Three names carry implausible counts
    (BRK-B 941,481 filed 2011; FOX and FOXA 1.0 filed 2019) and all are older than the 400-day age limit, so
    they are `stale_shares`, not ranked. No rule or threshold changes; the read reports the us-gaap-fallback
    count as exploratory context.

- 2026-12-21, later (the books' choices, fixed before any book reads real data; nothing above is edited, and no
  rule, threshold or registered date changes). Written with the book code (`validation/lab_issuance.py::l11_schedules`
  / `build_l11_books`, `scripts/lab_backtest.py::run_l11`, plan `.claude/lab_wave2_l11_books_implementation_plan.md`).
  No L11 return, rank or Sharpe on real data had been computed or read when this was written; the code was tested on
  synthetic frames only. The choices the file still left open:
  1. **Signal and fill days.** The Timing bullet governs the backtest: signal at the last session of March, June,
     September and December (`lab_value.REBALANCE_MONTHS`, L8's days), trade at the next session's close, returns
     from the session after. The arm table's "first regular-hours cycle of January, April, July and October" is the
     same rebalance seen from a paper sleeve, which this group does not have.
  2. **Ranking and the band.** Issuance is read by the existing `issuance_inputs_asof` (statuses unchanged); only
     `ok` names rank. Peer groups are `sector_peer_groups` of the signal day's members (thin sectors pooled as L3 and
     L8; no label, no group), and a group ranks its `ok` members, lowest issuance first, ties by symbol. A group
     enters its lowest 20% (`lab_value.round_count`: rounded half up, at least one name) and keeps a held name while
     it is in the group's lowest 40% (`lab_value.group_banded_selection`, L8's band code). A held name that is no
     longer ranked (unmeasured, no group, out of the universe) is sold. Equal weight across every held name, fully
     invested. The book is simulated from its first fill that holds names, so the band has its history by the time
     the comparison starts.
  3. **The comparison start is 2012-01-01** (`L11BookParams.study_start`): the first fill on or after it at which both
     arms hold names, read from the session after (`lab_price_books._later_start`'s rule). The registration's
     "on or after 2010-01-01" is kept as the floor, and the coverage note above already records that under the
     registered rules the window starts in 2012 (2010 and 2011 are not usable years). The read recomputes the first
     usable year from its own coverage table and reports whether it still says 2012 (`window_matches_registered`);
     a mismatch is reported, never acted on.
  4. **The STOP rule is applied again inside the read**, from the read's own coverage table: if it says stop, no
     book is simulated and no return is computed (the primary read is "unavailable"). A failed EDGAR fetch refuses
     the freeze (as L7 and L8: `FETCHED_INPUTS["l11"] = ("facts",)`), so a provisional coverage verdict can never be
     frozen.
  5. **Guards: the wave-2 family.** The primary is raw d_t = low_issuance − equal_weight (not a risk-changing
     treatment; no alpha metric). Holm reads it in `lab_guards.WAVE2_GROUP_FILES` (L11 to L13, m = 3). Guard B is
     `lab_lottery.wave2_lottery_guard`: low_issuance's annualized alpha against `lab/control/equal_weight` over the
     comparison window, against the 90th percentile of the 200 registered wave-2 strategies' alpha against the same
     book over the same window, the strategies built on the equal-weight book's monthly universe and bars. Fewer
     than 200 measurable draws is "unavailable", never a failure. The wave-1 `e_t_vs_equal_weight` block is carried
     too (as L8), for the log only.
  6. **Gate:** both arms (low_issuance and equal_weight), as L8.
  7. **Exploratory, none of which can change the decision:** the opposite tail is the highest-issuance fifth under
     the same rules and band (`high_issuance`) against equal weight; beta and alpha of each arm on the other
     (`lab_price_books.beta_alpha`); turnover (cost-weighted per fill, and the share of names replaced); the arm
     against `lab/control/random`; the 2015 to 2026 sub-period; and, per rebalance, the count of ranked names (and of
     held names) whose newer count is the us-gaap instant (the us-gaap-fallback count promised above), with the
     outliers dropped. **Overlap with L3's and L8's books is not computed by this read**: it needs those groups'
     books, and L8's needs the FMP market values this group does not fetch (the no-cross-check decision above). It is
     reported as "not computed", never estimated.
  8. **Scheduler:** `scripts/lab_scheduler.py` drives L11 on the `from2005` bars family (the coverage pass's) with
     its own EDGAR cache (`l11_facts_<end>.pkl`). The read freezes once, through the nightly scheduler; no paper arm
     or sleeve exists (`execution/lab_eligibility.py` does not list it).

- 2026-12-21, correction (operator's coordinator, before any L11 read existed; nothing above is edited). **The
  comparison starts at the registered floor, 2010-01-01**: the first fill on or after 2010-01-01 at which both arms
  hold names, read from the session after (`L11BookParams.study_start` is now "2010-01-01"). The coverage note of
  2026-12-21 misread the window when it said the comparison "under the registered rules starts in 2012": the
  usable-year test is part of the STOP rule, not of the window, and item 3 of the note just above followed that
  misreading. The thin 2010 and 2011 quarters (measured 22% and 60% of members on average in the coverage pass) are
  **disclosed, not dropped**: the read still reports the first usable year from its own coverage table and whether it
  matches (`window_recomputed`, `window_matches_registered`), and acts on neither. No L11 read had been run or frozen
  when this was corrected. Nothing else in the note above changes.

- 2026-12-21, operator decision on the comparison window (before any L11 read existed; nothing above is edited).
  Asked directly, the operator chose **the first usable year as the primary comparison window** (first usable
  year of the read's own coverage table, January 1 of it, 2012 on the real coverage pass), over the literal
  registered 2010 floor of the correction note above. This **supersedes that note's window choice only**; the
  note's other points stand (the usable-year test stays part of the STOP rule; no market-value cross-check).
  What the read does: `comparison_start` is the session after the later of the first fill on or after that
  floor at which `low_issuance` holds names and the control's first fill; `primary_floor`,
  `primary_window_rule` and `registered_comparison_start` are recorded in the read. **The literal registered
  start (the 2010 floor) is read beside it, exploratory, in the same frozen read** (`exploratory.from_registered_start`),
  so neither window can be chosen after the fact, and the thin 2010 and 2011 quarters stay disclosed. The
  Holm p, the gate and the guards use the primary window. Nothing else changes.
- 2026-12-21, later (exploratory additions; nothing above is edited). The read gains an `exploratory_design_review`
  block, exploratory, decides nothing (no registered rule, arm, metric, guard, gate or decision changes; no guard, Holm family, gate, freeze check or decision reads it); added before any wave-2 read existed, at the operator's request after an independent design review. (1) `low_issuance_vs_rankable_equal_weight`: low_issuance's net d_t against an equal-weight book of
  every name L11 ranked at each quarterly rebalance (EDGAR-measured and in a sector peer group; `rankable_schedule`
  of `validation/lab_issuance.py::l11_schedules`, filled with the treatment), over the primary window (from the
  first usable year, the operator's decision of the same day), from the registered 2010 start (as the read's own
  `from_registered_start`), and from 2012-01-01, each only when it is a different window (else marked the
  same as the primary window, never read twice). (2) `lottery_null_diagnostics`: low_issuance's
  alpha rank among only the registered draws with a 63-session hold and top 100 (19 of the 200; the count used is
  reported), and the 200-draw guard's rule recomputed on gross (pre-cost) alphas. Each is "unavailable" with a
  reason when it cannot be measured. Each exploratory computation is isolated: if one fails, the block says "unavailable" with the error and the registered read is unaffected. The registered primary (raw d_t against `lab/control/equal_weight`), arms,
  gate and guards are unchanged.
- 2026-12-21, later still (batch review 32 br029; a label fix; nothing above is edited; no rule, arm, window, date,
  metric, guard or gate changes; no L11 read was recorded in the repo when this was written). The read's flag
  `window_matches_registered` compared the first usable year's start (2012-01-01 on the coverage pass) with the
  registered floor (2010-01-01), so it would have read False on every real read. That was not its meaning: item 3 of
  the books' choices note above defined it as reporting whether the read's first usable year "still says 2012"
  (`study_start` was 2012-01-01 then, and the correction note moved it to 2010-01-01). The registered start here is
  the 2010 floor; the primary window is a rule (the first usable year of the read's own table, the operator's
  decision above), not a registered date. The flag is replaced by `window_matches_coverage_pass`: whether the read's
  first usable year is still the one the coverage pass of 2026-12-21 found (2012, recorded beside it as
  `coverage_pass_first_usable_year`). True is expected. False means the inputs have moved the first usable year, and
  with it the primary window, since that pass; `window_recomputed.start_date` shows where to. That field is in every
  read; `primary_floor` is not, because a read the STOP rule stops returns before it is set. `null` means the read
  had no usable year. Nothing acts on the flag. `registered_start`, `primary_floor` and
  `registered_comparison_start` are unchanged.
- 2026-12-22 (the nightly 02:30 ET pass froze this group's backtest read; nothing above is edited; no rule, arm,
  metric, guard or gate changes). The scheduler's draft note:
  L11: "2026-12-22 (backtest read, frozen by scripts/lab_scheduler.py): `python -m scripts.lab_backtest --study l11 --freeze`, data 2005-01-01 to 2026-12-21, comparison from 2012-01-04. d_t mean 1.90%/yr, one-sided p 0.0230, n 3763; gate: equal_weight pass, low_issuance pass. Guards: Holm fail [provisional (2 of 3 frozen)], lottery fail (exploratory input, not an adoption)."
  Frozen file `OUTPUT_DIR/lab_studies/l11_net_issuance_backtest.json`, SHA-256 `9c2d2133a27b5e6d956f73173be403ff096a80f9328bcaebf00a2192a8d6fc6b`.
  1. **Holm, final: pass.** The draft note's "Holm fail" was provisional: L13 had not been read. With all three wave-2
     reads frozen (`guards` in L13's frozen read, `holm_label` "final"), L13 ranks first (p 0.0137) and L11 second, so
     L11's 0.0230 is compared with 0.025. The frozen file of L11 still carries the provisional line and is not rewritten.
  2. **Lottery guard: fail.** low_issuance's alpha against equal weight is 2.26%/yr; the 90th percentile of the 200
     registered random strategies is 2.81%/yr (its rank is the 84th percentile).
  3. **Decision: inconclusive, as registered** (a pass needs both guards). No paper arm, nothing adopted, no re-run.
  4. Exploratory, decides nothing: 90% interval of d_t 0.55% to 3.46%/yr; against an equal-weight book of the names L11
     could rank the difference is 0.50%/yr (p 0.29), which suggests, but does not prove, that much of the gain over
     equal weight comes from which names are rankable rather than from low issuance among them.
