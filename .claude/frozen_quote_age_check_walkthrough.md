# Walkthrough: frozen FMP quotes

## What was wrong
FMP's `/quote` for ET stopped moving on 2026-10-16. Only paper fills and paper marking checked
the quote's age, so the advisory and the pipeline treated $20.245 as a live price.

## What changed
- `data/quote_staleness.py`: the age rule, shared.
- `data/market_data.py`: `FMPQuoteFrozen`, Yahoo substitution (held to the same rule),
  `FrozenQuoteUnavailable` / `QuoteBatch.frozen_unavailable` when nothing current exists, and no
  price or price ratios in fundamentals from a frozen quote.
- `pilots/price_provider.py`: paper marking and Quick Trade treat frozen as stale and keep their
  stricter fallback.

## Review (independent, Opus)
| Finding | Outcome |
|---|---|
| Paper marks and Quick Trade lost their fallback with no substitute (high) | Fixed, tests added |
| An age rule that raised let an undated Yahoo quote through | Fixed: fails closed |
| `invalidate_quote` / `clear_quote_cache` kept the "no current quote" memo | Fixed |
| Two guards had no test | Tests added; each fails when its guard is removed |
| Frozen symbols refetch `ratios-ttm` per direct provider call | Accepted: the composite caches fundamentals for 6 h |
| An unknown NYSE closure would make every quote look frozen | Disclosed; fails closed |

## Verification
See the pull request for the gate's table.
