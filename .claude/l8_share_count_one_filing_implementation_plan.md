# L8 share count from one filing (batch review 30 br016, br019): plan

**Operator request (2026-12-20):** "fix br016 and br019 for L8 too". L2 is not in scope.

## Change

- `share_count_one_filing` (and `_dei_records`) move from `validation/lab_issuance.py` to
  `validation/lab_value.py`. `lab_issuance` re-imports it, so L11 is unchanged.
- `lab_value.earnings_yield_asof` (L8) reads shares through it, not through `share_count`.
- `share_count` stays for L2, with a docstring saying so.

## Effect on L8

- **br016:** the filed date that the age check and the split factor read now belongs to the same filing as the
  count.
- **br019:** a same-value repeat inside one filing (summed, so doubled) is multi-class, not one class.

## Docs

- a dated amendment note in `docs/experiments/l8_value.md`. L8's backtest read is not frozen (held at the
  point-in-time check), and the 2026-11-27 coverage is not re-run.
- the review 30 rows: br016 and br019 fixed for L11 and L8, open for L2.
- the README row, plus a noted (not numbered) L8 cover-date split point for the operator.

## Tests

`tests/test_lab_value.py`:
- the repeat-in-one-filing case is now multi-class;
- the lookahead perturbation targets the new reader;
- a new br016 test, which also pins that L2's reader still behaves as before.

## Gate and deploy

- **Gate:** the lab families, plus `make local-ci ARGS="--profile quick"`.
- **Deploy:** a pull. L8 runs only in the nightly lab scheduler and in hand-run passes; the daemon does not import
  `lab_value`'s E/P path.
