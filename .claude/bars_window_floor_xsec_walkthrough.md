# Bars window floor for xsec momentum: walkthrough

## How the cause was found
1. **The alerts.** The 10:15 burst was 57 `action_change` alerts. 38 of them exactly reversed a change the
   Sunday 15:39 manual cycle had made.
2. **The snapshots.** Diffing the archived cycle snapshots (09:14 vs 10:14) across the 57 flipped symbols
   showed every one had `xsec_12_1m` / `xsec_momentum_rank` go from None to a value, with score moves of up
   to 13 points.
3. **The pattern.** Across every snapshot since 12-01, the rank was missing for nearly all symbols only on
   Mon 12-07, 12-14 and 12-21 before the open (and on the Sunday manual run).
4. **Ruling out the store.** The bar store had about 600 bars per symbol, and a read-only store read
   returned 349 rows at 504 days. The stored data was fine.
5. **The setting.** The effective `BARS_BACKFILL_DAYS` on the Mac was 400. Counting DIS's stored sessions in
   a 400-day window at each cycle time gave 274 on Sunday and Monday before the open, against the 275 the
   formula needs.

## Why a floor and not just "set 504"
The setting has two meanings: the window served from the database, and the number of bars a backfill
downloads. Someone lowered it, probably to save FMP data on backfills. A floor on the *served* window keeps
the 275-bar consumers safe whatever value is chosen, costs no network, and leaves the backfill size alone.
450 was already the advisory path's floor, so the pipeline and advisory paths now serve the same window by
construction, instead of disagreeing whenever the setting is under 450.

## The warning
The failure was silent: one INFO line said "2 xsec ranks". The new WARNING fires when fewer than half of
the priced symbols are ranked, and names the requirement and the median bar count, so a future cause (a
store outage, a vendor gap) is visible the first time it happens.

## Verification
- `tests/test_bars_window.py`: 17 tests.
- The touched modules' test files: 1,799 passed after updating two assertions that pinned the old,
  unfloored behaviour, which this change deliberately replaces.
- The quick gate (see the PR).
