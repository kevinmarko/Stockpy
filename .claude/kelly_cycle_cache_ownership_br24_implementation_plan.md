# Plan: Kelly cycle-cache ownership after a step timeout (batch review 24, br002 + br007)

Slug for `.claude/` artifacts: `kelly_cycle_cache_ownership_br24`
Branch: `goteamgo/relaxed-clarke-9qitwe` (the session-mandated branch; CLAUDE.md's lowercase-kebab rule is met in spirit).
Tier: "Everything else" (sizing feeds the real-money advisory queue) -> plan, branch, PR, targeted tests + `--profile quick`.

## Context

`sizing/kelly.py` caches one closed-trades read and one Kelly memo per cycle, served by a single *owning* scope
(`_CYCLE_OWNER`), valid while that token is in `_CYCLE_OPEN`. A step timeout (`PIPELINE_STEP_TIMEOUT_SECONDS`)
cannot stop the worker thread, so its scope never closes. Two defects follow:

* **br002**: the leaked scope is still the owner, so every caller outside a cycle (MCP `get_recommendation`, any
  out-of-cycle advisory sizing) is served the abandoned cycle's frame and memo until another scope opens. With
  `ORCHESTRATOR_INTERVAL_SECONDS=0` that can be never.
* **br007**: a leftover thread entering its scope *after* the live scope took ownership (entry always takes it).
  When the leftover closes first it is the owner with no same-thread enclosing scope, so ownership drops to `None`
  while the live scope is still open: per-symbol full-table re-reads and `warn_once_per_cycle` stops de-duplicating.

## Spec conflict found (needs your OK)

The brief asks for two things that cannot both hold with the existing tests, because the cases have the same *shape*:

| | scope still open | scope that closes | wanted |
|---|---|---|---|
| review 23 br001 (existing test `test_br23_ended_cycle_data_is_not_served_outside_any_scope_under_a_leak`) | leaked L, **older**, other thread | cycle C, newer | ownership -> **None** (L must not serve) |
| br007 (new test) | live T2, **older**, other thread | leftover T1, newer | ownership -> **T2** (T2 must keep caching) |

Older scope on another thread, newer scope closes: identical by order, thread and cache state. "Hand ownership to the
most recent remaining scope" and "never hand it to a scope opened before the closing one" contradict in br007's own
scenario. The only thing that tells a leak from a live scope is the **abandon signal** the runner already raises.

**Recommended resolution:** make that signal reach the cache (br002's `abandon_open_scopes()`), and let handover skip
only scopes it has announced dead. Production then keeps br001's protection: a leak only arises from a timeout, and a
timeout now announces it. The cost is one existing test: its setup models a leak that nobody announced, which can no
longer arise in production. I would add the one line the runner now performs (`kelly.abandon_open_scopes()`) after the
leak is entered, keeping every assertion. **No assertion is removed or weakened.**

If you would rather not touch that test, the alternative is to tag each scope with its cycle's abandon Event at
entry (ContextVar or call-site argument at the three `production_steps.py` sites). It keeps the old test untouched and
also closes the "late entrant leaks again" hole below, but touches more files and fails open (an untagged thread
silently behaves as today). I'd do it as a follow-up, not here.

## Changes

1. `sizing/kelly.py`
   * New `abandon_open_scopes() -> int`. Under `_CYCLE_LOCK`: drop every token from `_CYCLE_OPEN`, set
     `_CYCLE_OWNER = None`, clear `_CYCLE_TRADES/_CYCLE_MEMO/_CYCLE_WARNED`, bump `_CYCLE_EPOCH` and replace
     `_CYCLE_COMPUTE_LOCK` (so a reader in flight under the old epoch cannot plant, and a leftover stuck in a compute
     blocks nobody). Returns how many scopes it dropped. The leftover's later `finally` is safe: `pop(token, None)`.
   * Close path of `sizing_cycle_cache`: when the closing scope was the owner (or nothing is open), clear the data
     caches, then if any scope remains **hand ownership to the most recently opened one (`max(_CYCLE_OPEN)`), on
     any thread, under a fresh epoch** (bump + new compute lock); only with none left, `_CYCLE_OWNER = None` and clear
     the warn set. This generalises today's same-thread-only handover. Scopes dropped by `abandon_open_scopes()` are
     no longer in `_CYCLE_OPEN`, so they can neither own nor inherit.
   * Update the comments above `_CYCLE_OWNER` (they currently state "a scope left open by another thread never becomes
     the owner"; the new rule is "never a scope the runner has abandoned").
2. `pipeline/cycle_abandon.py`: `mark_cycle_abandoned` (first marking only, after `event.set()`) calls a small helper
   that does `sys.modules.get("sizing.kelly")` and, if loaded, `abandon_open_scopes()` inside try/except (debug log on
   failure; CONSTRAINT #6, never crash the cycle). Lookup via `sys.modules` keeps the module a stdlib-only leaf and
   avoids importing pandas/sizing when no scope can exist. Extend the module docstring.
3. Tests, new file `tests/test_kelly_cycle_cache_ownership_br24.py` (local helpers, no cross-test imports):
   * br002: a leaked scope that is the only owner has cached a frame and memo; `mark_cycle_abandoned(stub_ctx, ...)`;
     a read from outside hits the store (fresh data, `reads` increments) and the memo recomputes. Plus direct
     `abandon_open_scopes()` unit test, a "new cycle after abandon caches normally" control, and "the leftover closing
     later does not disturb a live scope's ownership or caches".
   * br007: live scope open, leftover enters later, reads, closes first; the live scope's subsequent reads are served
     from cache (`store.reads` stays at 1). Plus: handover picks the most recently opened of several remaining scopes;
     a read in flight under the leftover's epoch cannot plant into the handed-over epoch; after all scopes close
     nothing is served (`_CYCLE_OWNER is None`, caches empty, `_CYCLE_OPEN == {}`).
   * Order of work: write these first and run them against the **unchanged** `kelly.py` to capture the red result
     (this is the "fail on current main" evidence; no stash, per CLAUDE.md), then implement.
4. Existing test amendment (if approved above): in `tests/test_kelly_cycle_cache_epoch_br22.py`, the br001 test calls
   `kelly.abandon_open_scopes()` once after `_LeakedScope` is entered, with a comment saying why. I will first run it
   unchanged against the new handover rule to show it fails, then amend, so the change is evidenced.
5. Docs (the plan's required documentation step): `docs/known_issues/batch_review_24_fixes_2026_12.md`: rows br002 and
   br007 become Fixed (root cause kept, fix + test names added), the intro sentence ("Five are fixed... two are open")
   becomes seven fixed / none open, the targeted-tests line gets the new file, footer
   `<!-- batch-review: raised=7 fixed=7 open=0 -->`. Check `docs/known_issues/README.md` and
   `docs/architecture/signal-engines.md` for a cycle-cache mention and update only if one describes ownership.
   `CLAUDE.md`/`AGENTS.md`: no rule, command or top-level fact changes, so untouched (mirror test not needed).
   PR artifacts per rule 6: `.claude/kelly_cycle_cache_ownership_br24_{implementation_plan,task,walkthrough}.md`.

## Residuals I will disclose in the doc and PR (not fixed here)

* A leftover that enters its scope **after** the abandon call and then leaks again is not known to the cache and can
  own it (same br002 symptom, double fault). Closed by the entry-time tagging alternative above.
* A cycle ended by asyncio cancellation (not timeout) never calls `mark_cycle_abandoned`; `close_cycle` could call the
  same helper. Left out to keep the change to the stated direction; one line if you want it.
* Late entry by a leftover still clears the live scope's warn-once set once on entry (log noise, one repeat per
  distinct message), unchanged from review 23's rule.

## Verification

1. New tests red on unchanged `kelly.py`, green after (output pasted in the PR).
2. Existing: `tests/test_kelly_cycle_cache_epoch_br22.py`, `test_kelly_warn_once_per_cycle.py`,
   `test_kelly_aggregate_cycle_memo_2026_12.py` (baseline today: 30 passed), plus `test_daemon_step_timeout_abandon.py`,
   `test_cycle_steps_record.py`, `test_advisory_quotes_candidates_only.py`, `test_codebase_review_fixes_2026_11_22.py`.
3. `make local-ci ARGS="--profile quick"`; paste the `local_ci.py` table.
4. Defaults changed: none (no new setting). Draft PR, mirroring the repo template; subscribe to PR activity.
