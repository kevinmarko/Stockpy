# Paper fills, the Robinhood order guard and two evidence checks (December 30, 2026 code review)

Found by reading and by small scripts on the real functions. The review sandbox had no SQLAlchemy,
so the store fix was run against a small stand-in session on real SQLite, not the real one: run the
listed tests on the project's own environment before merging.

## 1. Two paper fills at the same moment could lose one trade's cash (`data/paper_account_store.py`)

**Cause.** The fill paths read the account row with `.with_for_update()` and called that "the account
lock". SQLite has no row locks, so SQLAlchemy drops it, and the driver opens a transaction only at the
first write. A Quick Trade (the Pilots API runs inside the daemon) and a pipeline fill could both read
cash 100,000; each then wrote its own fixed new balance and the second replaced the first. Both orders
were booked, and cash stayed wrong for good. Usually the window is milliseconds; it grows to seconds
while another job holds the database's write lock. A position bought twice at once lost shares the same way.

**Fix.** `PaperAccountStore._lock_account` runs a no-op `UPDATE paper_account SET id = id WHERE id = 1`
before it reads the row. That first write takes SQLite's write lock (a row lock on Postgres), so the next
writer waits and then reads the new balance. Every method that moves cash or a position starts with it.
Reads are unchanged: an engine-wide `BEGIN IMMEDIATE` was rejected because every read through a writable
store would then wait for the write lock.

**Not repaired.** A balance already wrong stays wrong: the ledger holds no record that proves which write
was lost.

Tests: `tests/test_paper_account_store_concurrent_fills.py`.

## 2. Quick Trade with an empty size traded one whole share (`pilots/paper_equity_order.py`)

**Cause.** `quantity or 1.0`: a dollar amount of 0 counted as "not given" and fell back to one share. The
ticket showed about $1 on the button while the order bought (or sold) a full share. Negative and missing
sizes did the same. Paper account only.

**Fix.** A size that is not a finite number above zero is refused with a message and nothing is written.
The ticket's button is disabled while the size is empty or zero, and the mock refuses it too. A request that
sends `dollar_amount: 0` together with a quantity is now refused; before, the quantity was used.

Tests: `tests/test_paper_equity_order.py`, `webapp/src/components/EquityOrderTicket.test.tsx`.

## 3. A Quick Trade while the market was shut looked like a live fill (`data/quote_staleness.py`)

Quick Trade uses the looser marking rule on purpose: on a holiday or before the open it fills at the last
session's price. That stays (operator's design). What was missing is that nothing said so. The response now
carries `price_note` and the message and ticket show it: "Filled at the last close, Dec 31, 2026.", or
"Filled at the last trade, ..., 13:00 ET." when the quote is not a closing print. No order is blocked. The
label uses the quote's own time and the clock, so it needs no network and no holiday calendar.

## 4. An approved trade with no broker stayed "executing" (`broker_live_execution_mcp.py`)

`confirm_live_trade` claims the proposal before it asks for a broker. When none was available (going live has
no automated broker) it returned the error but left the proposal "executing" for good. It is now marked
"failed" with the reason. No order was or is placed on that path.

Tests: `tests/test_broker_live_execution_mcp.py`.

## 5. The Robinhood order guard stood down once the unattended cycle was marked finished (`execution/agentic_order_guard.py`)

**Cause.** The guard reads "no running cycle" as "the operator is at the keyboard" and allows every order
tool. The unattended session (`agentic_cycle.launch`) keeps its pre-approved order tools until it exits, so
between its own `finish` or `fail` and that exit (and before `begin`) the guard checked nothing.

**Fix (stricter only).** `launch` sets `STOCKPY_AGENTIC_LAUNCHED=1` for that session. With it set and no
running cycle, every `place_*`, `decline_*`, `cancel_*` and `exercise_*` call is denied
(`launched_session_no_running_cycle`). Attended sessions and all checks during a running cycle are unchanged.
It does nothing when agentic trading is off.

**Limits.** A safety net, not a wall: the session has a shell and could change files. Robinhood's own
approval on the operator's phone stays the real gate. Not verified: that the hook process inherits the
variable on the operator's Mac. To check, start any session with `STOCKPY_AGENTIC_LAUNCHED=1 claude`, ask it to
decline a made-up approval id (nothing real can match it), and look for the reason in `OUTPUT_DIR/agentic/order_guard.jsonl`. If the variable
did not arrive, the guard behaves as before.

Tests: `tests/test_agentic_order_guard.py`, `tests/test_agentic_cycle.py`.

## 6. The calibration-drift check could never warn (`scripts/preflight_check.py`)

**Cause.** Preflight's `calibration_drift` compares the results of trades the operator acted on with the model's.
Three faults, all ending in a clean-looking line:
1. It passed no trade store, so no signal had a result, and an empty stream read "No calibration drift
   detected across 60 tracked signal(s)".
2. It read `output/decision_log.jsonl` under the current folder. The journal is written to `OUTPUT_DIR`; the two
   match only when `.env` sets `OUTPUT_DIR=./output`.
3. The default threshold cannot be reached with fewer than 34 results, even by a perfect step change, yet 8 or
   more counted as "no drift".

**Fix.** The check reads `OUTPUT_DIR/decision_log.jsonl` with a read-only trade store, and says "insufficient
history" with the number of results until there are 40. Two inputs were corrected first: a trade still open is
no longer fed to the detector (the tracking report marks it at the latest close and now flags the row
`trade_open`), and a short trade's return has the right sign. The Calibration screen still shows open trades
marked at the latest close, as designed. The check stays a warning and never blocks. It can now send one
WARNING alert per preflight run while drift is present.

Tests: `tests/test_preflight.py`, `tests/test_evaluation_engine.py`.

## 7. Macro backtests judged pre-2023 credit stress on the wrong scale (`scripts/refresh_validations.py`)

Raw Baa was held against high-yield cut-offs on every date before local high-yield history starts. Baa is now ranked
within its own past, with pre-stated cut-offs, at both replay sites. Backtest evidence only: today's regime reading was
never affected. **The affected validations were not re-run; their recorded results are left as they were and are stale
for this input.** Full reasoning and the re-run command: `docs/signals/macro_regime.md` (2026-12-30) and
`docs/VALIDATION_STRATEGY_FIX_LOG.md`.

Tests: `tests/test_validation_macro_regime.py`, `tests/test_refresh_validations_fred_release_lag.py`.
