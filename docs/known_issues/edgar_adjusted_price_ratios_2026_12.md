# SEC filing rows were priced with adjusted closes (2026-12)

**Status:** fixed in code. Stored rows stay wrong until
`python scripts/backfill_edgar_fundamentals.py --tickers <symbols> --recompute` runs on the new code.

## What was wrong

`scripts/backfill_edgar_fundamentals.py` stores, per filing date, `market_cap = price x shares`, and
P/B, P/E and dividend yield from the same price. The share count and EPS are as filed. The price
came from `price_bars`, which is dividend-adjusted. An adjusted series lowers every past price for
each later dividend and split. That is right for returns and wrong for a value on a date.

Market value, $B, from the live database on 2026-12-28:

| Filing | Stored | As traded |
|---|---|---|
| AAPL 2015-01-28 | 148.4 | 671.7 |
| KO 2015-02-25 | 126.6 | 183.6 |
| F 2015-02-13 | 32.5 | 60.8 |
| JNJ 2015-02-24 | 203.3 | 280.0 |
| XOM 2015-02-25 | 230.2 | 375.8 |

The error grows with age, so it made old filings look cheap. Ex-post information (later dividends
and splits) also leaked into a point-in-time row.

It hid because rows written soon after a filing are nearly right, and are only rewritten by
`--recompute`. The 2026-12-28 recompute rewrote 19,069 rows and moved more names onto today's
adjusted scale. The check after its first half counted lost values, not wrong ones.

## Fix

- Prices are the as-traded closes (`non-split-adjusted`) in `data/eod_bar_store.py`, topped up by one
  admitted job. The store covered 18,767 of 19,311 stored filing dates on 2026-12-28.
- There is no fallback to an adjusted price. A date with no price keeps its EPS, ROE and margins
  and gets blank price ratios. The "already processed" marker stays off, so the next run fills them.
- A close more than 10 days old is not used.
- `--recompute` never blanks a stored row for want of a price. A date outside the covered prices is left
  alone with a warning; a ticker with no as-traded prices is left alone and listed as errored.

## Affected readers

`dividend_yield_edgar_pit`, `deep_value_edgar_pit`, `value_quality_edgar_pit`, the
signal-replay panels, and the ranker's training features. Recompute first, then re-run or retrain.

The paper lab's L2 and L3 also read the table. L2 is closed and L3's frozen read used the 2026-11-22
backup, so neither result moves. L3's sleeves take size from each company's latest filing, where the two
price bases are nearly equal (see the dated note in `docs/experiments/l3_quality.md`).

## Known limits, not changed here

- **Splits and trailing EPS.** For up to a year after a split, the trailing EPS can add quarters filed
  before and after it (CMG after its 50-for-1 in June 2024), so EPS and P/E are wrong for those rows.
- **A split between the share-count date and the filing date** (BKNG, two rows in April 2026) pairs
  an old share count with a new price.
- **Stale share counts.** CMCSA's last undivided cover-page count is from 2009.
- **Several share classes.** The classes on a cover page are summed and multiplied by one class's price,
  which is wrong when their prices differ. Only the extreme cases are caught (next section).
- **US-listed foreign shares.** One US share can stand for several ordinary shares
  (`docs/experiments/l2_ml_ranker.md`, fifth note).
- **Share counts wrong by less than 200 times** still give a market value, and so does a filer's first count when
  it is wrong but between 100,000 and a trillion.
- A ticker the price vendor never serves downloads its SEC file again every week, since its rows still wait
  for a price.
- 143 rows carry dates that are not filing dates any more (87 are JPM's).
  `scripts/cleanup_pit_fundamentals_noise.py` lists them; deleting needs the operator.

## Implausible share counts are blank

A trial on real data showed BRK-B, which had no price before, getting a market value of about $0.5B: its
filings count Class A units and the price is Class B. FOX's cover pages say 1 share ($56 of market value).
`compute_pit_ratios` now leaves `market_cap`, P/B and yield blank when P/B is under 0.01, and P/E blank
when it is under 0.1. The lowest other stored values are 0.08 and 0.92. A `--recompute` therefore blanks
FOX's ten wrong rows.

## Mistyped share counts are blank

The recompute on 2026-12-28 filled 13,594 blank rows, and about 16 came out absurd: the filing states its
share count in the wrong unit. AJG's May 2020 cover page says 190 trillion shares ($15,763 trillion of
market value). Others: BTI, CCL and STX (too many), CMG, MFG, RMD and PSA (in thousands or less), BKR and
LIN (a shell's count).

`share_count_plausible` now blanks the market value, P/B and yield when the count is under 100,000 or over a
trillion, or more than 200 times off more than half of the filer's previous eight different counts (a date
with no new cover page repeats the last count, which counts once). Only earlier filings are read. Over 481 filers, every count beyond 200x was an error, and real splits and mergers were not. P/E needs no
share count and stays. Each blanked row is named in the log. These rows need one more `--recompute`.

## Tests

`tests/test_backfill_edgar_fundamentals.py` (`TestAsTradedPrices`, `TestShareCountPlausibility`, `TestLoadTradedCloses`; the fake
store's adjusted-bar method raises if called) and `tests/test_edgar_no_refetch_cache.py`.
