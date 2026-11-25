# Walkthrough: SNEQR small-sector pool

Plan: `.claude/sneqr_small_sector_pool_implementation_plan.md`.

## What changed
- `signals/sector_quality_rank.py`:
  - New `sector_peer_groups(sector_by_ticker) -> {label: [tickers]}`. Sectors with at least `MIN_SECTOR_SIZE` (5) names are their own groups. The names of every thinner sector form one `SMALL_SECTOR_POOL_LABEL` group, kept only when it has at least 5 names. Names with no sector label (None, NaN, blank) are in no group.
  - `pre_compute` maps each ticker to its group and z-scores and ranks within groups exactly as before. The log line now reports the pool size.
- `scripts/refresh_validations.py::_build_sector_quality_rank_adapter` builds `eligible_sectors` with the same helper. It previously excluded thin sectors itself, and it already left names with no sector label out.

## Behavior
- Sectors with 5 or more names are bit-identical; a test pins this.
- Ranking inside the pool is cross-sector. That is the disclosed trade-off for scoring those names at all.
- On by default (2026-11-21 policy). There is no setting; the rule is a constant.
- Small edge case: in the live path, 5 or more names with a missing sector used to be ranked together as a "nan" sector. They are now unranked, which matches the backtest adapter. The live universe has 0 names without a sector today.

## Evidence
- New tests in `tests/test_sector_quality_rank.py`: pooled ranking (with large sectors unchanged), a pool under 5 names excluded, a pooled name with no inputs, no-sector names, helper shapes, and row-order independence.
- New test in `tests/test_refresh_validations.py`: a pooled name moves the adapter's book. The three tests that depend on the pool fail when it is patched out.
- Gate re-run: deployable=True, Sharpe 0.911, PBO 0.000, DSR 1.000, MaxDD 22.3%, coverage 100/100.
  - Backtest pool: ALB, APA, APD, APP, BKR, CF, CHTR, CMCSA. Eligible names went from 91 to 99 of 100.
- Live pool: AAL, UPBD, NTDOY, KRO, CMCL. Expected 26 → 29 ranked.
