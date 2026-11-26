# V3X left-tail attribution (backlog F4): diagnostic, 2026-11-25

> **In-sample diagnostic, not a validated improvement.** Every attribution and every toggle row
> below is computed on the same history it describes, so it carries multiple-testing risk. This
> work changes no live paper rule, setting, gate threshold, window, variant or trial count. The
> rows are hypotheses for the pre-registered studies (S2, S3). They are not reasons to change a
> rule.

Tool: `python -m validation.paper_rules_tail_attribution --help`
(`validation/paper_rules_tail_attribution.py`, tests in `tests/test_paper_rules_tail_attribution.py`).

## Question

The V3X paper-rules configuration is an honest FAIL. The 2026-11-21 Mac run gave Sharpe 0.326,
DSR 0.919, skew −2.96 and kurtosis 106 (`docs/VALIDATION_STRATEGY_FIX_LOG.md`, "V3X real run").
V3X was the live configuration from #1249 to 2026-11-25: calibrated HMM, 3 entries/day, 2 per
sector, 2.5× ATR14 stop with a 5-day cooldown, and the 0.10 run-up cap. The family passed in that
run (Sharpe 0.787, DSR 0.970; harness-selected variant `NONE`). Which rules does the left tail
come from?

> **Update:** the tool has now run on real data (section 6, Mac run 2026-11-25, in-sample). In
> that run V3X trades on 77.6% of days and its Sharpe is 0.765, so the 2026-11-21 FAIL does not
> reproduce in the current regime configuration. Sections 1–4 are kept as written before the run.

## What was and was not measured here

**The live numbers were not reproduced in this session.** The fix-log run used FMP
dividend-adjusted bars for `PAPER_RULES_UNIVERSE` (101 names, 2005-01-01 to 2026-11-20). It also
used the local FRED macro store for the point-in-time HMM. The cloud container has no
`FMP_API_KEY`, its egress proxy refuses `financialmodelingprep.com` (HTTP 403), and it has no macro
store. So this session has:

1. **Arithmetic on the published figures** (below). It uses only numbers already in the fix log
   and measures nothing new.
2. **The tool**, checked on a seeded synthetic market with planted catastrophic trades. The
   synthetic tables show what the tool does. They say nothing about V3X.
3. **The command for the operator's Mac**, which reuses the fix-log entry's exact data path.

### Two facts that change how to read the V3X FAIL

- **V3X is no longer what trades.** Since 2026-11-25 (S3 amendment 8,
  `docs/experiments/s3_entry_rules.md`), live paper runs with:
  - no daily, sector or run-up cap;
  - no stop re-entry cooldown and no earnings blackout;
  - the 2.5× stop;
  - the regime size-down floor at 0.25;
  - regime vetoes skipped.

  The tool replays an approximation of this as the `live_2026_11_25` toggle row.
- **The 2026-11-21 V3X run barely traded.** Its point-in-time HMM had a reading on 653 of 5,507
  sessions, first on 2024-04-17. V3X had positions on 7.7% of days, mean exposure was 4.3%, and it
  made 216 entries in 20 years (fix log, "Correction"). Later runs used different HMM inputs
  (BAA10Y credit input, T = 64) and give different V3X numbers. Run the tool against the current
  configuration.

## 1. Arithmetic on the published figures (no new measurement)

**DSR.** The PSR formula (`validation.metrics.deflated_sharpe_ratio` with one trial and the
correction on) gives these values for the published inputs. The inputs are Sharpe 0.326, skew
−2.96, kurtosis 106 and n = 5,003 replay days.

| Inputs | PSR(0) |
|---|---|
| Published moments | **0.9196**. The published DSR is 0.919, so it is consistent with this formula on these inputs. |
| Same Sharpe, normal tails (skew 0, kurtosis 3) | 0.9268 |
| Sharpe needed for 0.95, published moments | 0.385 |
| Sharpe needed for 0.95, normal tails | 0.369 |

