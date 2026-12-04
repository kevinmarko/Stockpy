# Batch review 22 fixes: walkthrough

Read `docs/known_issues/batch_review_22_fixes_2026_12.md` for the 14 rows. This walks through
the one design decision.

## The sizing cycle cache (br003)

`sizing_cycle_cache()` lets the strategy and advisory steps read the closed-trades table once
per cycle and compute the aggregate Kelly bootstrap once. "Inside a cycle" was one
process-wide counter. The daemon abandons a step thread when the step times out, and that
thread can keep running; if it is inside its scope, the counter never returns to zero, and
the cache treats every later cycle as the same cycle: the old frame and the old Kelly weight
are served, on the paper path and on the advisory path that sizes the real-money queue.

Why not a ContextVar: the advisory step evaluates symbols in a ThreadPoolExecutor, and pool
threads start with an empty context, so every pool thread would read "not in a cycle" and the
cache would silently stop working.

The epoch: entering any scope increments `_CYCLE_EPOCH`, clears the trades and memo dicts and
installs a fresh compute lock. A reader notes the epoch first; after reading or computing it
stores only if the epoch is unchanged. So:
- a new cycle always starts empty (a leftover's data is gone);
- a leftover finishing late cannot write into the new cycle (epoch moved);
- the leftover's own caller still gets its value (behavior unchanged for it);
- concurrent first misses in one cycle compute once (they share the epoch's lock and re-check);
- a leftover stuck in compute holds only the old lock.
Nested scopes cost one extra read; the warn-once log set keeps its outermost lifetime.

## Verification
- `tests/test_kelly_cycle_cache_epoch_br22.py`: 6 of 10 fail on 1a563c8a, all pass on the fix,
  10 repeated runs stable.
- Agent's four fixes: each new test fails before; 512 targeted tests pass together.
- Full local_ci: see the PR.
