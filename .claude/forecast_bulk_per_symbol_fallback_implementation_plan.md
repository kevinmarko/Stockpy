# Plan: forecast-ledger bulk path falls back per symbol (br007) + measure its memory (br008)

Branch: `goteamgo/zen-dijkstra-chtzun` (the session-mandated branch; CLAUDE.md's kebab-case name is superseded by that
rule). Tier: runtime ("everything else") -> plan, PR, targeted tests + `scripts/local_ci.py --profile quick`.
Defaults changed: none. Artifacts: `.claude/forecast_bulk_per_symbol_fallback_{implementation_plan,task,walkthrough}.md`.
Subagents: none needed (two files, fully specified). If I used one it would be Sonnet.

## Context

PR #1656 made the forecast-ledger prefetch ~5x faster by scoring every symbol in ONE DataFrame instead of one frame
per symbol. Its fast path is deliberately conservative: when it cannot *prove* it reproduces the old scalar code
exactly, it declines. Two review findings (batch review 22) are about the cost of that conservatism:

- **br007:** `_skill_stats_from_columns` raises `_FastPathUnavailable` when a price ratio is not a finite positive
  float. `_naive_gate_bulk` turns that into `return None`, and `naive_gate_stats_many` then reruns the old
  per-symbol loop for **all ~260 symbols** (~25 s/cycle) because of one bad row on one symbol. Output is correct,
  just slow.
- **br008:** the bulk paths build whole-universe frames; peak memory is unmeasured.

## Findings from the audit (so the plan targets the right thing)