**Reading (arithmetic):** the fat tails cost about 0.007 of DSR. V3X misses 0.95 mainly because
its Sharpe is low, not because of its tail. The gap-closing Sharpe is about 0.39, against 0.37
with normal tails. Whether the kurtosis figure is excess or raw makes no difference at this
precision.

**Zero inflation.** Take a series that is exactly 0.0 on a share (1 − p) of days. Assume the
mean on active days is small next to the spread, which holds for daily returns. Then:

- all-days skew ≈ active-day skew / √p;
- all-days raw kurtosis ≈ active-day raw kurtosis / p.

`moment_decomposition` computes both sides. In the synthetic demo below, zero inflation alone
predicts an all-days excess kurtosis of 212.7, and the observed value is 212.1. With p ≈ 0.077 (the
share of days with positions in the 2026-11-21 run):

| Quantity | Value |
|---|---|
| Active-day skew implied by the published −2.96 | about −0.82 |
| Active-day excess kurtosis implied by the published 106 | about 5.4 |
| All-days excess kurtosis of a perfectly normal active book at p = 0.077 | about 36 |

An active-day skew near −0.8 and excess kurtosis near 5 is ordinary for a long-only daily equity
book. **So the published moments do not require catastrophic trades.** A book that is ordinarily
fat-tailed and sits in cash about 92% of the time produces them. This is a hypothesis: the tool's
`moments` block measures it directly on the Mac run. It uses p from the days with positions, which
the fix log reports, while the tool's active share also counts entry days.

## 2. Method

Everything below runs on one replay (`validation/paper_rules_replay.simulate_paper_rules`)
without changing it. The replay module gained two additive disclosures: `SimResult.open_at_end`,
and `entry_fee` / `exit_fee` on each trade. `scripts/refresh_validations.py::_compute_paper_rules_family`
now also returns its `market`, `regimes` and `sim_kwargs`. The returns, trades' P&L and counters
are unchanged; the existing replay and refresh tests pass unchanged.

**Trade ledger (`trade_ledger`).** Each closed and open-at-end trade gets two sets of fields.

From the decision row (the close before the fill):

- the live-rounded score;
- the 20-day run-up;
- the regime multiplier;
- the entry ATR;
- the weight.

From the hold:

- the stop level;
- days the stop was breached;
- days the price-ratio guard (`STOP_MIN_PRICE_RATIO` 0.5 / `STOP_MAX_PRICE_RATIO` 2.0) skipped a
  stop that would have fired, and the loss taken after the first such skip;
- the worst overnight gap, and whether an open crossed the stop;
- missing, stale and jumping bars;
- the loss budget (shares × multiple × ATR + fees) and the loss beyond it.

**Primary cause of each of the worst `--tail-quantile` (default 2%) trades.** The first matching
rule wins.

| Order | Cause | Bucket | Rule |
|---|---|---|---|
| 1 | `data_quality` | data quality | A missing close, at least 5 identical closes in a row, or a move of 40% or more that reverts to within 10% inside 5 sessions (a bad bar). A crash that persists is not a data error. |
| 2 | `stop_guard_skip` | exit rule | The guard skipped a stop that would have fired, and at least 25% of the loss came after that first skip. |
| 3 | `gap_through_stop` | gap risk | An open crossed the stop level, or the stop exit filled at least 1 ATR below the decision close. |
| 4 | `large_overnight_gap` | gap risk | A gap at or beyond the lesser of 8% and 3 ATR. It may be an earnings or other event; the blackout itself is not replayable. |
| 5 | `stop_unavailable` / `no_stop_rule` | exit rule | No ATR, or no stop rule while the loss went beyond 2.5 ATR. |
| 6 | `slow_exit` | exit rule | A RISK REDUCE or open-at-end loss beyond the stop, with no guard skip. |
| 7 | `oversized_position` | position size | The entry weight is in the replay's top 10%. |
| 8 | `entry_runup_near_cap`, `entry_low_regime_multiplier`, `entry_reentry_after_stop` | entry rule | Run-up at or above 75% of the cap; multiplier below 0.5; re-entry soon after a stop exit. |
| 9 | `possible_split_ratio_move` | data quality | A persisting move within 2% of a split ratio. It is informational only, because price alone cannot tell a mis-adjusted split from a real 50% drop. |
| 10 | `ordinary_within_stop_budget` | ordinary | None of the above. |

