# SNEQR: rank thin-sector names as one pooled peer group

## Context
After the input fixes (#1244, #1245), SNEQR ranked 26 of 36 live tickers. Five were dropped
only because their sector had fewer than `MIN_SECTOR_SIZE` (5) names this cycle: AAL
(Industrials, alone), UPBD and NTDOY (Technology, 2), KRO and CMCL (Basic Materials, 2).
The backtest had the same gap: Energy (2), Communication Services (3) and Basic Materials
(3) were never ranked. The operator approved pooling them on 2026-11-21.

## Change
1. `signals/sector_quality_rank.py`: new `sector_peer_groups(sector_by_ticker)` and
   `SMALL_SECTOR_POOL_LABEL`.
   - Every sector with at least 5 names is its own peer group.
   - The names of all thinner sectors form one pooled group, ranked only when it has
     at least 5 names.
   - Names with no sector label are in no group.
   - `pre_compute` ranks within these groups. Large sectors are unchanged.
2. `scripts/refresh_validations.py::_build_sector_quality_rank_adapter` uses the same helper,
   so the backtest ranks the same peer groups as live.
3. Ships on (the 2026-11-21 "features ship on" policy). This is a constant, not a new setting.

## Trade-off
Inside the pool the ranking is cross-sector, not sector-neutral. The alternative is no score
for those names.

## Tests
- Pool ranked with unbiased ranks, and large sectors bit-identical.
- A pool of fewer than 5 names stays excluded.
- A pooled name with no inputs counts toward the pool size but gets no rank.
- Names with no sector label are never pooled.
- Helper shapes.
- Row-order independence.
- The adapter book moves with a pooled name's inputs.
- The three pool-dependent tests were shown to fail with the pool removed.

## Verification
- Targeted suites.
- Deployability-gate re-run (same settings as 2026-11-20/21).
- `make local-ci`.
- One live cycle after the merge: expect 29 ranked, with UPBD, KRO and AAL added.

## Docs
- `docs/signals/sector_quality_rank.md`: Signal Logic, Failure Modes, Backtest Validation.
- `docs/VALIDATION_STRATEGY_FIX_LOG.md`.
- `docs/known_issues/sneqr_missing_quality_inputs_2026_11.md`.
- Walkthrough.
