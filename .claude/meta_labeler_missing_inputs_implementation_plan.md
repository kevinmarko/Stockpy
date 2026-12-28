# Meta-labelers: missing data means "unmeasured", never 0.0

## Context

A meta-labeler estimates how likely its signal's pick is to be right, and that probability scales the
position. When an input is missing, `MetaLabeler._prepare_X` (`ml/meta_labeling.py`) fills it with
0.0. A missing volatility then reads as "this stock does not move", a case training never contains,
so the answer is close to arbitrary. One missing close makes `Vol_50` missing for about 50 sessions.
This breaks CONSTRAINT #4 (never fabricate).

The honest route already exists. A registered labeler that returns NaN makes the composite NaN
(`signals/aggregator.py`, both paths), and `size_position()` then sizes a new entry at 0. The paper
probe also refuses a NaN composite (`execution/paper_probe.py`). The fill hides the gap before any of
that can see it.

**Outcome:** a labeler with a missing input says "unmeasured", so it adds no size. A labeler whose
signal has no view stays out. No live value changes today: no meta-labeler is registered. No retrain,
`ml/registry.yaml` untouched, no new setting.

## Behaviour

| Signal's own score | Labeler's inputs | Today | After |
|---|---|---|---|
| Has a view | All measured | Model's probability | Same |
| Has a view | Any missing | Model run on 0.0 | Unmeasured: new entry sized at 0, with a warning line |
| No view (0 or missing) | Any | Model run anyway; under 0.4 zeroes the stock | Labeler stays out, as if none were registered |

The last row is your decision. It matches training, which skips events where the signal has no view.
Its known cost: a data gap that removes the momentum score itself also removes the labeler's guard
for that stock on that day.

## Changes

1. **`ml/meta_labeling.py`**
   - `predict_proba`: score only rows where every trained feature is present and finite; return NaN for
     the rest. A feature column that is absent makes every row NaN. An untrained model still returns 1.0.
   - `predict_proba_scalar` and `MetaLabelerRegistry.get_proba` pass the NaN through unchanged.
   - `predict` (class labels, no live caller) raises on a missing input, because an int cannot say
     "unmeasured".
   - `fit`: drop rows with a missing feature instead of filling with 0.0, so training and live follow one
     rule. Today's trainer produces no such rows.
2. **`signals/aggregator.py`**, same rule on both paths through one small helper (score is finite and
   not 0):
   - `aggregate()`: query the labeler only when the signal has a view; otherwise take the existing
     "no labeler" branch.
   - `aggregate_vectorized()`: predict only for those rows. The hard gate and the unmeasured mark apply
     only to them, including when inference raises.
3. **RSI gap hidden on the daemon path**
   - `pipeline/production_steps.py::_build_scoring_inputs` fills `RSI_14` with 50. Keep it NaN there. The
     separate `rsi` column that signals score on keeps its fill, so scores do not move.
   - The per-ticker fallback rebuilds `RSI_14` from `rsi`, so `StrategyEngine.build_signal_row` and
     `evaluate_security` take an optional `rsi_14` (default: same as `rsi`). The advisory path already
     passes the gap through.

## Tests (written first, seen failing)

New `tests/test_meta_labeler_missing_inputs.py`, using a really trained labeler:
- one missing feature gives NaN for that row only; an absent column gives NaN for all; complete rows
  match the model's own output exactly
- on the batch, per-ticker and advisory rows: one missing close gives a NaN composite and a final
  weight of 0
- no view: composite 1.0 and other signals' sizing unchanged, even when the model would say under 0.4
- the row-wise and vectorized paths agree on every case, in a mixed universe and when inference raises
- `fit` drops incomplete rows

`tests/test_production_steps_input_coverage.py` asserts the old rule (NaN and 0.0 give the same
composite). I will keep it for scores and actions, and change the composite and sizing expectation for
symbols with gaps. Any other test I have to change will be listed in the PR.

## Not in this change

- **Dropping bars with a missing close before indicators are computed.** It would shorten the blocked
  spell from about 50 sessions, but changes live indicator values for every signal.
- **Weekend-dated live bars, and the backfill trainer's different RSI and GARCH formulas.** Still
  documented, still open.

## Documentation

`docs/architecture/ml-and-reports.md`: rewrite mismatch item (3) and add the table above. Correct the
docstrings and comments that say NaN is filled with 0.0 (`ml/meta_labeling.py`, `ml/meta_bootstrap.py`,
`signals/aggregator.py`, `pipeline/production_steps.py`, `engine/advisory.py`). No CLAUDE.md change.
Artifacts go to `.claude/meta_labeler_missing_inputs_*.md`. Regenerate the settings docs with their
`--write` scripts.

## Verification and delivery

1. New tests red, then green, plus the aggregator, position-sizer, advisory sizing parity, scoring
   parity, meta-labeling, trainer and strategy-engine tests.
2. With no labeler registered, compare old and new output of both aggregator paths on a mixed universe:
   must be identical.
3. Two independent reviews: Sonnet for the general pass, Opus for the sizing and path-parity logic.
   Every finding fixed or shown wrong.
4. `/verify` before the commit, then `make local-ci ARGS="--profile quick"`, results in the PR.
5. Push `goteamgo/vigilant-fermi-dpwyqq` (already on merged main) and open a new PR. I will ask before
   merging.