The thresholds are fixed constants in the module, chosen before any real run. Every applicable
tag is listed next to the primary cause.

**Worst days.** `attribute_worst_days` splits each of the worst 1% of days into per-trade P&L
contributions and reports which causes drove them. A reconciliation residual against the
simulator's equity is shown with each day. It is float noise only: the tests check it to 1e-6 ×
equity, with and without costs.

**Sensitivity (`rule_sensitivity`).** The base is re-run with one rule toggled at a time. Each row
reports:

- Sharpe and PSR(0);
- DSR deflated for the family's 15 effective trials, using the variants' Sharpe variance;
- skew, excess kurtosis and MaxDD;
- entries, stop exits and guard-skipped stop days.

The toggles are:

- run-up cap, ATR stop, cooldown, entry cap and sector cap, each switched off;
- the stop guard switched off (a patch of the replay module's constants, restored on exit; the live
  `execution/paper_entry_rules.py` constant is never touched);
- regime input replaced by NONE's;
- S2's 2.0× and 3.5× stop arms;
- the shipped regime floor;
- regime vetoes off;
- `live_2026_11_25`.

Three rules are listed as **not replayable** and get no numbers: the earnings blackout (no
point-in-time earnings source), a time stop (none exists) and the probe weight.

## 3. Synthetic demo (synthetic data: shows the tool's behaviour only)

`python -m validation.paper_rules_tail_attribution --source synthetic` (seed 7):

- 1,000 sessions and 12 names.
- A "V3X-like" regime has no reading for the first 75% of days.
- Two planted trades sit inside the active span:
  - CRSH gaps overnight to 0.45 × the prior close, then slides another ~26%. Its HOLD score keeps
    the guard skipping the stop the whole way down.
  - GAPD gaps 20% through its stop.

| | Sharpe | PSR(0) | skew | excess kurtosis | active share |
|---|---|---|---|---|---|
| V3X-like (synthetic) | −0.482 | 0.132 | −10.16 | 212.1 | 24.9% |
| V3X-like, active days only | | | −4.98 | 50.7 | |
| NONE (synthetic) | 0.789 | 0.937 | −0.88 | 8.8 | 99.8% |

What the tool found:

- **Zero inflation:** it predicts 212.7 against the observed 212.1.
- **Leave-one-out:** removing the single worst day takes skew from −10.2 to −1.1 and kurtosis from
  212 to 19.
- **Worst trade:** CRSH, −67.1% on the trade and −5.6% of equity, 35.5% of all losing P&L. Its
  primary cause is **`gap_through_stop`** (gap risk), with `stop_guard_skip` and
  `large_overnight_gap` as secondary tags. The guard skipped the stop on 31 days, but only 18% of
  the loss came after the first skip, below the 25% bar. Most of the loss arrived in the gap,
  which no stop can prevent.
- **Guard toggle:** with the guard off, Sharpe moves by only +0.037.

Rule sensitivity on the synthetic V3X-like book (in-sample, synthetic):

