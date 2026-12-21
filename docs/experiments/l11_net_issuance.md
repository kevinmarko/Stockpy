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

- 2026-12-21 (books; written with the code, before any L11 return, ranking or gate was computed or read; nothing
  above is edited; plan `.claude/lab_l11_books_implementation_plan.md`). **The operator's go-ahead of 2026-12-21
  covers L11's books, runner and scheduler entry as a new strategy: backtest only, no sleeve, no paper arm.**
  What the code does, so the first read has nothing left to choose:
  1. **Selection is the registered rule.** Each quarterly signal day, only `ok` names are ranked (an outlier,
     multi-class, stale, split-unknown or fetch-failed name is not, and is never held). Inside each
     `sector_peer_groups` group of that day's members the names rank by issuance, lowest first; `low_issuance`
     enters the lowest 20% (rounded half up, at least one name per group) and holds a name while it stays inside
     the group's lowest 40% (`lab_value.group_banded_selection`, as L3 and L8); equal weight across every held
     name, fully invested, filled the next session. A signal with no ranked name holds nothing, so the book is in
     cash and never filled with anything.
  2. **Exploratory opposite tail, same machinery:** `high_issuance` is the highest 20%, held inside the highest
     40%. It is read against equal weight and cannot change the decision.
  3. **Control and gate:** the shared monthly `lab/control/equal_weight`; both `low_issuance` and `equal_weight` go
     through the harness gate (rule 4); the random control is exploratory. Primary metric: raw net d_t, as
     registered (not a risk-changing treatment).
  4. **The comparison window.** The registered start is the first fill on or after 2010-01-01 at which the book
     holds names. The coverage note of 2026-12-21 says the window "starts in 2012" under the registered rules,
     and 2010 and 2011 measure only 22% to 60% of the names. So the read uses **the first fill of the first usable
     year** (the STOP rule's year, 2012 on the real coverage) as its primary window, and reports d_t from the
     literal registered start beside it as exploratory (`exploratory.from_registered_start`), in the same read, so
     neither can be chosen after the fact. This choice was put to the operator on 2026-12-21 with the first usable
     year recommended; if the operator picks the literal rule instead, a dated note and a one-line change to
     `comparison_starts` follow before the first nightly read.
  5. **Guards.** L11 is in the wave-2 Holm family (m = 3, `scripts/lab_guards.py`). The runner that builds the
     200 lottery books does not exist yet, so a frozen L11 read carries no `guard_inputs.wave2_lottery` and its
     lottery guard reads **unavailable** (never pass or fail); Holm reads the primary one-sided p. Nothing is
     adopted by a pass.
  6. **Scheduler.** `lab_scheduler.GROUP_ORDER` gains `l11` (from2005 bars, its own EDGAR facts cache
     `l11_facts`). It freezes its own coverage first, then the read after the usual cooling days, once. A frozen
     read is never re-run. L11 is outside L9's lottery windows and outside the m = 8 family, so the scheduler
     neither waits for it before L9's read nor builds an L9 window for it.
  7. **Not changed:** the share-count reader, the 400-day age limit, the 330 to 455 day pairing, the 20% split
     threshold, the outlier rule, the statuses, the STOP rule, no FMP market-value cross-check (2026-12-21
     decision above), every threshold and every date above. The read is frozen by the nightly scheduler; this PR
     reads no return.
