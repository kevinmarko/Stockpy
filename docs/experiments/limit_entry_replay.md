# Limit-entry replay (pre-read, not a study)

**Status:** tooling built 2026-11-30. Not registered, not a study, no verdict.
It is the gating pre-read the review of the draft limit-price study (draft
"S7", verdict REDESIGN) asked for, and the operator approved: run it on the
stored data before any forward study is written. Per the README rules it never
stands in for a study's read.

Script: `scripts/replay_limit_entries.py`. Tests:
`tests/test_replay_limit_entries.py`. Measurement only: no order, no setting,
no write to any database.

## Question

For main_pipeline's past regular-session BUY decisions, would a buy limit at
`P0 − k × ATR0` (k = 0.25 and 0.75), left for the rest of the decision
session plus the next session and bought at market at expiry, have cost less
per signal than the market order the pipeline sent?

## Method

**Signals.** One past main_pipeline BUY decision per symbol and ET day, with
its decision time and decision-time price `P0`. Four sources are read, each
through a read-only engine (`db_config.create_readonly_db_engine`), and the
report prints a coverage table for every one of them:

| Source | `P0` | Notes |
|---|---|---|
| `entry_decisions` (taken rows) | `fill_price`: the raw quote the market order filled at, before costs | Exact decision time and session. Starts when the entry-decision log shipped. A taken row with no `fill_price` is dropped (`no_decision_price`). |
| `paper_orders` (filled main_pipeline BUYs) | `filled_avg_price` (raw quote, before costs) | The widest history (every paper BUY since paper trading began), but can include adds to an existing position; the first order per symbol and day is kept. Session from `order_kind` (`ext_pre`/`ext_post`), else from the timestamp. |
| `paper_entry_snapshots` (main_pipeline) | `entry_price` | One row per opened position, when the order carried an entry context. |
| `rule_shadow_legs` | coverage only | Copies main_pipeline entries since the first shadow study started, so never wider than `paper_orders`. |

`--source auto` (default) picks the taken source with the most usable
signals (ties go to `entry_decisions`, which records the session and the
decision time exactly). `--source candidates` and the always-reported
candidate section use the `entry_decisions` **skipped** rows (`P0` =
`decision_price`, the dashboard price, which can be the previous close at the
first regular cycle). Candidates are reported separately and never pooled
with the taken signals.

Dropped rows are counted by reason: not a BUY, not filled, no price, an
option contract, before `--since`, session unknown, an extended-session
decision under the default `--sessions regular`, a second decision for the
same symbol and day.

**What coverage to expect on the live machine.** `paper_orders` should be the
widest: it holds every main_pipeline paper BUY since paper trading began (the
README counts 32 closed trades in the first 8 weeks, about 4.4 entries a
week), while `entry_decisions` covers only decisions since the log shipped.
Under the default `--sessions regular`, extended-session entries (since
2026-11-25) drop out. Expect tens of usable signals, not hundreds: wide
intervals. The script reports which source it chose and why; it does not
assume.

**ATR0.** ATR(14), Wilder (the replay's
`validation.paper_rules_replay.compute_atr`, the indicator library
`processing_engine.py` uses), on stored daily bars dated strictly before the
ET decision date. Fewer than 15 such bars: `atr_unmeasurable`, dropped.

**Arms, on the same signals.**

- Control: market at `P0`, paying the cost model's market cost.
- Limit arm k: a buy limit at `P0 − k × ATR0` for each `--k` (default 0.25,
  0.75). A grid (`--grid`, default 0.1, 0.25, 0.5, 0.75, 1.0) is reported in a
  compact table.

**Fill rule (daily bars).**

- The limit lives for the rest of the decision session plus the next
  `--expiry-sessions` sessions (default 1).
- The decision session's own daily low never counts for a regular or post
  decision: it may have printed before the order existed. The store keeps
  no intraday bars (`price_bars` is daily; FMP intraday reads are never
  persisted; the script lists any table named like `intraday` and reads
  none), so the rest of the decision session is not observable and is
  skipped. A pre-market decision's own regular session starts after the
  decision, so its bar counts.
- A session fills when its `Low <= limit`, at `min(limit, Open)`: a gap-down
  open fills at the open.
