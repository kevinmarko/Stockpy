# Auto-add scan candidates to the watchlist

## Context
The daily scan writes `scan_candidates.json`, but only BUY and unscored names join the universe, and the next scan replaces them. Today you added all 25 by hand. You asked for this to be automatic, with a 400 limit that rotates by signal, and removal of names that read SELL for a week.

The daemon will do the write, not the scheduled Claude session: that session runs in a worktree and is blocked from editing the live `watchlist.txt`. Doing it in the daemon also works when the scan runs late.

## Behaviour
**Add**
- Once per new scan file (keyed on `generated_at`, ignored if older than 4 days), append every candidate, whatever its action, under a dated header.
- Deleting a name by hand sticks: the same file is never imported twice.

**Which names can be removed**
- Only names this feature added.
- Never: anything already on the watchlist today (including today's 25 and past scan batches), a name you later list again yourself, held names (main or Agentic account), or any name with an open paper position (main ledger or lab).

**SELL for a week**
- Remove a name that has read SELL on 5 trading days in a row.
- Any measured BUY or HOLD resets the count. A no-data reading neither counts nor resets. Weekends and holidays are skipped.
- A removed name is not re-added for 5 trading days unless a new scan rates it BUY.

**Limit of 400 active names** (listed and not rating-auto-dropped)
- When an import would pass 400, remove removable names in this order: SELL (longest streak first), unscored, HOLD, BUY; oldest first within each. Names from the current scan are never evicted.
- If there still isn't room, add what fits (BUY, then unscored, HOLD, SELL) and send one alert a day.
- Today there are 212 active, all protected, so about 188 slots will rotate.

The existing 5-cycle rating auto-drop is unchanged. A name it drops stops being scored and no longer counts toward 400.

## Changes
1. **New `pilots/discovery_watchlist_sync.py`**: the logic above. State and removal log in `OUTPUT_DIR/discovery_watchlist_state.json`, written atomically. Reads candidates with `pilots.discovery._load_candidates_file` (all actions).
2. **`pilots/watchlist_writer.py`**: reuse `append_symbols` / `remove_symbols`; add an optional header label and make removal an atomic write. Invalid symbols are skipped one by one. If `WATCHLIST` is set, log and do nothing.
3. **`pipeline/production_steps.py` + `main_orchestrator.py`**: `DiscoveryWatchlistStep`, just before `StateSnapshotStep`, so it cannot affect the current cycle's trading. Uses `ctx.recommendations` (no-data = `synthetic_inputs` or NaN RSI). Skips synthetic, abandoned, dry-run and failed-advisory cycles; never raises.
4. **`settings.py`**: `DISCOVERY_AUTO_WATCH_ENABLED=True`, `DISCOVERY_AUTO_WATCH_MAX_ACTIVE=400`, `DISCOVERY_AUTO_WATCH_SELL_DAYS=5`; regenerate the settings census/liveness files.
5. **Docs**: `CLAUDE.md`/`AGENTS.md` (step list, universe bullet), `docs/architecture/execution-boundary.md` §2 (scan names now enter the universe without a per-symbol action), `agentic-discovery` SKILL.md invariant, RUNBOOK note on how to turn it off.
6. **Scheduled task prompt**: drop the stale `main.py` wording and note that the daemon does the adding. It still never edits the watchlist.

## Effect to be aware of
- The universe grows toward 400 active names, so cycles will take longer than today's 12-18 of 60 minutes (rough estimate 25-35).
- New names can be paper-traded and a BUY can reach the Robinhood queue (still review mode and its approval gates). No real-money setting changes.

## Verification
- New `tests/test_discovery_watchlist_sync.py`: import and idempotence, env precedence, SELL streak and reset, protected names, eviction order, cooldown, skip conditions, atomic writes, all on temp paths.
- `tests/test_watchlist_writer.py`, pipeline step-order tests, settings census, `tests/test_agent_docs_sync.py`.
- `make local-ci ARGS="--profile quick"` with the memory guard, when the Mac is idle.
- A run against a copy of the live watchlist and today's candidates file, showing the exact diff.

## Delivery
- Branch `discovery-auto-watch` from `origin/main`, PR with plan/walkthrough under `.claude/discovery_auto_watch_*`.
- Two independent Sonnet reviews (bugs; speed and file safety), fix findings, then merge per repo policy.
- Fast-forward the live checkout and restart the stack when no cycle is running, after 20:00 ET. Then confirm the first cycle's log and state file.
