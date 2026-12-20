# L11 share-count consistency: implementation plan (batch review 30 br015, br016, br019)

**Operator decision, 2026-12-20: "Fix L11 only".** The shared `lab_value.share_count` stays as it is: L2's
backtest read freezes at the 12-22 02:30 pass, and L8 is waiting on the operator.

## The fix

`validation/lab_issuance.py` gets `share_count_one_filing(facts, as_of)`:
- **The dei path is `edgar_shares`.** It takes the latest filing filed on or before `as_of` and sums every class
  record of it.
  - `filed` and `cover` are that filing's own dates.
  - `classes` is the number of records the sum used (br019: equal-count classes now count as two).
- **The us-gaap fallback** (`edgar_latest_instant`) takes value, filed and cover from one point (br016).
- **`value`** is None unless it is positive and finite.

`issuance_asof` uses it for both S_new and S_old:
- The split factor is `C[cover_old] / C[cover_new]` (br015).
- `no_split_data` applies when `cover_old` is before the first bar.
- What is known on the signal day, the age limit and the S_old windows all stay on filed dates.

## Tests

All in `tests/test_lab_issuance.py`:
- one regression test each for br015, br016 and br019;
- the us-gaap fallback;
- a missing count is None, never zero;
- a perturbation test: filings after the signal day leave it unchanged.

## Docs

- a dated note in `docs/experiments/l11_net_issuance.md`, a measurement amendment made before any real-data pass;
- `docs/architecture/validation-and-signals.md`;
- the review 30 rows: br015 fixed; br016 and br019 fixed for L11 but open for L8 and L2;
- the footer, and the README row.

## Gate and deploy

- **Gate:** targeted tests, plus `make local-ci ARGS="--profile quick"`.
- **Deploy:** a pull only. L11 runs only as a hand-run coverage pass, and the daemon never imports
  `lab_issuance`.
