# Paper corporate actions: ~565 per-symbol `/dividends` calls per cycle on the lab ledger (2026-12)

**Status:** Fixed in code (2026-12-04, branch `paper-ca-dividend-calendar-gate`); the effect is an ESTIMATE until
measured. Severity 4 (performance and FMP budget). No booking logic changed: what runs per symbol is
unchanged, only how often it runs on the lab ledger.

## Live evidence (read-only, lead, 2026-12-04)

The 04:09 ET cycle's `paper_corporate_actions` step took **485.58 s of a 1122 s cycle**. FMP ledger
04:09-04:28 ET: `dividends` 565 calls / 801 KB / 563 symbols (caller
`execution.paper_corporate_actions:_default_fetch_dividends`), `splits` 563 calls / 223 KB, `splits-calendar` 1.
Outcome: 22 lab dividends booked, 4 main, 0 splits, 0 failures. That is about 0.43 s per per-symbol call on
average (485 s over 1,128 calls, database work included): an average, not a measured per-call latency.

## Root cause

The runner fetches `/dividends` once per ET session for every held symbol on every ledger, and the lab ledger
holds ~500 names that are mostly held by no other ledger, so the shared `FetchMemo` saves nothing for them. Nearly
none has a new ex-date. The split side had been gated since #1645 (lab only), but that gate skips only a symbol
with a full-check record, and **the split gate's records were first seeded on 2026-12-04**: that cycle's 563
`/splits` calls were the seeding pass and the gate starts to skip on the next session. Dividends had no gate.

## Fix (lab ledger only)

`data/dividend_calendar.py` fetches `/dividends-calendar` once per ET day for `[today-8, today]` (measured through
the FMP connector on 2026-12-03, one day: ~165 rows, ~37 KB; fields symbol, date, recordDate, paymentDate,
declarationDate, adjDividend, dividend, yield, frequency; foreign OTC symbols and income ETFs included, and DIV,
SDIV and SRET were ex 2026-12-03). The runner uses it as a **negative filter only**; see the dated section in
`paper_corporate_actions_2026_11.md` and the module docstring of `execution/paper_corporate_actions.py` for the rules
(record not older than `max(window start, today-7)`, anchor not earlier, no unbooked listed ex-date, weekly phase
day, free memo coverage; any unknown means a full per-symbol call). The window is 8 days (not the plan's 10) on
purpose: the 7-day staleness rule forces a full call otherwise, so every ex-date after a symbol's last full check is
inside the window, with one day of slack. The row cap is 2,500 (about 1.9x the ~1,320 rows an 8-day window holds at
the measured rate); at or above it the answer is unknown and every symbol is checked as before. Setting
`PAPER_CA_DIVIDEND_CALENDAR_ENABLED` (default on; off restores today's path).
**Defaults changed:** `PAPER_CA_DIVIDEND_CALENDAR_ENABLED` (new, default on; lab-ledger dividend fetches only).
Main and sleeves are unchanged.

Operator decisions 2026-12-04: lab ledger only; a dividend the calendar misses may be booked up to 5 sessions
late (caught by the weekly phase-day full check; booked once with order-history eligibility, paid at once if its
pay date has passed); nothing is ever booked from a calendar row.

## ITUB fetched three times

Probably the limit ladder (`_fetch_dividends_covering`: `limit=n`, `2n`, then the full history; Itau's ADR pays
monthly with extra rows, so a page of `n` can stop short of the anchor) or the memo widening once per ledger with
an older anchor (main, sleeves and lab each have their own). Neither is a retry loop. The ledger records symbol,
from, to and caller but not `limit`, so it cannot be told apart offline. This change adds one INFO line when a page
does not reach the anchor and is widened (symbol, width, oldest ex-date) so the next occurrence names its cause. No
behavior change; a density-aware `n` is a separate, measured follow-up.

## Expected effect (an ESTIMATE, not measured)

Basis: ~563 dividend-eligible symbols on the first cycle; main and sleeves names stay per-symbol (assume 65-110);
lab-only names about 450-500. Per session on the lab: phase-day full checks about L/5 = 90-100, calendar triggers
5-15, new names with no record 0-30, anchors moved earlier rare. So `dividends` goes from ~565 to roughly
**170-250 calls/day** plus one `dividends-calendar` call (~37 KB per day of rows, fetched once for 8 days).
The first session after deploy seeds the records (no saving); the second is the first that can skip. With the split
gate (estimated 150-250 `/splits` calls/day) the step should go from 1,128 calls (485 s) to about 320-500 calls,
roughly 140-215 s at the 0.43 s average.

**To measure** on the first and second session after deploy: the `cycle-profile` skill (the step's seconds against
the 2026-12-04 04:09 ET baseline) and the `fmp-usage-measure` skill (`dividends` / `dividends-calendar` calls and
bytes, any symbol fetched twice). Record the measured numbers here.

## Tests

`tests/test_paper_corporate_actions.py::TestDividendCalendarGate`, `tests/test_dividend_calendar.py`,
`tests/test_paper_account_store.py::TestDividendFullCheckRecords`.

Follow-up (not in this change): `data/catalyst_calendar.py` also calls per-symbol `/dividends` and could read the
same day's calendar.
