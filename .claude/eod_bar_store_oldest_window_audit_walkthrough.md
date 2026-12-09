# Walkthrough: bar store oldest-window audit (2026-12-09)

## Why
About 1,160 dividend-adjusted series in `fmp_eod_bars.db` still hold FMP's 11-27 history from the seed
pickle, and FMP revises dividend-adjusted history. The operator chose option C of
`docs/known_issues/eod_bar_store_pickle_seed_vs_fmp_history_2026_12.md`: re-verify gradually via the audit.

## What the data said
The weekly audit already reached every series (all 2,493 seeded series audited overnight 12-08/09; 5
mismatched). So the change targets *where* the audit looks, not how many symbols. A revision at date E
re-scales every bar before E, so the oldest bars change with every revision; a random window misses most.

## What changed
- `data/eod_bar_store.py::_audit` compares the oldest 20 stored bars first (step `audit_oldest`), then a
  random window drawn from the bars after them (step `audit`); either mismatch is a full refetch. Fewer
  than 40 eligible bars: oldest window only.
- `_bytes_needed` reserves both windows (`AUDIT_WINDOWS = 2`).
- Nothing else: allowance, top-up rules, seam check, CLI and settings unchanged.

## Verification
- 6 new tests (oldest-only revision, mid-history revision, clean series, short history, allowance,
  estimate); each fails on the previous `_audit` (checked by running them against `origin/main`'s file).
- `pytest tests/test_eod_bar_store*.py -n 6`: 137 passed.

## Bandwidth
~15 MB/week of audit fetches; first-pass refetches worst case ~1.9 GB, capped at 300 MB per job.
