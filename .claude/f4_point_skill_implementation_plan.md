# Study F4: do our price forecasts beat "the price stays flat"?

## Context
The live forecast gate judges each symbol separately and needs 60 non-overlapping outcomes. At 30 days,
the only horizon the scoring signal reads (`pipeline/production_steps.py:654`), that is about 1,800
trading days, or **roughly 2033**. Until then every published forecast is today's price. This study
answers the question for all symbols together, from 2015-2026 history. It is research only: it changes
no forecast, trade or setting.

**What already exists (reused, not rebuilt).** `scripts/forecast_skill_report.py` already averages symbols by
day and corrects for overlap, but the live ledger has only 34 scored days at 30 days, about one independent
window. The gap is history, not a new statistic.

**What the live forecasts say today** (rows since 2026-12-21, 30 days, ~340 symbols; forecasts only, no
outcomes looked at). The signal ignores any forecast within 1% of the price.

| Model | More than 1% from price | Exactly flat | Average forecast move |
|---|---|---|---|
| ARIMA | 9.9% | 0.5% | +0.01% |
| Holt-Winters | 6.8% | 27.7% | +0.11% |
| Monte Carlo median | 31.5% | 57.2% | +1.27% (nearly all upward) |
| Prophet | **91.0%** | 0.0% | -1.81% |
| Published (gated) forecast | 0% | 100% | 0 |

ARIMA and Holt-Winters are close to "flat" by design, so they can rarely move a score however accurate they
are. Prophet and Monte Carlo are the ones with opinions. Fable suggested Prophet as a side test; this
table is why it is a main test here.

**Honest expectation:** probably no skill. Earlier work on 22 symbols found ARIMA and Holt-Winters at
1.003-1.008x naive's error, and the live 10-day blend was slightly worse than naive (0.0455 vs 0.0450).
Both are disclosed in the registration. A clear "no" is still useful, because it settles where to spend effort.

## The study (fixed in the registration before any score is computed)
- **Evidence:** a replay on the lab's stored daily bars, 2015-01 to 2026-12-31, calling the engine's own model
  functions. The universe is F1's rule: the 500 most-traded names as of each December.
- **Forecast dates:** every 10th session, about 285, each using only bars up to that day, over the live window
  (504 calendar days, about 347 bars).
- **Main tests (5), 30 days:** ARIMA, Holt-Winters, Monte Carlo median, Prophet, and their equal-weight blend.
  Holm correction, one-sided 5% overall. The live blend's weights come from the ledger and cannot be replayed;
  equal weights stand in, and the registration says so.
- **Score:** absolute log error minus naive's, divided by the stock's own recent volatility x sqrt(30), on price
  return (dividends removed), averaged over symbols per date. A dropped or failed forecast counts as naive.
- **Test:** `forecasting/overlap_robust_test.py::har_t_test` with a 60-session dependence length
  (6 steps on this grid). The shorter length passed 19% of no-skill models in an earlier check.
- **Smallest gain worth acting on:** 0.5% lower error, the gate's existing margin. Fable proposed 1%, but
  that implies about 2% explained variance, more than stock-return models usually reach, so it would
  nearly guarantee a fail.
