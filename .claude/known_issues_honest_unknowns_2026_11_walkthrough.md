# Walkthrough: Track 2a honest unknowns

Each fix replaces a wrong value with an honest unknown or a fail-closed result; none adds a feature.

1. **`.env` inline comments.** python-dotenv reads `KEY=   # note` as the value `'# note'`. A numeric key
   then crashed `Settings()` at import; a string key (an alert topic) silently held the comment. A value that
   is only a comment now falls back to the field default with a WARNING naming the key (never the value). A
   `#` later in a value, or `#token` with no space, is kept (a secret may start with `#`), so `KEY=   #note`
   with no space is still read as a value (disclosed).
2. **Frozen paper marks.** FMP can stop updating one symbol and keep serving its old price (ET, frozen from
   2026-10-16). A quote stamped before the last completed session's open is no longer a mark. Downstream:
   paper marking values that symbol at cost with `mark_is_estimated=True`, and `PreTradeRiskGate`'s
   `max_position_size` / `portfolio_heat` then **block new paper BUYs while it is held** (existing
   behavior for an estimated mark). With `PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED` on, a fresh yfinance trade
   marks it during the session, so this mostly affects off-hours marks.
3. **Robinhood empty book.** `build_holdings()` returns `{}` both for a cash-only account and when its
   internal calls fail. The profile's `market_value` (securities only) tells them apart: above 0, `{}` is a
   failed read, retried once, then raised into the DB -> JSON-cache fallback. Cash-only accounts and an
   unknown `market_value` keep the old behavior.
4. **Missing Sahm.** A None/non-finite Sahm raised TypeError; a NaN compared "below every threshold" (fail
   open). It is now NaN with `data_unavailable=True`, so the macro gate fails closed. SAHMREALTIME is not in
   `KILLSWITCH_CRITICAL_MACRO_KEYS`, so a FRED miss on it now blocks that cycle where it used to pass as 0.0.
   Sibling macro fields still coerce None to 0.0 (disclosed, not changed).
