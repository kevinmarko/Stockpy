# Dynamic weights panel — walkthrough

## What shipped
- `GET /strategy/dynamic-weights` (fail-open read): the normalized `dynamic_signal_weights`
  block from the state snapshot, or `status: "unavailable"` with a reason (HTTP 200, never 500).
- A read-only "Dynamic weights" panel at the top of the Strategy Matrix (Strategies -> Matrix tab
  and Settings -> Strategy): mode badge + one-line meaning, status, scope notes, and per module
  base / proposed / applied weight, multiplier, gate verdict (+PBO/DSR/Sharpe/MaxDD/run date),
  IC (status, mean IC, t_NW, n_eff) and reasons. Unmeasured values render "—".
- Help: glossary term `dynamic signal weights`, quoting `GET /thresholds` values.

## Honesty checks
- Reader drops non-finite numbers and booleans-as-numbers to `null`; tests assert nulls stay null.
- Unknown/missing `status` is reported as `unavailable`, never `ok`.
- Panel tests assert "—" (not 0/NaN/null text) for every unmeasured field on the partial fixture.

## Verification run (2026-11-21)
- `tests/test_pilots_dynamic_weights.py`, `tests/test_pilots_strategy_matrix.py`: pass.
- `tests/test_pilots_api.py` and `tests/test_help_content.py`: pass (521 tests across the four
  files). Two `TestPromptsRead` cases failed once mid-session on a prompt-registry cache state
  unrelated to this change and passed on the full re-run.
- `npm run --prefix webapp typecheck`: clean. Vitest over `src/screens`, `src/api`, `src/help`,
  `TabGuide` and the new panel test: pass.
- Browser check in mock mode (Vite, `VITE_USE_MOCK=true`): panel renders on `/strategies/matrix`
  at desktop and 375px width with no horizontal overflow; the `unavailable` fixture shows its
  reason; the glossary chip opens. Screenshot: `.claude/dynamic_weights_panel_mobile_screenshot.jpg`.
  The console tool reported only "An unknown error occurred when fetching the script" (tool
  noise, also seen before the page loaded), no application errors.
- Not checked: a live backend, because the engine that writes the block is a separate PR.

## Follow-ups
- Once the engine PR lands, check the panel against a real snapshot (`VITE_USE_MOCK=false`).
