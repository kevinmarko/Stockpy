# A1: does an AI agent pick better than the score?

Status: registered 2026-12-22, before any data. Collecting starts 2027-01-04.
Paper only. Template: [README.md](README.md). Outside `MAX_ACTIVE_STUDIES`
(it uses its own ledger and no main_pipeline entry).

## Question

Given the same buy candidates, cash, limits and exits, does an AI agent that can
search the web choose stocks with a higher net return than taking the highest
scores?

## Evidence source

Two sleeves on the separate agent ledger (`execution/paper_agent_ledger.py`):
`agent/picks` and `agent/twin`, $25,000 each. Runner `execution/agent_paper.py`
(`AgentPaperStep`), launcher `execution/agent_paper_launch.py`, rules
`execution/agent_paper_rules.py`.

Each session the first regular-hours cycle freezes a packet: the pipeline's BUY
and STRONG BUY names with a price and a score, top 40 by score, with fixed
numeric indicators. A timer asks the agent once (two attempts at most). The first
later cycle with a valid answer, before 15:45 ET (12:45 on a half day), fills both
arms.

## Arms

| Arm | Buys | Extra sells | Role |
|-----|------|-------------|------|
| `agent/twin` | highest score first, ties by symbol, until a limit binds | none | control |
| `agent/picks` | up to 3 packet names the agent names, or none | the agent may sell its own holdings | treatment |

The one thing that differs is who chooses. Both arms:

| Rule | Value |
|------|-------|
| Position | $2,400 at entry, fractional, long only, no adds |
| Limits | 10 positions, 3 new per session, 3 per sector (no sector = its own bucket) |
| Shared exits | pipeline exit signal (SELL, TRIM, RISK REDUCE, AVOID), or a stop 2.5 x the entry ATR below entry |
| Re-entry | a name sold today is not bought back today |
| No valid decision that session | no entries in either arm; shared exits still run |
| Model | `opus`, the model that answered is recorded with every decision |

Changing the prompt, the model alias or any rule above ends this study and starts
a new one.

**Keeping the arms comparable.** Both plans are frozen before the first order. One
quote per symbol per cycle prices both arms. A symbol both want is checked for
both before either order goes out, and is skipped in both when it has no usable
quote or a check that is not about one arm's own account refuses it. When a name
held by **either** arm has no usable price (no live quote, or its splits not checked
that day), **neither** arm enters that cycle; both are tried again next cycle. A
planned buy whose pipeline signal has since become an exit signal is skipped in
both arms. The arm that
goes first alternates by date. Cash, risk checks and the volume cap are counted per
arm, so neither arm can use up the other's room.

## Primary metric

d_t = daily net return of `agent/picks` minus daily net return of `agent/twin`,
from the end-of-session marks (`OUTPUT_DIR/agent_paper/marks.jsonl`). Returns
include costs and dividends. Each arm starts at $25,000, recorded in the ledger
when it is seeded; changing `PAPER_AGENT_ARM_CASH` later moves nothing.

**Usable marks.** A mark is usable only when both arms have a NAV. An arm has none
when a name it holds has no quote from that day, or was held overnight and not
checked for splits that day. Neither has one when the arms' cash does not add up to
the ledger's.

**Null days.** With usable marks numbered k = 1, 2, ...,

d_k = NAV_picks(k) / NAV_picks(k-1) - NAV_twin(k) / NAV_twin(k-1)

and NAV(0) is the seeded $25,000. A session with no usable mark gives no
observation. The next d_k covers the whole span since the last usable mark, over
the same dates for both arms, as one observation. It is not divided by the number
of days, and no missing NAV is filled in or estimated. The read reports how many
sessions were null, why, and how many d_k span more than one session.

Exploratory only: turnover, holding period, overlap of the two books, drawdown,
and the result of the agent's own sells.

## Unit of analysis and inference

One d_k (one trading day, unless null days precede it), paired. Moving-block bootstrap of the mean of d_t, 20-day blocks,
10,000 draws, one-sided (`validation/lab_stats.py::moving_block_bootstrap_mean`).

## Minimum n, with the power math

At a one-sided 5% level and 80% power the detectable gap is
(1.645 + 0.842) x TE / sqrt(years), where TE is the yearly standard deviation of
d_t. TE is assumed, not measured; the days are treated as independent.

