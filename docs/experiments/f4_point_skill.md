# F4: do our price forecasts beat "the price stays flat"?

Status: registered 2026-12-27. Read 2027-01-22. Shared lab rules: [lab_README.md](lab_README.md). Template:
[README.md](README.md).

## Question

Over all stocks together, does any of Stockpy's live price forecasters predict the price 30 trading days ahead with a
smaller error than the naive forecast "the price stays where it is"?

Why now: the live gate (`FORECAST_NAIVE_GATE_*`) asks this per symbol and needs 60 non-overlapping outcomes. At 30 days
that is about 2033. Until then every published forecast is today's price. This study answers it for the pool, from history.

## Evidence source

A replay on stored daily bars, 2015-01 to 2026-12-31, that calls the live engine's own model code
(`forecasting_engine.py`). Nothing is traded and no forecast, gate, setting or trade changes. The live ledger is only a later
sign check (below).

- **Bars:** the FMP daily-bar store (`data/eod_bar_store.py`). The models see dividend-adjusted closes, as live. Each window
  is rescaled so its last close is the as-traded close of that day.
- **Universe:** the lab universe (rule version 1) as of the last session of each December, used for the next year, the
  same rule as F1. The candidate list and exclusion file are pinned once, in F4's own file.
- **Origins:** the first session of 2015, then every 10th session (about 300 days). A name counts on a day only if it is in
  that year's universe, has a bar that day and on every session of the window ahead, and has at least 252 bars in its
  history window.
- **History window:** the last 504 calendar days up to and including the origin (about 347 bars), the live window. No later
  bar is ever read.

## Compared forecasters

| Forecaster | Rule | Role |
|---|---|---|
| naive | the price at the origin | baseline |
| arima | `run_arima_fit`, ARIMA(1,1,1) without drift | candidate |
| holt_winters | `run_holt_winters_fit`, chosen by AICc | candidate |
| monte_carlo_median | price × exp(shrunk drift × h), the live Monte Carlo point | candidate |
| prophet | `run_prophet_forecast`, 30 business days | candidate |
| equal_blend | the mean of the four prices above that survive the guards | candidate |
| constant_drift | price × exp(m × h), with m the average daily price drift of all names' windows, averaged over every origin so far | control, never a candidate |

The live blend weights its models by their record in the live ledger, which does not exist for 2015-2026. Equal weights stand
in for it.

The live guards apply: a forecast more than 4 × σ × √h from the price in log terms is dropped. σ is the standard deviation of
the window's daily log returns. (Live uses the GJR-GARCH sigma and falls back to this one.) **A dropped or failed forecast is
scored as naive**, because that is what gets published.

## Primary metric

The scaled error of a forecast F for name i from origin t is

    e = | ln(F / P_t) − r | / (σ_i × √30)

where r is the log **price** move over the next 30 sessions (dividends taken out) and σ_i is the name's daily volatility
over its own window. For naive, F = P_t. Each origin day gets one number per forecaster: the mean over its names (days with
fewer than 20 names are skipped).

    d_t  = e_model,t − e_naive,t                  negative means the model is better
    gain = −mean(d_t) / mean(e_naive,t)            the share by which the error falls

Dividing by σ stops the most volatile stocks from deciding the result.

## Unit of analysis and inference

One origin day. Averaging over names first puts their shared market move inside one number, so 500 stocks on one day count
once. Thirty-day outcomes made every 10 sessions overlap, and volatility stays high or low for months, so the test treats
60 sessions (6 origins) as dependent: `forecasting/overlap_robust_test.py::har_t_test` (equal-weighted cosine variance, Student
t), one-sided. The five candidates are corrected with Holm at 5%.

## Minimum n, with the power math

About 300 origins, 60 sessions of dependence, gives about 24 degrees of freedom. At the strictest Holm step (1%, one-sided) and
80% power, the mean of d must be about 2.49 + 0.86 = 3.35 of its overlap-robust standard errors. That standard error depends on
how far each model strays from the price, so it is **measured before the read, not guessed**, by the size check below.

**Planned n: every origin from 2015-01 to 2026-12 whose 30-day window ends by 2026-12-31.**

### The size check (before the read; it can block it)

Seeded (20270104), 2,000 draws, on the real saved forecasts and made-up outcomes, so no real forecast is scored against what
really happened:

- **No-skill outcomes.** The outcome is symmetric noise plus half the model's own forecast move. Then the model and naive are
  exactly equally far off on average, which is the edge of "no skill". A noise with no forecast in it would make the
  model clearly worse than naive and the check too easy.