| Path | Frame-wide decline triggers | br007-style cliff? |
|------|-----------------------------|--------------------|
| `_naive_gate_bulk` (gate) | **degenerate price ratio** (per symbol, per horizon); non-ISO `day` text; non-float64 price columns | **Yes, the ratio one. Fix.** |
| `get_skill_weights_many` -> `skill_model_stats_from_rows` -> `_skill_model_stats_fast` | NaN symbol/model; non-ISO `day` text anywhere; any exception | **No ratio math, so no ratio trigger.** Its declines are shape-based and fall to a *single-frame* groupby loop (about the pre-#1656 cost of that horizon, not a per-symbol rebuild) |
| `mc_band_calibration_many` | non-ISO day text only changes how n_eff is counted | No |

The shape-based declines cannot be hit by the tracker's own writers: `forecast_day` is always
`eastern_trading_day(...)`, i.e. `YYYY-MM-DD`; `actual_price IS NOT NULL` is in the SQL. They need a hand-edited or
imported ledger. **My call:** do not narrow those (more surface, no reachable trigger); document them as the
remaining frame-wide declines and put the measured cost in the doc so you can overrule me.

## Why a per-symbol rescue is sound (the key idea)

Every key and join in the bulk gate includes `symbol` (collapse key, `models.merge(naive, on=[symbol, day])`), so
rows of different symbols never interact. Symbol S's result therefore depends only on S's rows, and can be computed
by *either* path with the same answer. That is what lets us rescue just S.

What the old per-symbol code does with a degenerate ratio, checked empirically (it is the oracle we must match):

- ratio **overflows** (`1e308/1e-300`) -> `inf`, `math.log(inf)=inf`: a normal result; that row is an `inf` per-row
  error (a loss). *Correction found while testing: the plan first said the median becomes `inf`; it does not unless
  most pairs overflow.*
- ratio **underflows to 0.0** -> `math.log(0.0)` raises `ValueError` -> that symbol gets the **error shape for all
  horizons** (even horizons that scored fine).

Rerunning the *old code itself* for S reproduces both exactly, including the all-horizons error shape. That is
why we reuse the old body instead of patching the fast path to guess.

## Change 1: br007 (`forecasting/forecast_tracker.py`)

1. **Extract** the per-symbol loop body of `naive_gate_stats_many` verbatim into module-level
   `_naive_gate_one_symbol(srows, horizons, since_by_h, cutoff, min_price, blank) -> dict` (DataFrame from tuples,
   `_latest_row_per_day`, per-horizon `BDay` cut, `compute_skill_vs_naive`). May raise; callers wrap it.
   `naive_gate_stats_many`'s fallback loop calls it (behaviour unchanged for frame-wide declines).
2. **`_naive_gate_bulk`**: on `_FastPathUnavailable` for symbol S, record S in an ordered `rescue` list, skip S in
   later groups/horizons (no stale partial results), keep going for everyone else. After the horizon loops, group
   the original `rows` tuples for the rescued symbols only (one pass, not per symbol), run
   `_naive_gate_one_symbol` for each inside `try/except` (failure -> `blank("error")` + `log_failure`, same as the
   old loop) and overwrite `out[S]`. One WARNING line names the rescued symbols (capped list).
   Signature/return stays `Optional[dict]` (`None` only for the frame-wide shape declines), so
   `naive_gate_stats_many` and the existing #1656 tests need no change.
3. **`get_skill_weights_many`: no code change** (audit above). Pinned by a test instead.

CONSTRAINT #4/#6 check: no value is invented (rescue = the old code); a symbol whose scoring raises still gets the
honest error shape; nothing new can crash the cycle (rescue wrapped, outer try/except around the bulk call kept).

## Change 2: br008, measure first, reduce only if large

**Probe**: `.claude/forecast_bulk_per_symbol_fallback_memory_probe.py` (seeded generator + measurer; re-runnable,
cloud container only, never the Mac).
- Ledger: live-like, 2.56M rows total / ~1.23M completed / 1,094 symbols (260 "tracked" with ~150 days of history,
  the rest short; 7 models x 4 horizons; pending rows fill the table to size). Realistic ISO timestamps/day text.
- Per phase (gate, band calibration, skill weights h=10/30/60/90, and the six calls back to back = what
  `prefetch_ledger` does in phase B), each in a **fresh subprocess**: peak RSS delta over the post-import baseline,
  using `VmHWM` reset via `/proc/self/clear_refs` (verified writable here; sampler fallback), plus rows fetched and
  wall time. Run **new bulk path vs old per-symbol path** (force old via the existing fallbacks) so the number is the
  *added* memory, not memory the old path also paid (the fetched `rows` list is shared).
- Also bracket the worst case: all 1,094 symbols read, to answer "the window is a fraction".
- Confirms the four skill-weight horizons don't stack (frame freed between calls): peak of 4 calls ~ max, not sum.

**Decision rule, fixed now (not after seeing the number):** reduce only if the bulk path adds **>= 300 MB** over the
old path at the 260-symbol read, or **>= 1 GB** at the all-symbols bound. Otherwise record the figures and stop.

**If reduction is warranted**, in order of safety, re-measuring after each, results bit-identical (parity tests):
`del df0`/intermediates as soon as consumed and per horizon; subset columns before the collapse; the
`_latest_row_per_day` `copy()+sort_values()+drop_duplicates()` triple copy; categoricals for the string keys last.

## Tests (extend `tests/test_forecast_tracker_prefetch_speed_2026_12.py`, which already holds the old-path oracle)

New `TestPerSymbolFallback`, each asserting `repr`-identical output vs the oracle `_old_gate`:
1. One overflow-ratio symbol among normal ones: output identical to oracle; `_naive_gate_one_symbol` called for
   exactly `["A03"]` (spy); bulk returned non-`None`; all *other* symbols identical to the unmutated reference run.
2. One underflow-ratio symbol: `A03` is the error shape for **all** horizons, equal to oracle; others unchanged.
3. Two offenders (overflow + underflow): exactly those two rescued, results equal oracle.
4. Offender degenerate only at a *late* horizon (earlier horizons already scored in bulk): rescue overwrites, no
   stale partial result.
5. Rescue itself raising -> that symbol is `error`, the rest unaffected (CONSTRAINT #6).
6. Skill weights with `inf`/`NaN` squared errors on one symbol: equals oracle and `_skill_model_stats_fast` does
   **not** decline (pins "no ratio cliff there").
Regression pin is on *call counts* (k symbols rescued, not N), not wall time (flaky). Existing
`test_fast_path_is_taken_and_fallback_equals_it`, the non-ISO fallback test and the lookahead perturbation test
stay as they are (no indicator math changes).

## Documentation (part of the deliverable)

- `docs/known_issues/forecast_ledger_prefetch_slow_2026_12.md`: add "Follow-up" section: per-symbol rescue, what
  the old code does on overflow vs underflow, the audit table, the memory numbers + decision rule + outcome, the
  remaining frame-wide declines and their measured cost.
- `docs/known_issues/batch_review_22_fixes_2026_12.md`: br007/br008 rows -> fixed (dated note, not a rewrite); footer
  `fixed=7 open=3` -> `fixed=9 open=1` (the PWA Testing-health strip reads it; `tests/test_pilots_testing_health.py`).
- Not touched: `CLAUDE.md`/`AGENTS.md` (no rule, command or top-level fact changes), `docs/architecture/*` (these
  helpers are not described there).
- PR artifacts in `.claude/`: implementation plan (this file), task tracker, walkthrough, probe script.

## Verification (run and pasted into the PR, not assumed)

1. `pytest tests/test_forecast_tracker_prefetch_speed_2026_12.py tests/test_forecasting_step_ledger_phases.py`
   plus the `test_forecast_tracker*` family, `tests/test_pilots_testing_health.py` (footer edit),
   `tests/test_claude_artifact_naming.py`: zero failures. New tests are written first and must **fail on the
   unmodified code** (shown in the PR), then pass after the change. No `git stash` (repo rule): order the work as
   test commit, then fix commit.
2. `make local-ci ARGS="--profile quick"` in the cloud container; paste the `local_ci.py` table. If a step
   cannot run here (e.g. webapp deps), say so rather than skip silently.
3. Probe numbers before/after, in the doc. The rescue's speed claim is shown with a before/after timing of the
   gate on the probe ledger with one degenerate symbol (old behaviour ~whole-universe fallback vs now ~bulk time).

## PR

Draft PR (session rule) with the gate output pasted and "Defaults changed: none". CLAUDE.md step 5 would let me
merge after green; the session rule says draft, so I will leave it for your word and subscribe to PR activity.

## Calls I'm making that you may overrule

1. Skill-weights granularity left alone (no reachable trigger); documented with its cost.
2. Memory threshold 300 MB / 1 GB set before measuring.
3. Probe lives in `.claude/` (prefixed), not `scripts/`, to avoid the scripts census/bootstrap rules.
4. Draft PR, not self-merge.
