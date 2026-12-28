# Maths and trading review fixes: walkthrough

One section per PR, newest last.

## PR 1: Kelly sizing with rare losses

**Problem.** The live size is the 5th percentile of 1,000 resamples of closed trades. A resample without a losing
trade scored 0, so a record with one or two losses in 30 got a size of 0 while a worse record got the cap. Three-loss
records were undersized too (0.07 instead of 0.13 in one example).

**Change.** `sizing/kelly.py::_resample_kelly` scores such a resample at Kelly's no-loss limit,
`min(cap, fraction * p)`. `validation/cluster_bootstrap.py::_kelly_from_sums`, a second copy of the same rule, follows.

**Proof.** `tests/test_kelly_rare_losses_2026_12.py`: the size never falls as wins replace losses; records whose
resamples all hold a loss are bit-identical to the old formula; a whole record without a loss still has no Kelly
size; one ruinous loss among small wins still sizes at 0; the report matches production.

**Effect.** Paper and advisory sizes rise only while the Kelly sample holds about three losses or fewer. No default, cap or gate
changed. Study S6 has a dated note, because its arm A logs the live weight.

**Checks.** Lint passed. `make ci`: 29,434 passed, 30 skipped, 0 failed. The quick gate's table is in the PR.

## PR 2: backtest and statistics maths

**Problems.** Backtests charged 11 bps on each side of a trade, about a whole round trip, and ignored the cost model they
were given. The correction for testing many strategies corrected nothing. Seven smaller faults are listed in the
known-issue file, `docs/known_issues/harness_cost_rate_and_family_dsr_2026_12.md`.

**What review changed.** The first version only halved the cost rate. A reviewer measured what the strategies really
trade and found the registered turnover was often far too low (0.06 a day against 0.178 for the blend). The old, too-high rate had
been hiding that. So every adapter now measures its own turnover. Review also found that the new backtest stop could
leave the account short when the exit came on the same bar, and an advisor found the first family correction too strict.

**Proof.** `tests/test_maths_review_{harness_costs,turnover,family_dsr,leakage_edgar,simulation_stress}_2026_12.py`. The
two stop tests fail when the stop is moved back to the fill bar.

**Effect.** No threshold, setting, order or live score changes. Stored verdicts are on the old basis until one full re-run
on the Mac, after PR 5, with a before and after table.

**Checks.** The gate's table is in the PR.

## PR 3: foreign companies, live scores and watch alerts

**Problems.** TSM reports earnings in Taiwan dollars and trades in US dollars. Dividing one by the other made its Graham
value $3,875 against a $348 price. Smaller faults: the staples premium missed one vendor's label, momentum and
volatility were blank for young stocks, and a watch alert was lost when a symbol missed one cycle.

**Change.** `data/per_share_currency.py` compares the reported per-share value with price ÷ ratio. When they agree within
5% nothing changes. When they do not, the price-currency value is used, but only from the live quote price; otherwise
the value is blank.

**What review changed.** The first version could price a foreign name from an old cached profile price, and the study notes
named a module that does not exist and a return that module does not read. Both are fixed.

**Proof.** `tests/test_maths_review_{foreign_currency,live_scores_alerts}_2026_12.py`; US values are byte-identical.

**Effect.** Scores of foreign and young stocks can change from the deploy on. Foreign companies with losses or negative
equity show a blank value. The running studies have dated notes; no arm, metric or read date changes.

**Checks.** The gate's table is in the PR.

## PR 4: numbers shown on screen

**Problems.** "Realized Slippage" compared the entry price with today's price, so a stock that doubled showed -50%. The
report card's Sharpe treated a 10-day hold as one day (10.04 where 3.82 is right). The forecast skill screen looked back
too few days, the HTML report printed missing values as 0.0%, and Options IV Edge used no option data.

**Change.** One formula, `execution/trade_context.py::entry_slippage`, reads the decision price stored at entry. The report
card uses the Paper outcomes panel's formula. Missing values print a dash.

**What review changed.** A stock split while the position is held would have shown about -75% slippage, and a
position with one unmeasured partial close would have shown the result of the other parts. Both are fixed.

**Proof.** `tests/test_maths_review_{slippage,displayed_numbers}_2026_12.py`, two web tests, and a browser check: a trade
shows "+2.00%", an unmeasured one shows a dash, no console errors.

**Effect.** Display only.

**Checks.** The gate's table is in the PR.

## PR 5: pairs trading and model training

**Problems.** The pairs hedge ratio followed prices so closely that it erased the gap it should measure. The rolling
check then passed on 96% of days for unrelated stocks. Screening many pairs had no correction for luck. The quality score
used in training was not the one used live, and short trades were trained with a long trade's profit and stop levels.

**Change.** `pairs/kalman_hedge.py` is a regression on log prices with a fixed forgetting factor of 0.998 a day, chosen
before looking at any return. `pairs/cointegration.py` uses Engle-Granger critical values and a false-discovery
correction. `numeric_utils.py::mean_of_available` is the one quality formula for live and stored data.
`scripts/train_meta_labelers.py` mirrors the levels for shorts.

| Simulated pairs, true half-life 10 days | Before | After |
|---|---|---|
| Match with the true gap | 0.18 | 0.97 |
| Half-life found | 0.2 days | 9.5 days |
| Check passes on unrelated pairs | 96% | 5% |

**What review changed.** EDGAR rows had no gross margin, so their score still differed from live. A missing reading no
longer lets a position return without passing the entry gate. The label said "ENTER" exactly when the strategy had refused
to enter. Costs are now charged on both legs' measured turnover. Unrelated stocks could
still be called tradeable from their half-life alone; the cointegration check must now pass too.

**Proof.** `tests/test_maths_review_{pairs,training}_2026_12.py`; 10 deliberate breaks each failed a test.

**Effect.** No live or paper score, order or size changes. Models change only at the next retraining. Pairs need about two
years of history, slow pairs rarely trade, and empty scans are more common.

**Checks.** The gate's table is in the PR.
