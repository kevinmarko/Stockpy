# Paper corporate actions: dividends-calendar negative filter (lab ledger)

## Operator decisions 2026-12-04 (these override the plan text below where they differ)

1. Scope: LAB ledger only (`_DIVIDEND_GATE_LEDGERS = {LEDGER_LAB}`). Main and sleeves are unchanged (so the
   plan's sleeves open question is answered: no).
2. Accepted: on the lab a dividend the calendar misses can be booked up to 5 sessions late (caught by the weekly
   phase-day full check). Nothing is ever booked from a calendar row.
3. Calendar window `[today-8, today]` (calendar days), not 10. Enough because the rule "last full check older
   than `max(window_start, today-7)` forces a full call" keeps every ex-date after the last full check inside the
   window (one day of slack). The rule and the window are kept consistent in code and docstrings.
4. Measured by the lead through the FMP connector (one request, 2026-12-03): ~165 rows, ~37 KB/day, fields symbol,
   date (ex-date), recordDate, paymentDate, declarationDate, adjDividend, dividend, yield, frequency; foreign OTC
   symbols and income ETFs included; DIV/SDIV/SRET ex 2026-12-03 present. Fixtures use this shape (Phase 0 is done).
   Row cap 2,500 (above ~2,000; ~1.9x the ~1,320 rows an 8-day window holds), failing closed into full calls.

Live evidence added to the known-issues entry: the 04:09 ET 2026-12-04 step took 485.58 s of a 1122 s cycle with 565
`/dividends` and 563 `/splits` calls, 22 lab and 4 main dividends booked, 0 failures; the split gate's records were
first seeded that day. Expected effect is an ESTIMATE to be measured (cycle-profile, fmp-usage-measure).

## Original plan (as reviewed)

# Paper corporate actions: a dividends-calendar negative filter cuts per-symbol `/dividends` calls on the LAB ledger

Branch (proposed): `paper-ca-dividend-calendar-gate`. Tier: "Everything else" (execution), so plan review, then a PR.
Base: main at baf7b521. Written read-only. No FMP or network call was made, and no file in the repo was changed.

## 0. Why

Live (lead, read-only, 2026-12-04): the 04:09 ET cycle's `paper_corporate_actions` step took 485.58 s of 1122 s. FMP
ledger 04:09-04:28 ET: `dividends` 565 calls / 801 KB / 563 symbols (caller
`execution.paper_corporate_actions:_default_fetch_dividends`), `splits` 563 / 223 KB, `splits-calendar` 1. Outcome:
lab 22 dividends booked, main 4, 0 splits, 0 failures. That is about 0.43 s per per-symbol call on average (485 s /
1128 calls, DB work included). This is an average, not a measured per-call latency. The split side has been gated since
#1645 (lab only) and starts skipping next session, because the 499 full-check rows were seeded today. Dividends have no gate:
every held lab symbol is fetched once per ET session even though nearly all of them have no new ex-date.

## 1. What the per-symbol dividend path does today (must stay exactly the same when it runs)

`run_paper_corporate_actions` (execution/paper_corporate_actions.py:518):
- `anchors` = `corporate_action_watchlist()` (earliest booked instant per symbol: open positions, closes in the last
  `CA_CLOSED_LOOKBACK_DAYS`=45, open shadow legs). `held` = `corporate_action_ledger_symbols()` (open positions and
  45-day closes, never shadow legs). `checked_divs` = today's `"dividend"` markers.
- `_process_symbol` (:615): splits first. A failed split fetch returns before dividends run, so there is no dividend
  marker and the symbol is retried. Then, for `is_held and not divs_checked`, the code runs `_fetch_dividends_covering`
  (:441: `limit=n`, then `2n`, then the full history; `n = _dividends_rows_needed` = max(6, days/25 + 4)),
  `parse_dividends` (:179: raw `dividend`, `paymentDate`; a non-list is a failure), `_accrue_dividends_for_symbol`
  (:501: anchor < ex-date <= today, not applied yet, then `accrue_dividend`), and then the `"dividend"` marker.
- `accrue_dividend` (data/paper_account_store.py:4950) is exactly-once on the PK (symbol, ex_date, "dividend"),
  computes eligibility from the order history (`_held_at_prior_close`), and stores `pay_date` on each effect row.
- The only reader of the `"dividend"` marker is the runner itself (`git grep corporate_action_checked_symbols`: the other
  readers, `scripts/lab_sleeve_build.py:1464` and `execution/fmp_paper_broker.py:1616`, read `"split"` only). A marker
  written on the calendar path therefore changes no other consumer.
- `FetchMemo` (:222) is shared by main, then sleeves, then lab (pipeline/production_steps.py:5739-5853, in that order).
  It keeps the widest dividends payload per symbol, so lab names that main or sleeves hold cost no extra call today.
  The cut comes from **lab-only names**.

## 2. Decisions

### D1. Scope: lab ledger only (as with the split gate). Main and sleeves are unchanged.
- The lab-only names are the ~450-500 of the 563 calls. Main is ~65 calls, about 28 s/day at the 0.43 s average.
- Main holds the real paper track record. Dividends never enter Kelly (`accrue_dividend` writes no trade), but they do
  move main's cash and equity, and the risk of a missed or late dividend there is not worth about 28 s/day. Main keeps the daily per-symbol check.
- Sleeves: also unchanged in this PR (the lead's amendment for the split gate kept sleeves per-symbol too). This is an open
  operator question (section 9): sleeves don't feed the track record, so extending to them is a one-line change in
  `_DIVIDEND_GATE_LEDGERS` plus a test.
- Implement it as a module constant `_DIVIDEND_GATE_LEDGERS = frozenset({LEDGER_LAB})`, checked against `store.ledger`,
  the explicit signal the split gate already uses (`_build_gate`, :686).
- Residual risk, lab only (section 8): unlike splits, there is no price-evidence backstop for a missed dividend. But a
  dividend the calendar misses is **booked late, not lost**. The weekly full check finds it, `accrue_dividend` computes
  eligibility from the order history (correct even if the position has closed since), and `pay_due_dividends` pays a past
  pay date in the same cycle. The worst case is that lab equity is short one dividend (~0.2-1% of one position) for at most 5 sessions.

### D2. Negative filter only. Nothing is ever booked from a calendar row.
Amounts, pay dates and the raw-`dividend` basis keep coming only from the per-symbol `/dividends` payload through
`parse_dividends`. The calendar can only **skip** a call. Every rule below forces the full per-symbol path. Each is
fail-closed: unknown means a full call, never a skip (CONSTRAINT #4/#6).

For a lab symbol with `is_held`, no `"dividend"` marker today, and its splits done today (unchanged precondition), take the
**full per-symbol check** when ANY of these holds:
1. **Calendar unknown today**: setting off, no provider passed, fetch refused or failed, endpoint latched out of plan,
   15-minute failure memo active, payload not a list, row count >= `_ROW_CAP_SUSPECT` (possibly truncated), or any
   exception building the view. Then no gate is built and every symbol takes today's path.
2. **No dividend full-check record** for the symbol on this ledger. This covers deploy day and names new to the lab.
3. **Anchor moved earlier** than the anchor stored with the last full check.
4. **Stale record**: the last full-check date is before `max(view.window_start, today - 7 days)`, or after today,
   or unparseable. The 7-day bound keeps a missed phase day (daemon down) from stretching the gap to the whole window.
5. **Listed and unbooked**: the calendar has a row for the symbol (canonical match via the shared
   `split_calendar.canonical_symbol`: BRK.B == BRK-B) with `ex_date_start_utc(ex) > anchor`, `ex <= today`, and
   `corporate_action_applied(sym, ex, "dividend")` false. The row's amount is NOT checked: presence alone triggers the
   call (stricter than the split gate's ratio filter, because a zero or blank amount on the calendar is not evidence of no dividend).
6. **A row for the symbol with an unparseable date** triggers that symbol (fail closed). A row with no symbol cannot be
   attributed: it is counted in one WARNING and left to the weekly check (as in `split_calendar.parse_rows`).
7. **Weekly phase day**: ET weekday (0-4) == `_phase_day(sym)` (the existing crc32 % 5 helper, so one rule and one test
   helper). This catches a dividend the calendar never lists, or lists after it leaves the window.
8. **The memo already covers it at no cost**: `FetchMemo` already holds a successful dividends payload for the symbol that
   is complete or at least `_dividends_rows_needed(anchor, today)` rows wide, or a memoised full-history failure. Doing the
   full check costs no call and refreshes the record.
9. **The full-check records cannot be read** (read-only store, missing table, DB error): `{}`, so rule 2 applies to everyone.

Otherwise (**calendar path**): no FMP call. Check `may_persist()`, write the `"dividend"` marker (same meaning as today:
"nothing unbooked is known for this symbol today"), and append the symbol to `report.dividend_calendar_skipped`.
After every **successful** full check: write the marker as today and upsert the dividend full-check record
`(symbol, "dividend", today, anchor)`. A failed full check writes neither, and the symbol is retried next cycle (unchanged).
If a calendar row triggered the call and `/dividends` does not list that ex-date: nothing is booked, the marker and record
are written, the note goes in `report.dividend_calendar_disagreements`, and the WARNING is logged once per process per
(symbol, ex-date) (a new `_WARNED_DIV_DISAGREEMENTS` set, registered in `tests/_process_global_caches.py`). Such a row
triggers again on each later session while it stays in the window. That costs at most `window` extra calls per row and
shows up in the report; there is no fuzzy date matching, because that would be a guess in the risky (skip) direction.

### D3. Payments never depend on a fetch.
`pay_due_dividends(today)` (store :5047) reads stored `paper_corporate_action_effects` rows (`status='accrued'`,
`pay_date <= today`) and moves cash idempotently. It calls no FMP endpoint and runs once per cycle after the symbol loop
(runner :597, and on the `no_open_stock_positions` path :556), whether or not a symbol's dividends were fetched. The gate
sits inside `_process_symbol` and never reaches it. A test pins this (T12).

### D4. The calendar fetch: new `data/dividend_calendar.py`, a copy of the `data/split_calendar.py` pattern
- `fmp_client.dividends_calendar(from_date, to_date)` → `_fmp_get("dividends-calendar", {"from", "to"})`. It goes through
  the one FMP client, so the shared throttle, the plan latch and the `fmp_usage.record` byte metering all apply (caller
  attribution comes free). No second client and no direct HTTP.
- Window `[today - _WINDOW_DAYS, today]`, `_WINDOW_DAYS = 10` (a fixed algorithm constant with a comment: it must exceed
  the 7-day staleness bound in rule 4, which leaves 3 days of slack for a row FMP lists a few days late). No future
  dates are needed, because nothing with ex > today is booked. Confirm the window after the Phase-0 probe (section 3).
- Fetched once per ET date, single-flight (`_LOCK`), 900 s failure memo, out-of-plan short-circuit
  (`is_endpoint_out_of_plan("dividends-calendar")`), memory plus a disk copy at
  `Path(market_data._fund_disk_dir()).parent / "fmp_dividends_calendar.json"` (resolved at call time, so the root
  conftest's `_fund_disk_dir` redirect at conftest.py:1089 covers it), written atomically (temp + `os.replace`), keyed by
  `(et_date, from)`. API: `day_rows(today, *, allow_fetch=True) -> Optional[(window_start, rows)]`, `parse_rows`, `reset_cache`.
- Rows kept: `{"symbol", "date"}` only, plus a per-symbol "bad date" flag for rule 6. `_ROW_CAP_SUSPECT = 4000` (the
  split module's value); at or above it the result is unknown (rule 1), with a WARNING that gives the count.
- Why not generalise `split_calendar.py`: it has two live consumers (the fundamentals price-basis guard and the lab split
  gate) and was just hardened in batch review 20. A parallel module with its own `_STATE` keeps that code untouched. Shared
  pieces that are simply imported: `canonical_symbol`, the disk directory.
- Admission and bulk hours (`data/fmp_usage.py`): `admit` governs bulk bar-history jobs only. A single daily calendar
  request is ordinary metered traffic, like `splits-calendar` (not admitted, never refused for budget). It is not bar
  history, so `data/eod_bar_store.py` and the AST guard don't apply.
- `FetchMemo.dividend_calendar(today)` memoises a `DividendCalendarView(window_start, by_symbol)` for the cycle, and
  `FetchMemo.holds_dividends(symbol, rows_needed)` answers rule 8. The runner gets two new kwargs, `dividend_calendar=None`
  and `memo_holds_dividends=None` (None = today's behaviour, so every existing test is unchanged). The step's
  `_calendar_kwargs` passes them **only** for `_run_lab`.
- Assumed response fields (the endpoint docs are not in the repo, and nothing was fetched): a JSON list of
  `{"symbol", "date" (= ex-date, ISO), "recordDate", "paymentDate", "declarationDate", "dividend", "adjDividend",
  "yield", "frequency"}`, the same names `/dividends` uses (`parse_dividends` already relies on `date`, `dividend`,
  `paymentDate`). The gate reads **only `symbol` and `date`**. Pinned by: (a) `tests/test_dividend_calendar.py` parses a
  fixture with exactly those field names and asserts only symbol/date are kept and that a row with `dividend` 0/None/missing
  is still a listing; (b) a `fmp_client.dividends_calendar` path/params test; (c) a row with symbol and no parseable `date`
  triggers that symbol (rule 6), so a renamed date field fails closed into full calls instead of skipping.

### D5. ITUB fetched 3 times: probably the limit ladder or the memo widening, both by design. No fix in this PR.
The fmp_usage ledger records symbol/from/to/caller, not `limit`, so the three calls can't be told apart offline. Two
mechanisms in the current code each produce up to three calls for one symbol, and neither is a retry loop:
- (a) `_fetch_dividends_covering` (:459): `limit=n` returns a full page that doesn't reach the anchor, then `2n`, then the
  full history. Itaú's ADR pays monthly, with extra JCP and supplementary rows, so its rows are denser than the
  "one per 25 days" in `_dividends_rows_needed`. A page of n rows can stop short of the anchor.
- (b) `FetchMemo.dividends` (:291) widens once per ledger whose anchor is older (main, sleeves and lab each have their own
  anchor for ITUB), so three ledgers with growing widths can make three calls.
The oldest-first and failed-limited branches log a WARNING (:466, :474). The plain "page did not cover" widening logs
nothing. Read-only check for the lead: grep investyo.log for `ITUB` around 04:09 ET on 2026-12-04 and read the lab, main
and sleeves `paper_corporate_actions` rows for ITUB (ex-date density). In this PR: add one INFO line when a page does not
cover the window and is widened (symbol, width, oldest ex-date). That is observability only, with no behaviour change, so the next
occurrence names its cause. The gate already cuts ITUB on the lab ledger to phase days and triggers. A density-aware
`n` is a separate, measured follow-up.

### D6. Setting: yes, one bool, default on.
`PAPER_CA_DIVIDEND_CALENDAR_ENABLED: bool = True` (default-value policy: features ship on; paper only, never real money).
It mirrors `PAPER_CA_SPLIT_CALENDAR_ENABLED`, gives an operator off switch without a deploy, and is a tunable, not a
real-money key, so no `DANGEROUS_KEYS`. Add it to `shared/env_io.py` `ALLOWED_KEYS` with a comment (as #1645 did). Don't
regenerate the census or liveness JSON in the PR (#1645 didn't). Run `tests/test_measure_settings_census.py` and follow its
instructions. PR "Defaults changed": one new setting, True. Lab ledger: the same dividends get booked with fewer calls.
Main and sleeves: no change.

## 3. Phase 0 (before code): one probe, by the lead or the operator, not the implementer's sandbox
Make one `dividends-calendar` request for a 10-day window through the FMP MCP connector (a small lookup, which CLAUDE.md
permits; it's not bar history) or through a metered `_fmp_get` on the Mac. Record: row count, bytes, field names, whether
non-US listings are included, whether a known held lab payer with an ex-date in the window (e.g. one of today's 22 lab
bookings) appears under the same symbol spelling, and whether there's any sign of a row cap or paging. Decision rule: if 10
days come back with >= ~3000 rows or > ~500 KB (roughly the bytes of the lab-only calls it replaces, at ~1.4 KB per call),
shrink `_WINDOW_DAYS` to 8 (still more than 7), and record the trade-off. If the shape differs from D4, update the
assumption and the fixtures before coding. If the probe isn't approved, ship with W=10: the row-cap guard makes an
oversized or truncated answer fail closed to today's calls, and the first-session measurement shows it.

## 4. Expected calls after the change (an ESTIMATE, to be measured)
Basis: ~563 dividend-eligible symbols per first cycle. Main plus sleeves names stay per-symbol (~65 main + sleeves-only;
assume 65-110 total). Lab-only names L ≈ 450-500. Per session on the lab:
- phase-day full checks ≈ L/5 ≈ 90-100;
- triggers (listed, unbooked ex-date in (anchor, today]) ≈ 5-15/day (the lab booked 22 over its first ~3 sessions; each
  row triggers only until it is booked);
- new names with no record ≈ 0-30/day (lab fills); anchors moved earlier: rare;
- memo-free full checks cost no calls.
So `dividends` goes from ~565 to roughly **170-250 calls/day** plus 1 `dividends-calendar` call. Deploy day is unchanged
(no records yet). Skipping starts the next session. Combined with the split gate (est. 150-250 `/splits` calls/day), the step
should go from 1128 calls (485 s) to about 320-500 calls, i.e. roughly 140-215 s at the 0.43 s average. Bytes: −(300-400
calls × ~1.4 KB) + the calendar's size (Phase 0). Measure on the first session after deploy (and on the second, the
first one that can skip) with the `cycle-profile` skill (the step's seconds against the 2026-12-04 04:09 ET baseline) and
the `fmp-usage-measure` skill (`dividends` / `dividends-calendar` calls and bytes, any symbol fetched twice), and record
the measured numbers in the walkthrough and the known-issues entry.

## 5. Code changes (files)
- `data/fmp_client.py`: `dividends_calendar(from_date, to_date)`, with a docstring that gives the assumed shape (marked "not
  probed" unless Phase 0 ran).
- `data/dividend_calendar.py` (new): see D4.
- `data/paper_account_store.py`: generalise the full-check helpers to
  `corporate_action_full_checks(symbols, action_type)` and `mark_corporate_action_full_check(symbol, day, anchor,
  action_type)`. Keep `split_full_checks` / `mark_split_full_check` as thin wrappers (existing tests and callers unchanged).
  No schema change: `paper_corporate_action_full_checks` is already keyed on `(symbol, action_type)`, and its
  across-`reset_account` treatment is unchanged.
- `execution/paper_corporate_actions.py`: `DividendCalendarView`, `_DividendCalendarGate.decide(sym, anchor) ->
  (full: bool, triggers: list[str])`, `_build_dividend_gate` (ledger in `_DIVIDEND_GATE_LEDGERS`, setting on, provider
  given, view known, records read; any exception gives None plus a WARNING), the dividend branch of `_process_symbol`
  (gate decision only after splits are done), the report fields `dividend_calendar_skipped` and
  `dividend_calendar_disagreements`, `FetchMemo.dividend_calendar` / `holds_dividends`, the widening INFO line (D5), and
  a module docstring section.
- `pipeline/production_steps.py`: `_calendar_kwargs` also passes `dividend_calendar` / `memo_holds_dividends`, lab only.
  `_log` adds "N dividend calls skipped by the calendar" to the lab line (keep the existing format otherwise).
  `snapshot_summary` is unchanged (as for the split gate), so `tests/test_state_snapshot_parity.py` is untouched.
- `settings.py`, `shared/env_io.py`: the setting (D6).
- `tests/_process_global_caches.py`: register `data.dividend_calendar._STATE` and
  `execution.paper_corporate_actions._WARNED_DIV_DISAGREEMENTS` (RESETTABLE containers), with reasons.

## 6. Tests (failing-first: each behaviour test must FAIL on origin/main)
`tests/test_paper_corporate_actions.py::TestDividendCalendarGate` (lab store as in `TestSplitCalendarGate`, fake
`fetch_dividends` counting calls, the split side made a no-op with a known split calendar or splits already marked):
- T1 known calendar, no row, record 2 days old, same anchor, not phase day: 0 `/dividends` calls, marker written,
  `dividend_calendar_skipped == [sym]`, no booking.
- T2 the same on the MAIN and SLEEVES ledgers (parametrised): one call each, as today.
- T3 `PAPER_CA_DIVIDEND_CALENDAR_ENABLED=False`: today's path.
- T4 calendar unknown (provider returns None; the view builder raises): every symbol full, and the report equals a no-calendar run.
- T5 no record: full; record written with today and the anchor. T6 anchor earlier than stored: full.
- T7 record 8 days old (inside a 10-day window): full. Record before window_start: full. Record dated after today: full.
- T8 phase day: full.
- T9 a calendar row with ex in (anchor, today], unbooked: one call, booked once. A second cycle the same day: 0 calls. Next day
  (row still in the window, now booked): calendar path, 0 calls, still exactly one `paper_corporate_actions` row (no double booking).
- T10 rows with ex <= anchor, or ex > today: no trigger.
- T11 **calendar misses a dividend**: `/dividends` lists an ex-date the calendar never has. Non-phase days skip (not booked);
  the symbol's phase day's full check books it exactly once; its past pay date is paid that same cycle.
- T12 **payments still paid**: booked on day 1 with pay date day 3. Days 2 and 3 take the calendar path (0 calls). Day 3 pays
  once (cash +amount, effect `paid`); day 4 pays nothing. The `no_open_stock_positions` path still pays.
- T13 disagreement: the row is not in `/dividends`, so nothing is booked, marker and record are written, a report note is
  added, WARNING the first time and DEBUG after; it triggers again the next day.
- T14 BRK.B held, BRK-B calendar row: trigger (one call).
- T15 a row with a symbol and an unparseable date triggers that symbol; a symbol-less row gives no trigger, one WARNING.
- T16 a failed full fetch (raises / non-list): no marker, no record, `fetch_failed["dividend:SYM"]`, and a full call next cycle.
- T17 the memo already holds main's covering payload: the lab full check makes 0 extra calls and writes the record. A narrower
  memo payload counts as not held.
- T18 the split fetch failed for the symbol: no dividend call, no dividend marker, not counted as skipped (unchanged precondition).
- T19 step level: three ledgers, one memo, through `PaperCorporateActionsStep`: the calendar is passed to the lab run only,
  `dividends-calendar` is fetched at most once, and no symbol has more `/dividends` calls than today.
- T20 read-only store or no full-check table: `{}`, so every symbol is full.
`tests/test_dividend_calendar.py` (new): the field-assumption fixture (D4), one fetch per ET day (memory), disk reuse
across a simulated restart the same day and a refetch the next day, single-flight, 900 s failure memo (patch `_monotonic`),
out-of-plan never calls, non-list and row-cap give None, `allow_fetch=False` never calls the vendor and does not wait on a
held lock, the disk path follows the redirected `_fund_disk_dir`, `reset_cache`, and the `fmp_client.dividends_calendar`
path and params.
`tests/test_paper_account_store.py`: generalised full-check records for `"dividend"` (upsert, per-ledger, read-only `{}`, kept
across `reset_account`), and the split wrappers unchanged.
Guards that must stay green: `tests/test_process_global_cache_isolation.py` (new caches registered),
`tests/test_offline_network_guard_pinned.py` (fakes only, no `network` mark), `tests/test_no_missing_call_timeouts.py`
(no new direct HTTP), `tests/test_measure_settings_census.py`, `tests/test_split_calendar.py` and the whole of
`TestSplitCalendarGate` (split gate unchanged), `tests/test_fmp_pr6_dividends_window.py`, `tests/test_paper_sleeves_ledger.py`,
`tests/test_pilots_cycle_steps.py`, `tests/test_cycle_steps_record.py`, `tests/test_pilots_paper_corporate_actions_view.py`,
and `tests/test_claude_artifact_naming.py`.
Gate (runtime tier): the targeted files above plus `make local-ci ARGS="--profile quick"`, run in a cloud session, not on
the 16 GB Mac, with the `local_ci.py` table pasted into the PR.

## 7. Documentation (part of the deliverable)
- Module docstrings: `execution/paper_corporate_actions.py` (a new "Dividend calendar gate (paper-LAB ledger only,
  2026-12-xx)" section; update "When"/"Source"), `data/dividend_calendar.py`, `fmp_client.dividends_calendar`.
- `docs/FMP_INTEGRATION.md`: the endpoint and cache row next to the `splits-calendar` row (~:923), with before/after calls and bytes
  (estimate, then measured).
- `docs/FMP_API_USAGE_GUIDE.md`: the `dividends` row (~:160, "Now" column: lab gated), the `dividends-calendar` row in §5.1
  (~:527, "used since ..."), and a one-line note in §4.4 (~:494).
- `docs/architecture/execution.md` (~:41: a "Lab dividend calendar gate" sentence after the split gate's),
  `docs/architecture/data-layer.md` (the new data module), `docs/architecture/testing.md` (the `test_dividend_calendar.py`
  row; `TestDividendCalendarGate`).
- `docs/known_issues/paper_corporate_actions_2026_11.md`: a dated section, "2026-12-xx: lab dividend calendar gate" (rules,
  residual risk: a dividend listed late and outside the window is booked up to 5 lab sessions late; main and sleeves
  unchanged).
- New `docs/known_issues/paper_corporate_actions_dividend_calls_2026_12.md` (the live evidence from §0, root cause, fix, the
  ITUB analysis, estimate, then measured numbers), with its row added to the **top** of the `docs/known_issues/README.md` table
  (newest first).
- `.claude/paper_ca_dividend_calendar_gate_implementation_plan.md`, `..._task.md`, `..._walkthrough.md` (task-scoped
  names; this file becomes the first).
- CLAUDE.md/AGENTS.md: no change (no rule, command or top-level fact changes).
- Follow-up note only (not in this PR): `data/catalyst_calendar.py:209` also calls per-symbol `/dividends` and could read the
  same day's calendar.

## 8. Residual risk (to state in the PR)
- Lab only: a dividend FMP lists late, after its ex-date has left the 10-day window, or that the calendar never lists
  waits for the symbol's weekly phase day (at most 5 sessions). During that time lab equity is short by that dividend
  (receivable not yet booked). It is then booked exactly once with the correct eligibility and paid at once if its pay date
  has passed. There is no lab price-evidence backstop for dividends (unlike splits).
- A calendar/`/dividends` date mismatch costs up to `window` extra calls per row, which is visible in
  `dividend_calendar_disagreements`.
- Deploy day: no saving (records get seeded).

## 9. Open questions for the operator
1. Scope: lab only (this plan), or the sleeves ledger too? Sleeves don't feed the track record or Kelly. Main stays per-symbol.
2. Do you accept the lab residual risk in section 8 (a late-listed dividend booked up to 5 sessions late)?
3. Phase 0: may the lead make one `dividends-calendar` request (FMP MCP connector or metered `_fmp_get`) to size the window
   before coding? Otherwise ship with W=10 and the fail-closed row cap.