| toggle | Sharpe | Δ Sharpe | PSR(0) | skew | excess kurtosis | MaxDD | entries | stop exits |
|---|---|---|---|---|---|---|---|---|
| base | −0.482 | 0.000 | 0.132 | −10.16 | 212.1 | 8.7% | 41 | 28 |
| runup_cap_off | −0.255 | +0.227 | 0.293 | −8.94 | 181.5 | 8.4% | 40 | 27 |
| atr_stop_off | −0.111 | +0.371 | 0.410 | −9.40 | 204.0 | 5.7% | 18 | 0 |
| stop_guard_off | −0.445 | +0.037 | 0.155 | −10.12 | 211.1 | 8.2% | 42 | 30 |
| cooldown_off | −0.240 | +0.243 | 0.303 | −10.44 | 232.9 | 6.6% | 38 | 24 |
| entry_cap_off | −0.482 | 0.000 | 0.132 | −10.16 | 212.1 | 8.7% | 41 | 28 |
| sector_cap_off | −0.470 | +0.013 | 0.142 | −9.62 | 198.8 | 9.4% | 44 | 30 |
| regime_none | 0.749 | +1.231 | 0.933 | 0.20 | 0.1 | 6.3% | 114 | 85 |
| atr_stop_2_0 | −0.544 | −0.062 | 0.100 | −10.19 | 211.3 | 10.2% | 50 | 37 |
| atr_stop_3_5 | −0.161 | +0.322 | 0.368 | −10.24 | 225.8 | 5.8% | 29 | 15 |
| live_2026_11_25 | −0.214 | +0.268 | 0.326 | −8.35 | 167.1 | 8.4% | 41 | 25 |
| reference: NONE | 0.789 | +1.271 | 0.937 | −0.88 | 8.8 | 8.6% | 52 | 0 |

The synthetic regime has no low multipliers and no vetoes, so `regime_floor` and
`regime_vetoes_off` equal the base there. The synthetic scores are random, so the stop toggles mean
nothing beyond this fixture. The table shows that the rows compute and that the replay is not
changed. Do not read it as evidence about any rule.

## 4. What this suggests for S2 / S3 (hypotheses only)

Each hypothesis needs the Mac run (section 5) before it means anything, and pre-registration
before any rule changes.

- **H1. The V3X FAIL is mostly dilution, not tail.** On the published numbers, fat tails cost
  about 0.007 of DSR, and the kurtosis is consistent with an ordinary book that trades about 8% of
  days.
  - **For S3:** regime handling decides how often the book trades: the size-down floor, the vetoes,
    and what a missing reading does. That probably matters more for the replay verdict than any
    tail rule, so S3 arms D (floor 0.50), E (no regime sizing) and F (vetoes) are the comparison
    most likely to move it.
  - **Check on the Mac run:** the `moments.zero_inflation_predicted_excess_kurtosis` value against
    the observed kurtosis, and the leave-worst-k-days-out rows.
- **H2. An ATR stop cannot cap an overnight gap.**
  - **For S2:** stop losses that gap through the stop should look much the same in arms A, B and C,
    since each exits at the next open. Any B-vs-A difference should then sit in the non-gap stop
    exits.
  - **Proposal for S2's analysis:** report gap-through-stop exits as their own group.
  - **Check on the Mac run:** the `gap_through_stop` / `large_overnight_gap` share of the worst
    trades and the worst days, and the `atr_stop_2_0` / `atr_stop_3_5` rows (in-sample).
- **H3. The 0.5 price-ratio guard (F3) matters only when a name keeps falling after it is already
  below half its entry price.** `loss_after_guard_block` measures how much of each loss the guard
  let through.
  - **Prediction:** that share is small over 2005–2026, because few names lose half their value
    and then keep falling within one hold.
  - **If the Mac run shows otherwise:** F3, recording "guard blocked" as its own S2 outcome, becomes
    more urgent.
- **H4. The earnings blackout cannot be judged from the replay.** S3 arm H is its only evidence
  source. `large_overnight_gap` flags candidate event gaps, which can be checked against an
  earnings calendar by hand. Treat that check as evidence for designing arm H, not as a replay
  result.
- **H5. Methods note for future write-ups.** Quote skew and kurtosis on active days, next to the
  all-days figures, for any variant that is flat on most days. The all-days figures mostly measure
  how often the book is in cash.

## 5. Run it on the operator's Mac