- **Controls a pass must survive:**
  1. It beats a **constant-drift** forecast (the market's average past drift). Today's candidate list contains
     only survivors, which mostly rose, so any upward-leaning model would look skilled.
  2. It still beats naive after its average lean for the day is removed.
  3. The gain has the same sign in 2015-2020 and 2021-2026.
- **Side results, never a verdict:** 10, 60 and 90 days (not Prophet); whether forecasts *rank* stocks correctly
  within a day, which is closer to how a score uses them; total return; results by dividend group.

## What each result leads to
| Result | Meaning | Next step |
|---|---|---|
| **Pass** | p clears Holm, gain >= 0.5%, all three controls hold | A separate proposal for your review: admit that model at 30 days for all symbols on pooled evidence, keeping the per-symbol test only to block names where it is clearly worse |
| **Bounded no** | Even the optimistic end of the range (99%, one-sided, each model) is under 0.5% for all five | The gate keeps publishing flat. You decide whether the models earn their run time. Nothing is archived without your say |
| **Inconclusive** | Anything else | No change, and no second read on the same bars |

Live check either way: once 120 live origin days made since 2026-12-21 have been scored at 30 days (about
July-August 2027), see whether the live gain has the same sign. A flip means look for a bug.

## Build steps
1. **Register:** `docs/experiments/f4_point_skill.md`, on the template in `docs/experiments/README.md`, plus an index
   row and dated note in `lab_README.md` (F3 is already taken there). Committed before any scoring code runs on real prices.
2. **Rules:** new `validation/lab_point_skill.py`, pure functions. Imports `apply_forecast_guards`, `shrink_drift`,
   `run_arima_fit`, `run_holt_winters_fit`, `run_prophet_forecast(persist=False)` and `realized_daily_log_sigma` from
   `forecasting_engine.py`, and `dividend_ratios` / `price_log_return` from `validation/lab_forecast.py`.
3. **Runner:** new `scripts/lab_point_skill_replay.py`, reusing `origin_grid`, `universe_by_year`, `symbol_bars` and
   `positions` from `scripts/lab_forecast_replay.py` (imported, never edited). Modes:
   - `--coverage-only`: names and dates per year.
   - `--forecasts`: saves forecasts, one resumable file per symbol. Computes no errors.
   - `--size-check`: step 4.
   - `--read`: refused before the read date or without a passed size check; writes its result once.

   Its candidate list is its own file, never F1/F2's `f1_f2_candidates.json`. A manifest pins the code commit
   and candidate list, and a mismatch refuses to resume.
4. **Prove the test is honest before the read:** score made-up no-skill forecasts (seeded noise sized like
   each model's real deviations), on simulated returns with a shared market factor and on real returns. At most 7.5% of
   no-skill runs may pass. It also reports the smallest gain the study can detect. If that is above 0.5%
   for a model, a non-pass for that model is reported as "cannot tell", and I bring you that before the read.
5. **Read on Friday 2027-01-22**, a week after F1/F2's read, so the two never compete or influence each other.

**Run time:** about 220 ms per stock and date (ARIMA 36, Holt-Winters 36, Prophet 148, timed on made-up prices),
so about **9 hours on one core**. It runs on your Mac, where the bars are: one low-priority process over two
or three nights after the nightly tests, resumable, with memory checked first. Nothing starts there without asking you.

## Team and reviews
- I build the rules and runner. A Sonnet agent writes the tests and doc updates.
- **Fable** has reviewed the design, and reviews twice more: the registration and code before merge, then
  the size-check result before the read.
- Two independent code reviews, with every real finding fixed, per your standing rule.
- Subagents get the read-deny paths word for word.

## Tests and docs
- `tests/test_lab_point_skill.py`: changing future bars leaves forecasts bit-identical; replay forecasts match
  `generate_forecast` on the same bars; a planted skilled model passes and an upward-leaning one fails the drift
  control; exact ties score 0; dropped forecasts count as naive; NaN never becomes 0.
- `tests/test_lab_point_skill_replay.py`: early read refused, write-once result, resume, manifest mismatch,
  no outcomes in `--forecasts` output, F1/F2 files untouched.
- Docs: `docs/experiments/README.md` and `lab_README.md`, `docs/architecture/testing.md`,
  `docs/architecture/validation-and-signals.md`, `docs/RUNBOOK.md` (how to run it), `docs/FEATURE_TIER_HISTORY.md`, and
  `.claude/f4_point_skill_{implementation_plan,task,walkthrough}.md`. CLAUDE.md needs no change.

## Verification
- Both new test files, `tests/test_lab_forecast.py`, `tests/test_lab_forecast_replay.py`, and
  `make local-ci ARGS="--profile quick"`, pasted into the PR.
- A full dry run on made-up prices, from forecasts to a frozen result.
- `git diff` shows no change to `forecasting_engine.py`, `forecasting/`, `settings.py` or `validation/lab_forecast.py`.
- Draft PR, then I merge it once green and reviewed. The Mac run and the read are separate, later steps.

## Known limits
- Delisted companies are missing (survivorship). The drift control reduces this but cannot remove it.
- Replayed forecasts start at the close; live ones can start from an older close than the current price. That
  flatters ARIMA, Holt-Winters and Prophet slightly.
- Prophet is refitted at every date; live may reuse a saved fit.

## Noticed, outside this plan
F1's replay fits its baseline volatility model on 504 *trading* days, describing that as the live window
(`validation/lab_forecast.py:32`), while the setting says the pipeline reads 504 *calendar* days, about 347 bars
(`settings.py`, `BARS_BACKFILL_DAYS`). If that is a real mismatch, F1 would test a slightly different model
from the live one. I have not confirmed it. Worth checking before F1's read on 2027-01-15.
