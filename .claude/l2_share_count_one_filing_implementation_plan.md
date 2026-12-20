# L2 market value back on L8's path (batch review 30 br016, br019): plan

**Operator request (2026-12-20):** "fix br016 and br019 for L2 too".

- **Why both changes:** L2's study registers its market value as "L8's E/P code path on main", pinned by a test.
  After L8's 2026-12-20 changes (the one-filing reader and the cover-date split), L2 had drifted. Fixing
  br016/br019 for L2 therefore means following L8's whole path, including the cover-date split.
- **Changes:**
  - In `validation/lab_ml_ranker.py`, `market_value_asof` and `book_to_market_asof` use
    `lab_value.share_count_one_filing` and the cover-date split factor.
  - `lab_value.share_count`, `_dei_classes` and the unused `extract_shares` import are removed; no callers are
    left.
- **Tests:**
  - A new parity test pins L2 to L8 in the edge cases; it fails on pre-fix main.
  - The stale `share_count` assertion is removed from `tests/test_lab_value.py`.
- **Docs:**
  - a dated note in `docs/experiments/l2_ml_ranker.md`, before L2's backtest read freezes at the 12-22 pass;
  - the review 30 rows br016 and br019, the footer (fixed 16, open 0) and the README row.
- **Gate:** the lab families, plus `make local-ci ARGS="--profile quick"`.
- **Deploy:** a pull before the 12-22 02:30 pass. L2 runs in the nightly lab scheduler and its sleeve builder,
  not in the daemon.
