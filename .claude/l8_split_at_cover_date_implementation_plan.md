# L8 split factor at the cover date: plan

**Operator request (2026-12-20):** "Align L8 splits too", the br015 analogue for L8.

- **Change:** `lab_value.earnings_yield_asof` takes the split factor from the share count's cover date to the signal
  day, using `share_count_one_filing`'s `cover`. If the cover date is missing, it falls back to the filed date. A
  cover date before the first bar is `no_split_data`. It also outputs `shares_cover`.
- **Point in time:** unchanged; the filed date still decides what is known.
- **Test:** a split between the cover date and the filing doubles the count and leaves E/P unchanged. It fails on
  pre-fix main.
- **Docs:** a second dated note in `docs/experiments/l8_value.md`, and the "noticed" paragraph in the review 30 doc
  marked resolved.
- **Gate:** the lab families, plus `make local-ci ARGS="--profile quick"`.
- **Deploy:** a pull only. L8 runs in the nightly lab scheduler and in hand-run passes; L8's backtest read is not
  frozen.
