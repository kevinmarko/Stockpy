# Plan: never use a frozen FMP quote as a live price

Approved by the operator on 2026-12-28.

## Context
FMP has returned the same ET quote ($20.245) since 2026-10-16, while ET trades near $19.61.
Paper fills and paper valuation check a quote's age. Two other paths did not: live quotes
(advisory, API, quick trade), where FMP "answered" so the Yahoo fallback never started, and
fundamentals, whose `currentPrice` is the pipeline's dashboard price.

## The rule
The one paper valuation already uses: frozen if older than the open of the last completed NYSE
session less `PAPER_FILL_MAX_QUOTE_AGE_SECONDS` (15 min; 0 turns it off), or with no timestamp.

## Changes
1. `data/quote_staleness.py` holds the rule; `pilots/price_provider.py` imports it.
2. `FMPProvider` raises on a frozen quote; the composite tries Yahoo, which must pass the same
   rule. Batch path, caches and in-cycle reuse covered.
3. A frozen quote gives no fundamentals `currentPrice` and no price ratios.
4. The frozen-quote report is fed by the provider, so every symbol is covered.

No setting, default, execution mode or order code changes.

## Tests and docs
`tests/test_fmp_frozen_quote_fallback.py`; older fake quotes given current timestamps; quick
local gate. Docs: the known-issue write-up and `docs/architecture/data-layer.md`.

## Delivery
One PR from `goteamgo/project-thread-hc8233` with an independent review. Updating the Mac is a
separate step the operator is asked about.
