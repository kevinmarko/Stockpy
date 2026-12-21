# Lab sleeves: settle the rebalance in its own cycle, and reuse the cycle's quotes for planning

## Context

The cycle profile (warm weekday cycles, 12-14 to 12-18, live log) showed `LabSleeveStep` is the largest fixable cost:

| Cycle | LabSleeves line |
|---|---|
| 12-17 10:16 | 160 orders; mark 120.4 s, quotes 139.8 s (487 of 489), orders 133.6 s; step 393.9 s |
| 12-17 11:16 | **0 orders**; mark 99.4 s, quotes 131.0 s; step 230.5 s |
| 12-18 10:16 | 52 orders; mark 93.2 s, quotes 126.8 s; step 237.8 s |
| 12-18 11:16 | **0 orders**; mark 93.9 s, quotes 131.1 s; step 225.3 s |

Two causes, both in `execution/lab_sleeves.py::run_lab_sleeves`:

1. **The 11:16 pass is only a check.** A fill day's `status["done"]` is set only when a cycle computes *no* orders (~line 849). So the cycle that places the orders can never close the day. The next cycle repeats the full live mark (~94–99 s) and quote prelude (~131 s) just to find nothing to send.
2. **The 10:16 quote prelude re-asks FMP for prices the mark just fetched.**
   - The mark goes through `PaperAccountStore._resolve_position_prices` → `_fetch_stock_prices` → `CompositeProvider` → `FMPProvider._quote_payload_entry`. That fills `FMPProvider._quote_memo` with raw `/quote` payloads.
   - A minute later, the prelude calls `FMPPaperBroker.get_live_quote_price` → `fmp_client.quote` for each name again, one at a time.
   - The shared FMP throttle allows one request per 0.25 s (≈122 s floor for 487 names). `/batch-quote` is not in the plan. So the only lever is to stop asking twice.
   - Prelude quotes only size the frozen plan's quantities. Every order still fetches its own fresh fill quote (`docs/known_issues/lab_sleeve_fill_day_duration_2026_12.md` §4).

The operator chose both fixes (2026-12-20). Plan quotes may now come from the cycle's own `/quote` answers, up to `CYCLE_QUOTE_REUSE_SECONDS` (480 s) old. Fill prices are unchanged.

## Fix 1: settle in the same cycle (`execution/lab_sleeves.py`)

After a sleeve's order loop (non-preview), check whether the rebalance is already finished:

- **Settle only when all of these hold:**
  - the sleeve had orders;
  - `halted` is false;
  - no order of this sleeve was deferred or skipped;
  - every record's status is `"filled"`;
  - `_may_persist()` is true.
- **Re-read quantities only.** Call `store.open_positions_by_strategy([sid])` (`data/paper_account_store.py:1949`) in `asyncio.to_thread`. It reads the table directly, with no quote fetch and no mark. Build `held_after = {symbol: qty}` from it.
- **Recompute.** Call `post = remaining_orders(plan["target_qty"], held_after, {**plan["prices"], **quotes}, free_cash=free, band_frac=REBALANCE_BAND_FRAC)`. This is the same pure function the next cycle would call; `free` is the running value already updated by the fills.
- **If `post` is empty:**
  - set `status["done"] = True`, `done_at`, `done_reason = "settled_in_cycle"` and `remaining = 0`;
  - set `row["settled_in_cycle"] = True`.
