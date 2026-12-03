# Paper corporate actions: the split calendar skips redundant per-symbol /splits calls on the LAB ledger

Branch `corporate-actions-split-calendar-gate`. Lead-session reviewed 2026-12-03 (Opus plan + lead amendment).

## Why
Live FMP ledger: per-symbol `/splits` calls from `execution.paper_corporate_actions:_default_fetch_splits`
were 39 on 2026-12-01, 625 on 12-02, 564 on 12-03 (~230-260 KB/day): the paper lab now holds ~500 names.
Since #1643, `data/split_calendar.py` fetches `/splits-calendar` (all symbols, [today-7d, today]) once per ET day
(live 12-03: 1 call, 6,429 B), so most per-symbol calls re-download facts we already hold.

## What the per-symbol path guarantees today (keep it exactly)
`run_paper_corporate_actions` (execution/paper_corporate_actions.py:389) -> `corporate_action_watchlist()` (anchor per
symbol) -> `_process_symbol` (:463): skipped when today's `"split"` marker exists (:424); else full `/splits` history
(`_default_fetch_splits` :189), `parse_splits` (:127; non-list = failure: no marker, dividends held back, retried next
cycle), `_apply_splits_for_symbol` (:352; every split ex <= today and after the anchor, oldest first; exactly-once via the
`apply_split` PK :4732; SPLIT_LIKE_TYPES applied, spin-off flagged), then `mark_corporate_action_checked([sym], today, "split")`
(:482). Readers of the marker: lab marks (scripts/lab_sleeve_build.py, br013), the broker's Yahoo split guard
(execution/fmp_paper_broker.py:1616). `FetchMemo` (:195) shares one fetch per symbol per cycle across main, sleeves and lab
(pipeline/production_steps.py ~5697/5762); markers are per ledger.

## LEAD AMENDMENT (binding): the calendar gate runs ONLY on the lab ledger
Main and sleeves ledgers keep today's daily per-symbol full check, unchanged (they have no price-evidence backstop and main
feeds the paper track record and Kelly). The lab ledger has the br013 backstop (`unrecorded_split_days` turns a missed
split into a mark gap, never a wrong mark). Identify the ledger from the store (`store.ledger` / `paper_lab_ledger.LEDGER`)
or from how the step calls the runner per ledger — pick the explicit one and test it.
Also on the lab ledger: if the cycle's FetchMemo ALREADY holds a `/splits` answer for the symbol (fetched for main or
sleeves earlier this cycle), use it and do the full check (no extra call).

## Design (lab ledger only)
For each lab-watched symbol whose `"split"` marker is missing today, do a FULL CHECK (today's path, unchanged) when ANY:
1. the calendar is unknown today;
2. no full-check record for this symbol on the lab ledger (deploy day, new names);
3. current anchor is earlier than the anchor stored with the last full check;
4. last full-check date F < `split_calendar.window_start(today)`;
5. the calendar has a row for this symbol (canonical match: upper-case; `.`, `/`, space -> `-`; both sides) with ratio != 1,
   ex-date start after the anchor, and `corporate_action_applied(sym, ex, "split")` false (verify that method's real name);
6. weekly phase day: ET weekday (0-4) == `zlib.crc32(canonical_sym.encode()) % 5` (fixed constant 5, commented);
7. the memo already holds this symbol's `/splits` payload this cycle (free).
Otherwise (CALENDAR PATH): no FMP call; write the `"split"` marker; dividends then run exactly as today.
After any successful full check: write the marker as today AND upsert the full-check record (symbol, "split", today, anchor).
NEVER apply a split from a calendar row. If a calendar row triggered a full check and `/splits` does not list it:
WARNING + `report.calendar_disagreements`, nothing applied, marker written (today's meaning).

## Plumbing
- `data/split_calendar.py`: `day_rows(today, *, allow_fetch=True)` -> `Optional[(window_start, rows)]` using the SAME cache
  key/state as `splits_between` (no second fetch, no disk-format change).
- `FetchMemo.split_calendar()` memoised view for the cycle; a way to ask whether the memo already holds a symbol's splits.
- Runner kwarg `split_calendar=None` (None = today's behavior, so existing tests unchanged); the step passes it only for the
  lab ledger call.
- Setting `PAPER_CA_SPLIT_CALENDAR_ENABLED` (new, default True per the default-on policy; False = today's path); add it to
  any settings census/registry tests require (run tests/test_measure_settings_census.py and follow its instructions).
- Store (`data/paper_account_store.py`): table `paper_corporate_action_full_checks` (symbol PK, action_type PK, session_date,
  anchor_utc, checked_at) via the store's `create_all`; `split_full_checks(symbols)` (read-only store or missing table ->
  `{}`, which forces the full path) and `mark_split_full_check(sym, day, anchor)` (refuses when read-only). Keep the rows
  across `reset_account` the same way the checks table is treated (~:2539; verify).

## Tests (TestSplitCalendarGate in tests/test_paper_corporate_actions.py; each new behavior test must FAIL on origin/main)
1 known calendar, no row, F in window, not phase day, lab ledger: 0 /splits calls, marker written, dividends still run.
2 same setup on MAIN ledger (and sleeves): /splits called as today (gate never applies).
3 calendar row for a held lab symbol: one /splits call, split applied once; a second cycle and next day: no call, no re-apply.
4 calendar unknown: per-symbol for every symbol, identical results to no calendar.
5 no full-check record / anchor moved earlier: per-symbol.
6 F before window_start: per-symbol.
7 phase day (pin one symbol's crc32 phase): per-symbol.
8 late listing (ex 10 days ago, never in calendar): calendar path marks; the phase day's /splits applies it exactly once.
9 disagreement: nothing applied, WARNING, marker written, triggers again next day.
10 BRK.B held, BRK-B calendar row: one /splits call.
11 failed full-check fetch: no marker, no record.
12 memo already holds the symbol's /splits (fetched for main this cycle): lab does the full check with no extra call.
13 three ledgers through the step with one memo: at most one /splits call per symbol per cycle.
Plus tests/test_split_calendar.py for `day_rows` (known / unknown / no-fetch), store tests for the new table methods incl.
read-only -> {}. tests/test_paper_sleeves_ledger.py memo test still passes.

## Docs
Module docstrings (paper_corporate_actions "When"/"Source"; split_calendar second consumer); docs/architecture/execution.md
(~:41); docs/FMP_API_USAGE_GUIDE.md (~:161, ~:528); docs/FMP_INTEGRATION.md (before/after calls+bytes);
docs/known_issues/paper_corporate_actions_2026_11.md (dated entry: lab-only gate, residual risk: a split FMP lists >7 days
late waits up to 5 extra lab sessions, covered by the lab marks' price-evidence gap; main/sleeves unchanged);
docs/architecture/testing.md; `.claude/corporate_actions_split_calendar_gate_{implementation_plan,task,walkthrough}.md`.

## Defaults changed
None changed; one new setting `PAPER_CA_SPLIT_CALENDAR_ENABLED=True`. Main and sleeves ledgers: no behavior change.
Lab ledger: same splits applied, fewer calls. Expected FMP: ~450 lab-only names -> ~90 phase calls + first-time names +
triggers, i.e. roughly 150-250 /splits calls/day instead of ~600 (main+sleeves names unchanged). Deploy day unchanged.