```bash
.venv/bin/python -m validation.paper_rules_tail_attribution --source fmp --start 2005-01-01 \
    --end 2026-11-25 --out-dir reports/tail_attribution 2> reports/tail_attribution/fmp_run_stderr.log
```

- **What it does:** it downloads the same bars and runs the same family builder as
  `python -m scripts.refresh_validations --strategies paper_rules_family`, minus the FRED-lag
  sensitivity (`lag_sensitivity=False`): that check is two more full HMM ensemble walk-forwards
  whose result this tool never reads. The variants, regimes and returns are identical either way
  (`tests/test_refresh_validations.py::TestPaperRulesFamilyLagSensitivitySkip`).
- **How long:** the regime model is a 6-fit ensemble (`HMM_ENSEMBLE_SEEDS` × `HMM_ENSEMBLE_WINDOW_DAYS`,
  3 × 2 since 2026-11-23), and each fit is a weekly-refit walk-forward over 2005 → today, about
  8 minutes on the Mac. So the first run takes roughly 50 minutes; the log prints one
  `pit_hmm_regime: ensemble member i/6 ...: start.` / `... done in N min.` line per fit. The first
  attempt (2026-11-25) was stopped after member 1 of 6 because nothing showed progress; before this
  fix it would also have run the 12 lag-sensitivity fits (about 2½ hours in total).
- **Pin `--end`.** Each finished fit is cached under `LOCAL_DATA_ROOT/cache/pit_hmm/`, keyed on the
  data itself, so a rerun on the same span reuses the finished fits and takes minutes. Without
  `--end` the span ends "today" and moves every day, so the cache never matches.
- **What it writes:** `reports/tail_attribution/fmp_V3X_tail_attribution.{json,md}`. The JSON
  records the PIT HMM configuration and the replay span, so the run can be matched to a fix-log
  entry.
- **Which HMM it uses:** the HMM inputs come from that machine's runtime flags, as in every family
  run. Record them next to the result.
- **Other options:** `--variant` attributes another variant, `--reference` picks the comparison
  (default: the family's harness-selected variant), and `--json` prints the result on stdout.
- **Afterwards:** paste the tables into this file under a dated "Mac run" heading. Keep the
  in-sample label.

## 6. Mac run (2026-11-25, in-sample)

> **IN-SAMPLE DIAGNOSTIC, not a validated improvement.** Every number below is computed on the
> history it describes. No live rule, setting, gate threshold, variant or trial count changed.
> The toggle rows are hypotheses for S2 / S3, not reasons to change a rule.

**Run.** On the operator's Mac, main at `026b01a4` (#1489), about 28 minutes (fits 1–4 of 6 came
from the PIT cache):

```bash
.venv/bin/python -m validation.paper_rules_tail_attribution --source fmp --start 2005-01-01 \
    --end 2026-11-25 --out-dir ~/.stockpy_local/reports/tail_attribution
```

- Universe `PAPER_RULES_UNIVERSE`, bars 2005-01-01..2026-11-25. Replay span 2007-01-04..2026-11-25.
- Variants simulated: N, NONE, V0, V0X, V1, V2, V3, V3R, V3RX, V3X. Harness-selected (full-sample
  argmax): **V3R** (it was `NONE` in the 2026-11-21 family run).
- The tables below were copied from the run's `fmp_V3X_tail_attribution.md`, which stays on the Mac
  (`~/.stockpy_local/reports/tail_attribution/`, with the 216 KB JSON). This file has a summary only.

### 6.1 Headline: V3X and the reference V3R

| | Sharpe | PSR(0) | skew | excess kurtosis | MaxDD | total return | active share |
|---|---|---|---|---|---|---|---|
| V3X (base) | 0.765 | 1.000 | −0.79 | 5.7 | 19.0% | 234.1% | 77.6% |
| V3R (reference) | 0.886 | 1.000 | −0.68 | 5.7 | 13.1% | 233.0% | 77.1% |