- **Otherwise, or if the re-read raises,** behave as today: no done marker, and the next cycle carries on. A read failure is logged at DEBUG; the cycle never crashes (CONSTRAINT #6).
- **Unchanged:** the cash-limited path (`_cash_limited_remainder`) still applies on the next cycle, and the write-once plan file is untouched.

**Result:** on a normal fill day the next cycle finds `done` and logs "none with work … nothing marked or quoted". Expected saving: the measured 225–230 s at 11:16.

## Fix 2: reuse the cycle's quote answers in the planning prelude

1. **`data/market_data.py`**
   - `FMPProvider.peek_quote_payload(symbol, max_age_s) -> Optional[(payload, fetched_at)]`: reads `_quote_memo` under `_quote_lock`. It never makes a request, never joins a flight, and returns a deep copy.
   - `CompositeProvider.peek_recent_fmp_quote(symbol)` delegates to it only when:
     - FMP is the quote provider that actually serves (respecting the `FMP_QUOTES_ENABLED` gate);
     - `current_quote_reuse_seconds() > 0` (inside a pipeline cycle only);

     using that window as `max_age_s`. Otherwise it returns None.
2. **`execution/fmp_paper_broker.py`**
   - Factor the validation in `get_live_quote_price` (first row, finite positive price, vendor timestamp within `PAPER_FILL_MAX_QUOTE_AGE_SECONDS`) into `_validated_quote_price(resp)`.
   - Add `async get_planning_quote(symbol) -> Tuple[Optional[float], bool]`:
     - first try `get_provider().peek_recent_fmp_quote(symbol)` through the same validator, returning `(price, True)` on a hit;
     - otherwise `(await self.get_live_quote_price(symbol), False)`.
   - `get_live_quote_price` itself and `submit_order` (fills) are unchanged. Fills never read a cache.
3. **`execution/lab_sleeves.py` prelude (~line 629)**
   - Use `broker.get_planning_quote` when the broker has it. Test fakes without it fall back to `get_live_quote_price`, as now.
   - Count reuses: `timings["quotes_reused"]`.
   - Add "(N reused)" to the summary line (~line 401).
   - Record `"quotes_reused": [symbols]` in the new plan dict, so the frozen plan says which sizes came from a reused quote (lab honesty: disclosed, not hidden).
   - Deadline handling, the degraded-book rule and `plan_targets` are unchanged.

**Expected saving:** up to ≈130 s on a fill-day cycle. This is an estimate: it depends on how many target names the mark already priced, and the new `quotes_reused` counter will measure it.

## Files

- `execution/lab_sleeves.py`: fix 1, the prelude change, the counter and the summary line.
- `execution/fmp_paper_broker.py`: `_validated_quote_price`, `get_planning_quote`.
- `data/market_data.py`: `FMPProvider.peek_quote_payload`, `CompositeProvider.peek_recent_fmp_quote`.
- Tests: `tests/test_lab_sleeves.py`, plus the existing FMP paper broker and cycle-quote-reuse test files (located with `git grep` at implementation time).
- Docs:
  - `docs/known_issues/lab_sleeve_fill_day_duration_2026_12.md`: addendum "2026-12-20: the check-only pass and the double quote fetch", with the profile numbers.
  - `docs/architecture/execution.md`: dated sub-bullet under the lab sleeves entry.
  - `docs/experiments/lab_README.md`: dated note. No rule, arm, gate or read date changes. A fill day can be marked done in its own cycle; planning quotes may be the cycle's own `/quote` answer up to 480 s old, and each plan lists which ones; fills unchanged.
  - `docs/RUNBOOK.md`: only if it quotes the LabSleeves summary line.
- No `CLAUDE.md` or `AGENTS.md` edit: no rule changes.
- PR artifacts: `.claude/lab_sleeve_cycle_speed_implementation_plan.md`, `…_task.md`, `…_walkthrough.md`.

## Tests to add

**Fix 1:**
- All orders fill → `done` with `done_reason == "settled_in_cycle"` in the same cycle. A second run of the same day reports "none with work": no mark call and no quote call on the fake broker.
- One order rejected, partially filled, or deferred by the deadline → not done (today's behavior).
- Kill switch halted → not done.
- `open_positions_by_strategy` raises → not done, step completes, no exception.
- Preview → never done.

**Fix 2:**
- Memo holds a fresh usable payload → no `fmp_client.quote` call for that name; `quotes_reused` counts it; the plan's `prices` and `quotes_reused` reflect it.
- Memo entry older than the window, outside a cycle (window 0), FMP quotes gated off, or vendor timestamp older than `PAPER_FILL_MAX_QUOTE_AGE_SECONDS` → fresh fetch.
- `peek_quote_payload` makes no request and never stores anything.
- `submit_order` still calls `fmp_client.quote` (fills never reuse).

Mechanical test writing can go to the `test-writer` subagent on Sonnet (well specified). I write the runtime code myself.

## Verification

1. **Targeted tests:** `pytest tests/test_lab_sleeves.py` plus the broker and market-data quote test files, zero failures.
2. **Quick gate:** `make local-ci ARGS="--profile quick"` (runtime code), with the table pasted into the PR.
3. **Self-review:** re-read the full diff; check the honesty rules (no fabricated price, fail closed) and the performance checklist (`docs/BUG_HUNTING_PROCESS.md` §4.E).
4. **PR:** branch `claude/google-trends-svi-live-drw74r`, restarted from `origin/main` (its last PR merged). The PR says which paper defaults changed: planning quotes may be reused; the done marker is set in-cycle. Merge after the gate per `CLAUDE.md` rule 5.
5. **Deploy** via `deploy-and-verify`, asking first as before. On the next weekday:
   - run `cycle_profile.py` for the 10:16 and 11:16 cycles;
   - expect 11:16 `lab_sleeves` to log "none with work" (≈0 s instead of ≈230 s);
   - expect 10:16's LabSleeves line to show "(N reused)" with lower `quotes_s`;
   - compare against the 12-17 and 12-18 baselines above.
