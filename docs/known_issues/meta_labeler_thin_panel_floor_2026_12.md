# Meta-labeler training accepted a thin price panel (br004, 2026-12-03)

**Status: fixed in code (2026-12-03), training-only refusal.** Found by post-merge batch review 18
(finding br004 / r18a-03). Operator decision 2026-12-03 (below).

## Symptom
`scripts/train_meta_labelers.py::_build_price_panel` drops every symbol with no bars or fewer than
200 bars (right: a live run never substitutes synthetic data, sw198) but only logged a warning.
`train_signal` then needed just 30 events, so a panel of 3 surviving names out of 25 could save a
pickle and write a registry row that looked like a normal run. `cross_sectional_momentum`'s target
is a rank across the surviving names, so on a handful of names it was a different object from the
production signal it claims to gate.

## Cause
No check of how many names survived. The pickle was saved before CPCV and before the registry
write, so even a later refusal left a new file behind.

## Runtime consequence (why it mattered)
None today: every meta-labeler registry row is `deployable: false`, so the aggregator uses the
neutral 1.0 probability. The risk was the day a thin model cleared DSR > 0.95 and PBO < 0.5 by luck:
`bootstrap_meta_registry` would register it and it would then zero or dampen NEW paper entries.
Nothing in `_is_deployable` looks at coverage.

## Fix
`train_signal` calls `_panel_refusal_reason` right after the panel is built, before the primary
series, fit, `labeler.save`, CPCV or `_update_registry_row`:

- `MIN_PANEL_COVERAGE = 0.80`: refuse when `surviving / requested` is below it (the requested
  universe is de-duplicated; an empty request also refuses). Same number as
  `settings.DATA_FETCH_PARTIAL_MIN_COVERAGE` but a module constant, not coupled to it.
- `MIN_CROSS_SECTIONAL_NAMES = 8`: signals in `_CROSS_SECTIONAL_SIGNAL_IDS` (today only
  `cross_sectional_momentum`, the one whose target ranks across names) additionally need 8 names.
- A refusal logs one WARNING (signal, surviving/requested, the floor) and returns `None`, the same
  "not trained" result as too few events (`main` already exits 1 only when nothing trained). It
  never raises, other signals keep training, and no data is substituted. The previous pickle and
  registry row are byte-identical afterwards.

No setting, no default change, no change to sizing or aggregator code.

## Operator decision (2026-12-03)
Relative floor of 80% of the requested universe, plus an absolute 8-name minimum for cross-sectional
signals only; refusal before any write so the last good model keeps serving.

## Tests
`tests/test_train_meta_labelers.py` (br004 block at the end): 5 of 10 survive is refused with nothing
written; 9 of 10 trains; a thin retrain leaves an existing pickle and registry row byte-identical; a
cross-sectional signal on a fully covered 6-name universe is refused while the time-series signal
trains on the same names.

## Not done
No runtime backstop in `_is_deployable` against a hand-edited registry row, and no model age check
(`load_latest` still takes the newest dated pickle). Both were options (d) in the review write-up.