Active days only: V3X skew −0.73, excess kurtosis 3.8. V3R skew −0.64, excess kurtosis 3.8.

**This is not the book the 2026-11-21 fix-log run measured.** That run's V3X had positions on 7.7%
of days and a Sharpe of 0.326. Here V3X trades on 77.6% of days, because the point-in-time HMM
now gives a reading across the whole replay. Several things differ between the two runs, and this
run cannot say which one matters:
- the 6-fit HMM ensemble (since 2026-11-23) and other HMM input changes;
- the replay end date;
- the code on main at each date.

**Gate thresholds, as this tool computes them (not the harness):** Sharpe 0.765 > 0.5,
DSR 0.998 > 0.95 (15 trials, cross-variant Sharpe variance 0.00397), MaxDD 19.0% < 30%.
- PBO is **not** computed by this tool.
- The fix log's V3X verdict is the 2026-11-21 harness run, and this diagnostic does not replace
  it. The authoritative check is a fresh
  `python -m scripts.refresh_validations --strategies paper_rules_family` run on the Mac.

**Leave the worst k days out** (post hoc, so it can only raise Sharpe):

| k | V3X Sharpe | skew | excess kurtosis | V3R Sharpe | skew | excess kurtosis |
|---|---|---|---|---|---|---|
| 0 | 0.765 | −0.79 | 5.7 | 0.886 | −0.68 | 5.7 |
| 1 | 0.799 | −0.67 | 4.8 | 0.911 | −0.63 | 5.5 |
| 3 | 0.847 | −0.59 | 4.3 | 0.961 | −0.54 | 5.0 |
| 5 | 0.893 | −0.51 | 3.9 | 1.010 | −0.45 | 4.6 |
| 10 | 1.002 | −0.35 | 3.2 | 1.119 | −0.29 | 3.9 |

The 10 worst of about 5,000 sessions (0.2%) cost V3X about 0.24 of Sharpe. That is the normal
behaviour of a long-only equity book with a few crash days. It is not evidence that any one rule
caused them.

### 6.2 Worst trades and worst days (V3X)

- **Worst trades:** the worst 33 of 1,610 trades are 11.2% of all losing P&L.
  - Every one of the 33 has **0 guard-blocked stop days**.
  - The primary causes are mostly `gap_through_stop`, `large_overnight_gap`, `slow_exit` and
    `entry_low_regime_multiplier`.
  - The worst is CMG, 2020-01-28..2020-02-28, a `stop_atr` exit at −15.3% (−0.74% of equity, worst
    overnight gap −4.2%).
- **Worst 51 days, loss by primary cause** (reconciliation residual 0):

| cause | V3X share | V3R share |
|---|---|---|
| ordinary_within_stop_budget | 32.0% | 51.9% |
| large_overnight_gap | 20.6% | 17.8% |
| entry_low_regime_multiplier | 15.9% | 4.6% |
| gap_through_stop | 12.9% | 11.0% |
| oversized_position | 8.8% | 11.7% |
| entry_runup_near_cap | 7.7% | — |
| slow_exit | 1.5% | 1.8% |
| data_quality | 0.4% | 0.6% |
| entry_reentry_after_stop | 0.3% | 0.6% |

V3R's worst 25 of 1,229 trades are 10.8% of its losing P&L.

### 6.3 Rule sensitivity on V3X (one toggle at a time)

