# Signals sweep leftovers: NaN credibility, duplicate/unknown-cap multifactor rows, raising regime gate (2026-11)

**Status:** Fixed 2026-11-25 (branch `signals-sweep-leftovers`). Latent: no production trigger was
observed for any of the four. Source: `.claude/bug_sweep_signals_2026_11_findings.md` rows P2, P3,
P4, P6 (all S4 "plausible" in the sweep; each reproduced here by a failing regression test).
Follows #1431 (registry per-module isolation) and #1433 (`is_missing_input`).

Regression tests: `tests/test_signals_sweep_leftovers.py` (20 tests: the original 13, of which 10 fail on
`origin/main` @ 13d461e, plus 7 review follow-ups, of which 5 fail on the pre-review head 16e31310).

**Scores on valid inputs are bit-identical.** A 12-name valid-input fixture (every column each
module reads, two macro regimes) scored with `run_pre_compute` + `aggregate_vectorized` + per-row
`aggregate`, and `score_document` over a 648-case valid grid, hash the same on main and on the
branch (sha256 `e8d89f4b…` aggregate output, `0e86cb8f…` multifactor context on its original
keys, `4a81c32a…` credibility).

## P4 — a NaN credibility composite got the MAXIMUM weight

`signals/credibility.py::score_document` clamped with `max(MIN, min(MAX, composite))`. With a NaN
composite that is `MAX` (1.0): a document whose follower count was NaN (`_score_authority` returns
NaN, not the 0.5 it gives `None`) or whose LLM verdict was NaN got full credibility.

**Fix:** finiteness first. A non-finite composite gets the floor weight `_MIN_CREDIBILITY_WEIGHT`
(0.1, no boost) and a WARNING; the NaN sub-score stays in the returned record so the
`sentiment_ingestion_audit` row shows what was unmeasured. Finite composites are unchanged. `-inf`
already landed on the floor; `+inf` (an out-of-range LLM value) now does too.