- **Expiry:** no fill by the end of the last session means a market buy at
  that session's **close**, with the market cost. This models the pipeline
  re-deciding the BUY. (The other choice, the next session's open, adds an
  overnight gap and one more session of exposure; the close was picked so
  every signal's window ends on the same session it was judged on.)

**Primary metric.** Implementation shortfall per signal, in bps of `P0`,
costs included: `(price × (1 + cost_bps / 1e4) / P0 − 1) × 1e4`. Positive
means the arm paid more than `P0`. Per arm: mean, median, a 95% bootstrap CI
resampling whole ET ISO weeks of the decision (`--bootstrap`, default 2,000;
`--seed`), fill rate, mean shortfall on fills and on expiries, the
decomposition `mean = f × mean_filled + (1 − f) × mean_expired`, gap-open
fills, and the paired difference arm − control with its own week-clustered
CI.

**Adverse selection.** For each arm the forward 5- and 20-session returns
(from the last close before the fill window: the decision day's close for a
regular decision) are reported separately for the filled and the unfilled
signals. A limit that fills mostly on signals that then keep falling shows up
as a lower forward return on the filled group.

**Costs** (`execution/cost_model.py::TieredCostModel`, buy side): a market
order pays the half-spread of its liquidity tier plus the 5 bps market
slippage; a limit fill pays fees only (`spread_paid=True`: the limit is the
traded price; buys carry no SEC fee or TAF, and commission is 0, so this is 0
bps). Sensitivity: limit fills also pay the half-spread. The tier comes from
the latest `fundamentals_history.market_cap` dated before the decision; an
unknown cap uses the paper broker's unknown-cap tier (`mid_cap`).

## Biases and limits (printed with every run)

1. **Daily bars cannot order events inside a session.** A next-session fill is
   credited whenever the low touched the limit; whether the touch came before
   or after the high, and whether the price stayed there long enough, is
   unknown. A touch at exactly the limit counts (queue position is not
   modelled), which favours the limit arms slightly.
2. **The rest of the decision session is invisible.** A real limit could
   fill in the hours after the decision; here it can first fill the next
   session. This biases fill rates down and, through the expiries, the limit
   arms' shortfall up.
3. **Adjusted bars, raw `P0`.** Stored bars are dividend-adjusted; `P0` is a
   raw quote. An ex-dividend date after the decision scales the later bars
   down by the dividend yield, so limits look easier to fill and expiry closes
   look cheaper: a bias **for** the limit arms of up to that yield. A split or
   a large offset is caught by the level check (a regular decision's `P0`
   must lie inside its session's stored `[Low, High]` ± 0.5%) and dropped as
   `level_mismatch`, never rescaled.
4. **Survivorship.** Only symbols with stored bars can be replayed. A symbol
   whose bars stop is a reported gap (`no_stored_bars`, `missing_bar`), never
   a zero.
5. **Signal-source coverage.** The decision log starts later than the paper
   ledger; the ledger can include adds; snapshots exist only for orders with
   an entry context. The coverage table shows how many rows each source had
   and why rows were dropped.
6. **Expiry assumes a re-decided BUY.** The real pipeline might no longer
   show a BUY at the expiry close.
7. **Few weeks.** The CI resamples weeks; with few weeks it is wide, and with
   one week there is none (the reason is printed).

## Output

`settings.OUTPUT_DIR/research/limit_entry_replay/limit_entry_replay_<UTC stamp>.md`
and `.json` (the JSON also holds every signal's record). `--json` prints the
JSON instead of the markdown; `--no-write` skips the files.

## How to run

On the machine that holds the live database:

```bash
python scripts/replay_limit_entries.py                 # auto source, k 0.25/0.75, 1 session, offline
python scripts/replay_limit_entries.py --source paper_orders --expiry-sessions 2
python scripts/replay_limit_entries.py --since 2026-10-01 --k 0.25 0.5 --json --no-write
```

`--offline` is the default: a missing bar is reported, never fetched.
`--no-offline` fetches only the bars the store lacks through the composite
provider (FMP first), in memory, and never writes them to the store: it is a
one-shot, so every `--no-offline` run downloads the same bars again (the replay
is a read-only tool; the daemon's own top-up is what fills `price_bars`).

## What would stop a forward study

The review's rule: if the paired difference (arm − control) interval is
inside ±25 bps (0.25 points) for both arms, stop; there is no effect worth a
forward study. That threshold is the review's, applied by the operator when
reading the output; the script prints the numbers and no verdict.