| toggle | Sharpe | Δ Sharpe | DSR | skew | excess kurtosis | MaxDD | entries | stop exits | stop days skipped by the ratio check |
|---|---|---|---|---|---|---|---|---|---|
| base | 0.765 | 0 | 0.998 | −0.79 | 5.7 | 19.0% | 1610 | 236 | 621 |
| runup_cap_off | 0.753 | −0.012 | 0.997 | −0.83 | 5.9 | 18.7% | 1647 | 244 | 592 |
| atr_stop_off | 0.755 | −0.009 | 0.998 | −0.78 | 6.3 | 18.6% | 1516 | 0 | 0 |
| stop_guard_off | 0.765 | 0.000 | 0.998 | −0.79 | 5.7 | 19.0% | 1610 | 236 | 0 |
| cooldown_off | 0.717 | −0.048 | 0.996 | −0.81 | 6.0 | 20.2% | 1628 | 244 | 638 |
| entry_cap_off | 0.756 | −0.009 | 0.998 | −0.77 | 5.4 | 19.1% | 1649 | 234 | 785 |
| sector_cap_off | 0.660 | −0.105 | 0.992 | −0.74 | 5.2 | 27.3% | 1645 | 305 | 561 |
| regime_none | 0.809 | +0.045 | 0.999 | −0.73 | 4.8 | 14.7% | 1944 | 258 | 589 |
| atr_stop_2_0 | 0.745 | −0.019 | 0.997 | −0.78 | 5.8 | 17.4% | 1715 | 378 | 769 |
| atr_stop_3_5 | 0.728 | −0.036 | 0.996 | −0.83 | 6.1 | 19.9% | 1583 | 140 | 807 |
| regime_floor | 0.765 | 0 | 0.998 | −0.79 | 5.7 | 19.0% | 1610 | 236 | 621 |
| regime_vetoes_off | 0.783 | +0.018 | 0.998 | −0.79 | 5.3 | 14.5% | 2840 | 272 | 1003 |
| live_2026_11_25 | 0.772 | +0.007 | 0.998 | −0.55 | 2.9 | 28.8% | 3840 | 456 | 2090 |
| reference:V3R | 0.886 | +0.121 | 1.000 | −0.68 | 5.7 | 13.1% | 1229 | 194 | 454 |

Not replayable: `earnings_blackout` (no point-in-time earnings source), `time_stop` (none in the
replayed rules), `probe_weight`.

**How to read the Δ Sharpe column.** Each row replays the same 20 years with one rule changed, so
the rows are paired. But the tool gives no standard error for a difference. For scale, the
sampling error of a single 20-year annualized Sharpe is roughly 1/√20 ≈ 0.22. The paired error
is smaller, but nothing here measures it. Treat every |Δ| below about 0.05 as "no detectable
difference".

**About the last column (the table heading was renamed for this file).** The tool's own heading is "guard-skipped
stop days". It counts `stop_skipped_price_ratio`: days a held name's close/entry ratio was outside
[0.5, 2.0], so the stop check was skipped (`validation/paper_rules_replay.py`, the ATR-stop block).
- A guard *block* is a separate counter: the ratio is below 0.5 **and** the stop level is breached.
- Below 0.5 a 2.5× ATR14 stop is breached unless ATR14 is above 20% of the entry price. So almost all
  of the 621 days are holdings that had **more than doubled**, where the stop is far away anyway.
  That is an inference from the code; the JSON's `stop_guard_blocked_days` counter would confirm it.
- That is why `stop_guard_off` matches base exactly.

### 6.4 The four predictions, checked

1. **"V3X fails mainly on Sharpe, not its tail" (H1, section 1).**
   - **Premise superseded.** In this configuration V3X does not fail on Sharpe: 0.765 against the
     about 0.39 the 2026-11-21 moments needed.
   - **The tail still costs almost nothing:** with the observed moments versus normal tails, the
     family DSR moves from 0.9985 to 0.9982 (−0.0003, `validation.metrics.deflated_sharpe_ratio`,
     n ≈ 5,000 sessions).
   - The "dilution" half of H1 fits too: the run that traded on 7.7% of days had Sharpe 0.326, and
     this one trades on 77.6%. Section 6.1 explains why the two runs can't be compared directly.
2. **"The extreme kurtosis is mostly zero inflation" (H1 / H5): confirmed, on a much smaller
   effect.**
   - Zero inflation alone predicts an all-days excess kurtosis of 5.8; observed 5.7.
   - Active-day skew −0.73 is close to the predicted about −0.8. Active-day excess kurtosis 3.8 is
     below the predicted about 5.4.
   - With the book in the market 77.6% of the time, there is little zero inflation left. The 2026-11-21
     figures (skew −2.96, kurtosis 106) do not recur.
