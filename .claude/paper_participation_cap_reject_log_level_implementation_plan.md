# Paper participation-cap reject: log level and dust message (plan)

## Context
- **Symptom:** CRAC's ATR-stop SELL is rejected by the paper ADV participation cap every
  pre-market cycle, and each reject logs at ERROR with "3.52941e-07 shares left".
- **Why it matters:** the reject itself is by design, so the ERROR is noise and hides real errors.
- **Source:** follow-up (2) in the session handoff of 2026-12-08.

## Change (logging and message only; no order outcome changes)
1. `execution/order_manager.py`: a non-accept whose message starts `participation cap (`
   logs at WARNING. Stale-quote handling and every other reject are unchanged.
2. `execution/fmp_paper_broker.py`: the reject message shows room below 1e-6 shares (the fill
   precision of `_floor_qty`) as 0. `fill_context.cap_qty` is unchanged.

## Tests
`tests/test_paper_volume_aware_fills.py` gets two tests, each failing on main.

## Docs
- `docs/known_issues/paper_participation_cap_reject_error_noise_2026_12.md` and its README row.
- `docs/architecture/testing.md`.

## Verification
- The targeted tests.
- `make local-ci ARGS="--profile quick"`.