| Assumed TE | After 252 sessions | After 504 sessions |
|-----------:|-------------------:|-------------------:|
| 6% | 14.9% a year | 10.6% a year |
| 10% | 24.9% a year | 17.6% a year |
| 15% | 37.3% a year | 26.4% a year |

The books hold at most 10 names from the same short list, so 10% is the planning
value. **One year can only detect a very large gap; the likely result is
inconclusive.** The study is worth running for the operating record and to rule
out a large harm or gain, not to measure a small edge.

**Planned n: 252 usable paired returns (d_k).** Null sessions do not count, so each
one moves the read a session later.

## One fixed-horizon read

- Health check after 63 usable marks: operations only (decisions made, missed
  days, rejects, fills, unpriced marks). No arm's value.
- Verdict after 252 usable paired returns: about 2028-01-04, later with null days.

Until then `python -m execution.agent_paper status` shows operations only, the API
refuses `?ledger=agent`, and logs, `fills.json` and `status` name the check that
refused an order without its figures (they would show an arm's equity or loss).
`marks.jsonl` and the ledger do hold the values: do not open them.

## Decision rule

The agent adds value if the mean of d_t is above 0 with one-sided p < 0.05. It
does harm if the mean is below 0 with one-sided p < 0.05. Either way nothing is
adopted automatically: no setting, live order or main_pipeline rule follows from
this study.

## What counts as inconclusive

Anything else, or fewer than 80% of sessions with a valid decision. Then run 252
more sessions unchanged and read once more, stating that it is a second look.

## Limits

- **The model can change.** `opus` is an alias. The provider can point it at a new
  model during the year. The name returned with each answer is stored
  (`model`, `model_source`), so a change is visible but not prevented.
- **Not replayable.** Web results change by the minute, so no decision can be
  reproduced, and there is no backtest. The prompt hash and packet are kept.
- **Both arms start from the pipeline's list.** The study measures choice within
  that list, not stock finding.
- **The agent may sell and the twin may not.** d_t is choice of entries plus the
  agent's sells together.
- **A cycle can be cut between the arms** (a crash, or an abandoned cycle). The
  second arm then fills the same quantity on a later cycle at a later price.
- **Limits of one book bind only that arm.** An arm down more than 2% on the day or
  6% on open positions gets no new entry while the other still can. This is part of
  each arm's result.
- **No regime veto.** Like every paper sleeve, both arms skip the `hmm_regime` and
  `macro_kill_switch` checks, except that nothing is bought while macro data is
  missing. The global kill switch still stops everything.
- **No replacement** when a planned name has no quote: both arms may hold fewer
  names than the limits allow.
- **A name with no ATR** gets no stop, in both arms. The stop is also skipped on a
  day the ledger could not check that name for splits; its
  signal exit waits too (next point). Once splits are checked the stop has no lower limit, so it also fires on a fall
  of more than half.
- **No sale before the split check.** A name held overnight by either arm is not
  sold by either arm, for any reason, until its splits were checked that day: after
  a 10-for-1 split the old share count at the new price would book a false loss of
  about 90%. The sale is deferred with a reason and tried again each cycle. An
  agent's sell is good for its session only and is then reported as expired; an exit
  signal is simply read again the next day. The packet shows no price or return for
  such a holding.
- **A split the ledger refuses to apply** still counts as checked, so that name could
  be sold on its old share count. The ledger refuses one only when a position has no
  entry time or order, or its fills cannot be reconstructed; it logs an error saying
  operator review is needed.
- **One unpriced holding stops both arms' entries.** A halted name held by one arm
  can keep both out for days. That is deliberate: otherwise only the arm holding it
  would be blocked.
- **Marks** use each name's last quote stamped that day, at the first cycle from
  15:45 ET, so the mark time varies with the daemon's schedule. With no cycle
  after 15:45 there is no mark that day.
- **Turning it off stops exits too.** `AGENT_PAPER_ENABLED=False` opens no ledger:
  positions are held without exits or marks until it is turned on again.
- One year, one market regime.

## Isolation

The arms trade only their own ledger. Their trades never reach the main account,
the paper track record, Kelly, `transactions_store` or main_pipeline's risk
context (`tests/test_agent_paper.py`, `tests/test_paper_agent_ledger.py`).

## Dated notes

- 2026-12-22: before any data, after review: the usable-mark and null-day rules,
  the entry hold for both arms, the wait for the split check before any sale, the skip on an exit signal and the frozen starting
  cash were added.
- 2026-12-22: registered. The read script for the verdict is not written yet; it
  must follow this file.