3. **"An ATR stop cannot cap an overnight gap" (H2): consistent.**
   - Gaps (`large_overnight_gap` 20.6% + `gap_through_stop` 12.9%) are about a third of the
     worst-day loss. The other two thirds are ordinary losses within the stop budget (32.0%) and
     sizing/entry causes.
   - Changing the stop width barely moves Sharpe: 2.0× −0.019, 3.5× −0.036, no stop −0.009. All
     are inside the noise band above.
   - What the stop does change is the tail shape. With no stop, kurtosis rises from 5.7 to 6.3.
     The 2.0× stop has the lowest MaxDD of the three (17.4%).
   - **For S2:** in-sample this suggests the A/B/C arms will differ more in drawdown than in
     Sharpe. Reporting gap-through-stop exits as their own group still looks right.
4. **"The 0.5 guard rarely matters" (H3): confirmed, more strongly than predicted.**
   - 0 guard-blocked stop days on every one of the 33 worst trades.
   - `stop_guard_off` is identical to base on every column except the skipped-days counter.
   - Over 2007–2026 the guard never stopped a V3X stop from firing on a breached position.
   - So F3 ("guard blocked" as its own S2 outcome) is a reporting nicety, not an urgent fix.

### 6.5 Other things the table shows (in-sample, hypotheses only)

- **The sector cap is the rule that matters most.**
  - Turning it off costs −0.105 Sharpe and raises MaxDD from 19.0% to 27.3%. It is the only toggle
    clearly outside the noise band.
  - The live paper configuration has had no sector cap since S3 amendment 8.
- **The live approximation (`live_2026_11_25`)** has about the same Sharpe (0.772), but MaxDD is
  28.8%, close to the 30% gate. That is the most decision-relevant row for S3: the live rule set
  (no caps, no cooldown, the regime floor, vetoes off) buys nothing in Sharpe over V3X and costs
  about 10 points of drawdown, in-sample.
- **Regime handling** (S3 arms D/E/F): `regime_none` +0.045 (MaxDD 14.7%), `regime_vetoes_off`
  +0.018 (MaxDD 14.5%), `regime_floor` no change.
  - These Sharpe gains are inside the noise band, but both rows cut MaxDD by about 4 points.
  - `entry_low_regime_multiplier` is 15.9% of V3X's worst-day loss but 4.6% of V3R's.
  - The S3 regime arms are where to look; this run settles nothing about them.
- **The cooldown** (−0.048 when off) is borderline: it might help.

### 6.6 Follow-ups this run suggests (none done here)

- Re-run the harness family (`scripts.refresh_validations --strategies paper_rules_family`) on the
  Mac. The fix log's V3X FAIL and the family's harness-selected variant date from the 2026-11-21
  configuration. That is the only path that can change a recorded verdict, with PBO included.
- In the tool's sensitivity table, the "guard-skipped stop days" column heading is misleading (see
  6.3). A small rename, or an extra `stop_guard_blocked_days` column, would fix it.

## Limitations

- In-sample and post hoc. The thresholds are fixed constants, but the cause taxonomy was written
  knowing that the tail exists.
- Replay fidelity, as in `paper_rules_replay.FIDELITY_NOTES`:
  - GARCH is approximated by EWMA vol;
  - no Kelly and no probe sizing;
  - stops and RISK REDUCE are evaluated on daily closes, not hourly;
  - no dividends are credited;
  - survivorship: the universe is today's names.
- The `live_2026_11_25` row is an approximation. The floor applies only to measured readings (a
  missing reading still sizes 0, because the replay fails closed), and "vetoes off" clears both
  the HMM block and the macro kill switch.
- The `data_quality` cause is a heuristic for a human to check, not a verdict on the vendor's bars.