- **Two noises.** Simulated returns (one GARCH market factor and Student-t shocks), and real 10-day price moves whose sign is
  flipped at random for the whole market in stretches of 60 sessions.
- **Bar:** at most 7.5% of draws may pass at 5% and at most 2% at 1%, for every model and both noises. The "bounded no" test
  is checked the same way: when the true gain is 0.5% or more, at most 2% of draws may say it is below 0.5%.
- **If the bar is missed**, the read does not happen until a dated amendment fixes the test.
- **Power.** It also reports the smallest gain the test finds 80% of the time at the 1% step. A model for which that is
  above 0.5%, or is never reached, is reported as **"cannot tell"** if it does not pass, never as "no skill".

The result is written once.

## One fixed-horizon read

2027-01-22 or the first possible day after it, written once to `OUTPUT_DIR/lab_studies/f4_point_skill_replay.json` and
added here as a dated note. It is a week after F1 and F2 so that neither informs the other. The runner has no mode that
scores real forecasts before then.

## Decision rule

**Pass:** a candidate for which all of these hold.

1. Its Holm-adjusted p is at most 0.05.
2. Its gain is at least 0.5% (the live gate's own margin, `FORECAST_NAIVE_GATE_MIN_IMPROVEMENT`).
3. It beats `constant_drift`, one-sided p at most 0.05.
4. It still beats naive, one-sided p at most 0.05, after its average forecast move of the day is subtracted from every name.
5. Its gain is positive in both 2015-2020 and 2021-2026.

Points 3 and 4 are there because today's candidate list holds only survivors, which mostly rose. Any forecaster that leans
upward looks skilled on such a list.

A pass leads to a proposal for the operator's review (use that model at 30 days on pooled evidence). Nothing changes by
itself.

**Bounded no:** no candidate passes, and for all five the 99% one-sided upper bound on the gain is below 0.5%. The gate keeps
publishing flat, and the operator decides whether the models are worth their run time. Nothing is archived because of this
study alone.

## What counts as inconclusive

Everything else. Nothing changes, and these bars are not read a second time for this question.

**Live sign check, whatever the verdict:** once 120 origin days made since 2026-12-21 have a 30-day outcome in the live
ledger (about July or August 2027), compare the sign of each model's live gain with the replay's. A flip is a reason to
look for a bug, not a new verdict.

## Exploratory, never a verdict

The 10-, 60- and 90-day horizons (without Prophet, which live runs only for 30); whether each model ranks names correctly
within a day (mean daily Spearman correlation, with days on which a model says the same about every name left out and
counted); the total-return outcome; gains by dividend group (F2's groups).

## What was already seen before registering

- Live ledger, 10 days: median error 0.0450 for naive and 0.0455 for the best blend. Pooled in October 2026: worse than naive at
  10 days, not significant at 30.
- An earlier 22-symbol test found ARIMA at 1.008 and Holt-Winters at 1.003 times naive's median error at 30 days. The current
  form of those models, and the Monte Carlo drift shrinkage (0.979 there), were chosen on it. Those 22 symbols and years are inside
  this study, so its evidence is not wholly fresh for them.
- The live 30-day forecasts since 2026-12-21, without outcomes: share more than 1% from the price is 9.9% for ARIMA, 6.8% for
  Holt-Winters, 31.5% for the Monte Carlo median and 91.0% for Prophet.

The author expects no skill.

## Known limits

- **Survivorship.** Companies that have since disappeared are under-represented, and a name that stops trading inside a window is
  not scored for it. Points 3 and 4 reduce the effect and cannot remove it.
- Replay forecasts start from that day's close. Live ones can start from an older close than the current price.
- Prophet is refitted at every origin. Live reuses a fit made on the same bar.
- FMP's adjusted history has a few false one-day jumps around spin-offs
  (`docs/known_issues/eod_adjusted_price_jumps_2026_12.md`). They are not corrected.

## Dated notes

- 2026-12-27: registered, before any price was loaded for it and before its code was committed. Design reviewed by an
  independent advisor, who proposed 1% as the smallest useful gain and Prophet as a side test. 0.5% was kept because it is the
  live gate's margin, and Prophet is a main candidate because it is the model that most often disagrees with the price.
- 2026-12-27, amendment 1 (after an independent advisor and two code reviews; **before any price was loaded for this study
  and before its size check ran**). Where it differs from the text above, this note counts.
  - *Dropped forecasts in decision point 4.* The day's average move is taken over the forecasts a model made. A dropped or
    failed one stays equal to naive there too.
  - *Bounded comes before "cannot tell".* A model whose 99% upper bound is below 0.5% is reported as bounded, whatever its
    power. ARIMA and Holt-Winters stay so close to the price that a 0.5% gain may be out of their reach. That is an
    answer, not a lack of data. "Cannot tell" is said only of a model that neither passes nor is bounded. For such a model
    "bounded" follows almost from arithmetic, so its largest reachable gain is reported next to it.
  - *The bounded-no check* runs at a true gain of 0.5%, the hardest case. It cannot be run for a model that cannot reach 0.5%,
    which is reported and does not block the read.
  - *Power* comes from the simulated noise and covers point 1 only (p at 1%). At a true gain of exactly 0.5%, point 2 holds
    about half the time, so a pass is at most about a coin flip there.
  - *Calibration.* The strength that gives a stated gain is set on 20 made-up histories and their 20 mirror images. The
    average gain at "no skill" is then exactly 0. With 40 plain histories it was off by up to 0.4 points on some seeds.
  - *One harder noise, reported and not a bar:* real moves with market-wide sign flips every 120 sessions, twice the
    dependence the test assumes. Neither gated noise can show whether 60 sessions is long enough. On made-up series the test keeps
    its size up to about 120 sessions and passes too often beyond that.
  - *Rounding.* The rescaled closes are rounded to 8 decimals. Without it, a dividend paid after the origin changed the last binary
    digit of old prices, and Prophet's optimizer turned that into forecasts up to 0.9% different. Live does not round, so a
    replayed Prophet forecast can differ from a live one by that much, in no particular direction. A name without an
    as-traded close on an origin day has no forecast that day.
  - *A model that always equals naive* gains exactly 0 and is bounded. It does not block the size check.
  - *Lean and constant drift* are taken over every name with a forecast that day, also those that stop trading later.
  - *Candidate list:* the `price_bars` list, as F1. There is no option for another. **The dated list
    (`lab_dated_candidates.csv`) is not used:** it is valid only from 2016 and would change the sample between the two halves.
  - *Tolerances of the runner.* A name that fails twice is left out, and more than 2% of such names is a broken run. So is a
    model with no output on more than 20% of origins, or fewer than 90% of origin days scored. Names whose dividends FMP
    cannot serve are left out only by hand and are listed in the result.
  - *Code.* The size check stores a fingerprint of the scoring code and the read refuses if it changed. The code that makes the
    forecasts is pinned the same way.
- 2026-12-27, disclosures (nothing changes).
  - *Survivorship is uneven.* 28% of the S&P 500 members of January 2015 are missing from the candidate list, 16% in 2020 and 2%
    in 2026 (`lab_README.md`, 2026-12-24), so the first half is affected more than the second. In a made-up test that
    removed every name after a 75% fall, no-skill trend and reversal forecasts gained at most 0.04 points from it and
    constant drift gained 0.2 points. That points to the upward lean that points 3 and 4 remove, but a toy is not proof.
  - *The models forecast total return and are scored on price.* They see dividend-adjusted closes, so on a dividend payer a
    model that carries drift is a little too high (about 0.2% over 30 days at a 2% yield). The total-return result is exploratory.
  - *0.5% is the gate's number, not its yardstick.* The gate compares the median log error of one symbol. This study compares the mean
    volatility-scaled error of all. A "no" here does not bound the gate's own measure.
  - *Busy markets weigh more,* because each error is divided by the volatility of the past two years. The gain is not that of a
    typical day.
- 2026-12-28, operator decision on a bounded no (before the read; no F4 result had been seen; nothing above is edited
  and no rule, metric, bar or date changes). The bounded-no clause leaves it to the operator whether the models are worth
  their run time. Decided now, before the result: **on a bounded no, every live forecaster keeps running, unchanged,
  until the live sign check above (120 origin days since 2026-12-21 with a 30-day outcome, about July or August 2027),
  and the run-time decision is taken then.** Two reasons. The live naive gate admits a model only after 60
  non-overlapping live outcomes (the threshold the operator chose to keep on 2026-12-20,
  `docs/known_issues/forecast_review_2026_12_fixes.md`), so a stopped model could never earn its way back. And the sign
  check needs the models' live forecasts. `forecast_alignment` keeps its weight: it scores a forecast within 1% of the
  price as 0, and while the gate admits no model every published forecast is flat, so a zero weight would change nothing.
  On a pass or an inconclusive result the rules above apply as written.
