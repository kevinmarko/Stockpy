# Missing-close bars: walkthrough

What was wrong, the rule and its limits: `docs/known_issues/missing_close_bars_2026_12.md`.

## Changes to the approved plan

- **A mid-session bar the vendor later leaves out is deleted.** Not in the plan. Both reviews found that the
  yfinance parser now drops an empty old bar before the store sees it, so an 11:00 price stored that day would
  have stayed as its close. FMP already behaved that way, because it leaves such bars out; the fix covers both.
- **The stale mark is set on the read that finds the close missing**, not the next one.
- **`pilots/rolling_beta.py` and `pilots/var_es.py`** also stop counting a gap as a 0% return. The first says
  it matches `calculate_rolling_beta`, which this change edited.
- **The "many gaps" warning appears once per stock and gap**, not on every read.

## Review findings

| Finding | Outcome |
|---|---|
| Mid-session price kept as the day's close (high, both reviews) | Fixed, tested for write and readonly stores |
| Stale mark one read late (test writer) | Fixed, tested |
| A short frame with no High at all could blank a final bar | Fixed, tested |
| Beta and VaR readers padded a gap | Fixed |
| Warning repeated on every read | Fixed |
| Returned frame could raise a pandas copy warning | Fixed |
| Extra fetches during today's session; whole-cycle block; MACD claim | Documented or corrected |
| `engine/advisory.py`: failed quote plus missing latest close skips the no-price guard (pre-existing) | Not changed here: it touches the real-money path, so it is reported separately |
