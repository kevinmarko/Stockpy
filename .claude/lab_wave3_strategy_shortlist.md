# Paper lab wave 3: new-strategy shortlist (2026-12-21)

Research only. Nothing is registered, built or traded. Every group below is a new strategy, so building any
of it needs the operator's OK (CLAUDE.md, "Ask the operator first"). No backtest or paper data was read to
make this list, so any item can still be pre-registered cleanly.

## What already exists (not re-proposed)

- Lab L1-L13: 12-1 momentum (raw vs managed), GBM ranker, sector-neutral quality (gross profitability,
  accrual quality, leverage, earnings stability), ETF trend vs 60/40, 1-week reversal, low volatility,
  earnings surprise drift, sector-neutral earnings yield, random lottery, insider purchases, net share
  issuance, residual momentum, announcement-return drift.
- Signal modules in M1: aroon, MACD, RSI-2, RSI extremes, relative strength, time-series momentum,
  cross-sectional momentum, dividend quality, Graham value, sector quality rank, Sortino/drawdown,
  multifactor, news catalyst, edge GARCH, forecast alignment, LGBM ranker, macro regime, regime multiplier.
- **L11, L12 and L13 are registered but not built** (no books, runner or scheduler entry; plan
  `.claude/lab_wave2_registration_implementation_plan.md`, "Out of scope"). Building them is the cheapest
  next step for new evidence and should come before a wave 3.

## Constraints that shape the list

- Data: FMP or Yahoo only. Bars from 2005; EDGAR facts; FMP `/grades` per-event analyst rating changes
  (checked 2026-12-21: PG has 388 events from 2012-02-28, so a backtest from 2012 is possible; whether the
  history is point-in-time, i.e. never back-filled, is unknown and needs a coverage pass).
- Universe: the 500 most liquid US names. Most anomalies are weakest in large caps (momentum profits fall
  sharply with size: Hong, Lim and Stein 2000), and published anomalies lose about half their return after
  publication (McLean and Pontiff 2016). Expect small edges.
- Power: the lab judges on the backtest (a 21-year backtest detects a Sharpe gain of about 0.17; a
  14-year one, as for anything needing `/grades`, detects less). Each wave is its own Holm family, so a
  wave of 3 is cheaper in power than a wave of 6.

## Ranked shortlist

| # | Idea | Signal (one line) | Data | Why it might add something | Main doubt |
|---|---|---|---|---|---|
| 1 | Analyst rating-change drift | Within sector, rank by (upgrades − downgrades) over the last 60 sessions; hold the top 20% | FMP `/grades` (new endpoint; one call per name, metered) | Nothing in the lab uses analyst actions; a classic drift (Womack 1996; Jegadeesh et al. 2004) | History may not be point-in-time; later work finds the drift weaker and hard to exploit (Rees 2016); backtest only from 2012 |
| 2 | Industry momentum | Rank FMP industries by 6-month return (equal-weight members); hold names in the top 20% of industries | Bars + FMP `profile` industry | Moskowitz and Grinblatt (1999) find industry momentum drives much of stock momentum; tests a different construction of L1's idea | Industry labels are today's (a mild lookahead, disclosed); high overlap with L1/L12 |
| 3 | Overnight-return momentum | Rank by the 12-month sum of overnight returns (open vs prior close); hold the top 20% | Bars with opens | Lou, Polk and Skouras (2019) find momentum earned overnight persists, while intraday returns behave differently; cheap, bars only | Needs opens consistently adjusted (coverage check); open prints in early years can be noisy |
| 4 | Dividend initiation / increase drift | Hold names within 60 sessions after a dividend initiation or a raise of at least 10% | FMP dividend history (declaration dates) | Event drift after dividend news (Michaely, Thaler and Womack 1995); reuses L7's event plumbing | Few events in 500 large caps; overlaps the dividend-quality module |

## Considered and dropped

- **52-week-high nearness** (George and Hwang 2004): a longer value-weighted replication finds plain momentum
  subsumes it, which matches our large-cap universe. At most a sibling arm inside L1, not a group.
- **Same-calendar-month seasonality** (Heston and Sadka 2008): needs 10-20 years of history per signal, so
  with bars from 2005 the backtest would be very short, and Keloharju, Linnainmaa and Nyberg (2021) show the
  same-month gains are offset by reversals in the other months.
- **Accruals, gross profitability:** already inside L3.
- **Asset growth:** close to L11's net issuance (both are investment effects).
- **Betting against beta:** close to L6 low volatility.

## Suggested order

1. Build L11-L13 (already registered; needs the operator's go-ahead as new strategies).
2. Run a free coverage pass for #1 (is `/grades` point-in-time, and how many events per year across the
   universe) before registering it.
3. If wave 3 goes ahead: register #1-#3 as one Holm family of three, backtest only, the L10-L13 precedent.

