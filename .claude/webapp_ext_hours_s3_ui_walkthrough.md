# Webapp: extended-hours sessions, S3 re-base, $1M account (walkthrough)

## What changed

The Pilots PWA now shows the 2026-11-25 paper-trading changes. It only reads data and adds no trading behavior.

### Paper sessions (`pilots/paper_sessions.py`, which stays dependency-light)
- **Orders:** `order_kind` `ext_pre`/`ext_post` maps to pre/post. A NULL `order_kind` means regular only when the order's
  timestamp falls inside regular hours by the offline NYSE clock, with the close exclusive at 16:00 (13:00 on half
  days); the source is then `order_time`. Anything else is null and shows as "unknown".
- **Entries:** the entry snapshot's `key_indicators_json["session"]` decides. If it is missing, the entry order is
  found through the snapshot's `client_order_id` and the order rule above applies. If neither works, the session is null.
- **Exits:** only `exit_context_json["exit_session"]` is used, with no fallback.
- **PR-2 tags:** PR-2 also tags known-regular fills, so a key that is missing means a legacy or unknown row.
- **Quotes:** each number is finite or null, and `fill_side` is "ask", "bid" or null.
- **Lookup failures:** a failed lookup sets `session_error`. A failure never looks like "not recorded" and never
  returns a 500.
- **Performance:**
  - Snapshots and orders are read with one `IN` query per 500 ids, and each JSON blob is parsed once.
  - `paper_entry_snapshots.client_order_id` now has an index, created in the write-mode migration.
  - The portfolio reads `entry_ts` and `entry_snapshot_id` together (`open_position_entry_info_by_strategy`), and the
    position detail enriches only its own symbol.
- **`GET /pilots/paper-broker/session`:**
  - The state is pre, regular, post, closed or unknown, from the offline calendar; there is no FMP call.
  - It returns the live `PAPER_EXT_*` settings and today's main_pipeline `ext_*` entry-decision skips. Each skip
    reason carries two counts, names (distinct symbols) and decisions (rows).
  - The payload is cached for 15 s and the skips for 30 s. The skips query uses a per-miss engine that is disposed
    afterwards.

### UI
- **Paper Broker:**
  - The session indicator polls every 60 s while the tab is visible and refetches when the tab regains focus. Data
    older than 5 minutes shows as Unknown. A failed poll keeps the last state and adds a note.
  - Orders, closed trades and position legs get a Session tag plus an expandable bid/ask quote detail.
  - Reset cash comes from the live `fmp_paper_starting_cash` and is fetched when the modal opens. A failed reset now
    keeps the modal open.
  - Account figures are shown to 2 decimals.
- **Rule Tests:**
  - The re-base banner shows the re-base and start instants and the count of excluded legs. The detail payload
    decides, and the list payload is used only while the detail loads.
  - The control description comes from the arm definitions, never from per-arm outcomes.
  - Close reasons such as `voided_rebase` and `voided_pre_fix_seed` show as words.
  - The detail drops pre-re-base legs before grouping and before `per_arm`.
  - A frozen read whose `start_date`, `arms` or `rebased_at` differ from the registry is unreadable, and so is one whose
    `entry_profiles` differ (through the registry's `freeze_identity`; a file without `entry_profiles` predates the
    key and is not judged on it). This is a content check, not a file mtime check.
  - Shadow legs are read with `RuleShadowStore.read_frame(since=, study_ids=)`: a re-based study's pre-re-base legs
    are filtered in SQL, and the banner's excluded count is one SQL `COUNT`. An older store is read whole, as before.
- **Entry decisions:** `ext_*` skip reasons show as readable labels, with the raw code on hover.
- **Help:** the extended-hours settings, starting cash and sleeve budgets come from live `/thresholds`. The help
  covers the ship-off defaults for the caps, the earnings blackout and the cooldown.
- **Settings:** the Paper Broker settings screen has two new groups, "Extended-hours paper fills" (including the exit limit buffer) and "Sleeve budgets".

## Verification
- Targeted pytest: 912 passed, then 230 passed after the last backend round.
- Vitest: 345 passed.
- `npm run --prefix webapp typecheck`: clean.
- Browser check against a live `uvicorn api.pilots_api:app`:
  - The session indicator works with real values.
  - Regular orders are tagged from the order time.
  - Exits show "unknown" until PR-2 tags them.
  - No React or TypeError errors in the console. The only errors were CORS rejections from the daemon's Control API
    on :8601, because the check ran on a non-standard port.
- `make local-ci`: see the PR.

## Reviews (two per phase, plus api-parity)
- **Screens:**
  - Banner source precedence; the loading state versus "unavailable".
  - A `session_error` path for the quote detail.
  - A failed poll keeps the last state; visibility gating; window text only in pre/post; `clock_source` rendered.
  - Memoized table rows; one shared date formatter.
  - The reset input resets between opens.
- **Backend:**
  - Skips limited to main_pipeline, with distinct-name counts.
  - Content-based frozen-read check.
  - Lab fallback predicate matches the registry's.
  - Exclusive 16:00 close; fallback de-duplicated; engine and Inspector reuse; snapshot index.
- **Whole diff:**
  - Refetch on tab return and the age check.
  - Shared close-reason labels; "legs" wording.
  - Control label from `entry_rules`.
  - Exit buffer in help; cap and blackout defaults in help and on the panel.
  - Reset prefill and the stale error closure; per-symbol enrichment; mock sleeve cash.
- **Handed to the S3 branch:** the frozen report should embed `rebased_at` and the entry profiles. The lead accepted
  this, and the card compares both once they exist.