**Same bug class in `_score_humanity` (review follow-up on #1460):** a NaN posting cadence went
through `max(0.0, 1.0 - nan)` = 0.0, so an unmeasured cadence was scored humanity 0.0 and flagged
`is_bot=True`. A non-finite cadence is now unmeasured, the same neutral 0.7 as `None`. Reachable: a
batch whose every `as_of` is NaT gives `_batch_posts_per_minute` a NaN span (`NaT.total_seconds()`)
and `max(nan, 1.0)` keeps it. A single NaT among real timestamps does not (pandas' max/min skip it).

Reach: gated by `SENTIMENT_INGESTION_ENABLED`; followers come from source JSON (`int` or `None`), so
no NaN follower source is known.

## P2 — a duplicate `Symbol` made multifactor `pre_compute` raise

`signals/multifactor.py::pre_compute` did `bool(is_microcap.loc[ticker])`; with a duplicated symbol
that is a two-row Series and `bool()` raises `ValueError`. Before #1431 that aborted every later
module's `pre_compute` and the StrategyEval step; since #1431 it leaves multifactor out for the
cycle (every name scores nothing from it).

**Fix:** keep one row per `Symbol` before indexing, deterministically: the row with the most
measured inputs (`Market Cap` + the five raw factor columns), the earliest on a tie, so a NaN-filled
duplicate never displaces a complete row (review follow-up on #1460). The dropped symbols are logged
at WARNING. Everyone else scores; the kept rows score exactly as in a universe without the duplicate.

## P3 — an unreported market cap was labelled "microcap"

`is_microcap = market_cap.fillna(0.0) < threshold`: a NaN cap became 0 and the name was reported as
"excluded from multifactor scoring (microcap)". Exclusion was honest; the label was not (a missing
value presented as a measured one, CONSTRAINT #4).

**Fix:** a NaN cap is its own bucket. The entry has `excluded_unknown_market_cap=True`,
`excluded_microcap=False`, NaN factor Z's; the name is still out of the z-scoring population (no
size tilt, peers' z-scores unchanged) and `compute()` returns 0.0 with "DETAIL: Market cap not
reported for <T>: excluded from multifactor scoring." (DETAIL, like the microcap line: a WARNING
line on every no-cap name was advisory noise.) `is_missing_input` flags it, so the IC panel
(#1433) keeps it out as before. A non-numeric cap is coerced to NaN (it used to raise in the
comparison). Real microcaps keep their label.

**Score change on a missing-cap row:** none. Example: `NODATA` (no fundamentals, cap NaN) in
`tests/test_advisory_inputs_multifactor_precompute.py` scored 0.0 as "microcap" before and scores
0.0 as "market cap not reported" now; only the flag and the explanation text change. Scoring such a
name on the non-size factors alone would change its score; that was left as an operator decision,
because an unreported cap is often a tiny name the microcap rule exists to exclude. **Decided
2026-11-26: score it** (see "Operator decisions" below).

## P6 — a raising `is_active_in_regime` crashed aggregation

`SignalAggregator.aggregate()` (and `aggregate_vectorized()`, same pattern) called
`module.is_active_in_regime(context.macro)` unguarded; only `_core_groups_applicable` guarded it.
A gate that raises aborted the ticker's scoring (per-row) or the whole batch (vectorized, then the
caller's per-row fallback hit the same raise).

**Fix:** a shared `_regime_gate` helper. A raising gate leaves the module out, exactly like an
inactive module (no score, no meta-label input, no explanation lines), logs WARNING with the module
name and exception, and adds "`<name>`: regime gate failed (`<ExcType>`); module left out of the
aggregate" to that ticker's warnings. Both paths agree. The coverage floor still counts the module's
core group (unchanged: a broken gate must not drop the floor). In `aggregate_vectorized` a disabled
module's gate is no longer called (as in `aggregate()`); it was gated either way.

Reach: no registered module's gate raises on a `MacroEconomicDTO` today.

## Operator decisions (2026-11-26, branch `signals-sweep-operator-decisions`)

Regression tests: `tests/test_signals_sweep_operator_decisions.py`; plan/walkthrough
`.claude/signals_sweep_operator_decisions_*.md`.

**P3, scoring: a name with no market cap is scored on its other factors.** `MultifactorSignal`
no longer returns the neutral 0.0 for `excluded_unknown_market_cap`. Value / Quality / Low-Vol are
z-scored against the known-cap, non-microcap population's mean/std (the name is not in that
population, so it moves no one's statistics: the 33 known-cap, non-microcap names of the 40-name
fixture hash identically before and after, sha256 `fdb80b7c...`, including two names with a partial
NaN gap), `Size_Z` is NaN (never ranked as a zero cap, even if `log_market_cap` holds a number), and the
composite is the mean over the available factors. The explanation ends "size factor unavailable
(market cap not reported for <T>), composite renormalised over the other factors". Microcaps with a
known cap stay excluded; a no-cap name with no other factor stays NaN -> neutral 0.0. **Paper
scores change for no-cap names:** 6 of the fixture's 6 (all moved off 0.0; the flag
`excluded_unknown_market_cap` still marks them). `is_missing_input` no longer flags them, so the IC
panel and module sleeves will now see their scores. Validation: `signal_replay_balanced_blend` and the
replay panel can change (PIT NaN-cap rows are now scored), `multifactor_lowvol_size` cannot; nothing was
re-run (`docs/signals/multifactor.md`, Backtest Validation).

**P5: the vectorized meta-label hard gate matches `aggregate()`.**
`SignalAggregator.aggregate_vectorized` gated on any active module's clamped
`meta_label_proba < META_LABEL_MIN_CONFIDENCE`, including the 1.0-by-default `SignalOutput`
placeholder of a module with no registered labeler; `aggregate()` gates only registered labelers.
The vectorized gate now looks only at columns of modules with a registered labeler (the geometric
mean still includes every active module, clamped, as in `aggregate()`). Every reachable input gives
the same output (no placeholder other than 1.0 exists today); the regression test uses a 0.05
placeholder, which gated the vectorized path to 0.0 before.

**P8: docstring only.** `signals/sentiment_index.py` said a missing review is "NEVER `w1*news +
w2*0`", but `_score_day` returns `w1 * news`, numerically exactly that. The module docstring now
says so: a missing term is scored as a neutral term, raw methodology weights (0.4 / 0.1) kept, a
one-term day sits on a smaller scale. The math is unchanged and pinned by a test. No other doc
repeated the claim.