**2026-12-21 update:** the free coverage check for #1 now exists: `scripts/lab_grades_coverage.py` (research only, nothing registered, nothing traded). Run it after 20:00 ET: `NO_VENV_REEXEC=1 .venv/bin/python -m scripts.lab_grades_coverage --dry-run`, then `--limit 25` for a trial, then the full run (one `/grades` call per name in one admitted job; exit 75 if refused). A week or more later, re-run and compare with `--diff <first snapshot>` for the back-fill (point-in-time) test. Detail: `docs/FMP_INTEGRATION.md` section 30.

**2026-12-21, later (coverage result for #1; nothing above is edited; no return computed):** full `/grades` run over the 1,359-name lab candidate list (forced in daytime, about 180 MB reserved): 1,094 names with events, 265 empty, 0 failed. Earliest event 2011-12-08. Names covered per year rise from 48.6% (2012) to 69.4% (2026); events per year from about 8,700 (2012) to about 30,000 (2026), with roughly 1,200 to 2,300 upgrades and a similar number of downgrades each year. A usable window would start in 2012. Point-in-time status is not proven by one snapshot: re-run with `--diff` in about three months (snapshot `~/.stockpy_local/lab_caches/grades/grades_2026-12-21.json.gz`) before registering anything.

## 2026-12-21, second research pass (nothing above is edited; nothing registered; no return computed or read)

**Baseline to expect:** after spreads and post-publication decay, the average of 204 published anomalies nets about 4 bps a month, and combinations about 20 bps (Chen and Velikov 2023, long-short). So prefer few ideas, low overlap with L1-L13, and data we already hold.

| # | Idea | Rule sketch | Data | Evidence | Main doubt |
|---|---|---|---|---|---|
| A | Residual short-term reversal | L5's weekly losers, ranked on market- and sector-adjusted return; control = L5's raw losers | Bars only; reuses L5 and L12 code | Blitz, Huij, Lansdorp and Verbeek (2013): profitable net of costs even in the 500 or 100 largest US stocks after 1990, where raw reversal earns about zero | Long-short and their sample ends in 2010; high turnover; our one-session wait gives up part of it |
| B | Earnings-cycle timing | Hold names outside the two weeks before their predicted report; control = the same universe with no timing | Cached earnings rows; date predicted from past reports only | Linnainmaa and Zhang, "The Earnings Announcement Return Cycle" (working paper): negative abnormal returns before reports, positive after, a feature of stocks widely covered by analysts | Long-only captures part of it; predicted dates are noisy; actual dates would be lookahead |
| C | Dividend-month premium | Hold names predicted to go ex-dividend next month; control = the same payers in other months | FMP dividends, about one call per name | Hartzmark and Solomon (2013) | Published 13 years ago, no post-publication check found; overlaps the dividend-quality module |
| D | Cash-based operating profitability | Sector-neutral rank; control = L3's quality arm | EDGAR facts | Ball, Gerakos, Linnainmaa and Nikolaev (2016): beats accrual-based profitability and subsumes accruals | Close to L3; partial EDGAR coverage before about 2012 |
| E | Combination of lab survivors | Equal-cash separate sleeves vs one combined score, over groups that pass their own read | Existing books | Mixed: AQR (2017) favors one score under a tracking-error limit; Vogel (2021) and Morales (2026) favor separate sleeves | Only after L1-L13 are read; picking survivors on the same data biases the backtest, so judge it on new paper data |

**Recommended wave 3 (one Holm family of three): A, B and C.** This replaces "register #1-#3" under Suggested order: #1 (analyst grades) waits for the snapshot comparison in about March 2027, and #2 and #3 are both momentum variants close to L1 and L12. D is next in line. E follows once there are survivors. All are backtest only first; no paper sleeve until a read passes.

**Dropped in this pass:** S&P 500 addition effect ("The Disappearing Index Effect", HBS working paper 23-025); volatility-managed market exposure (Cederburg et al. 2020 find most gains fail out of sample, and L1 already tests managed momentum); 10-K text changes (Cohen, Malloy and Nguyen 2020: large reported effect, but it needs a new full-text filing pipeline and the sample ends in 2014); end-of-month S&P 500 reversal (Graziani 2024 working paper: only 12 signals a year, so very low power).

Sources were read at abstract or excerpt level, not in full. Read the papers behind A, B and C in full before registering.

**2026-12-21, later still (corrections after reading the papers; nothing above is edited; no return computed):**

- **B is wrong as written.** Linnainmaa and Zhang's premium period runs from two weeks *before* a report to a week
  after it, so leaving a stock out before its predicted report skips days the paper finds good. The weak stretch is
  about trading days 35 to 50 after the *last* report, and needs no date prediction. Registered that way as L15.
- **C now has a post-publication check.** Chen and Zimmermann's replication shows about no effect from 2012 to 2025
  once small stocks are left out (numbers in `docs/experiments/l16_dividend_month.md`). Registered as L16 with that
  disclosed.
- **A** is supported as an industry-relative rule, not as a market-beta regression. Registered as L14.
- The operator chose "All three, corrected" on 2026-12-21: L14, L15 and L16, one Holm family of three, backtest only.
