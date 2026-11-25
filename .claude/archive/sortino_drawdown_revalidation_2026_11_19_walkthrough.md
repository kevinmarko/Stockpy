# sortino_drawdown re-validation after the Sortino formula fix — walkthrough (2026-11-19)

- Why: the 2026-11-18 "One Sortino formula everywhere" change moved the replay adapter to the true
  downside deviation, so the recorded `sortino_drawdown` numbers predated the formula it trades on.
- Ran (live checkout `3964db2c4`, no branch switch): `python -m scripts.refresh_validations --strategies sortino_drawdown --workers 2 --json`.
- Result: Sharpe 0.662, PBO 0.067, DSR 0.974, MaxDD 17.1%, coverage 1/1, `deployable=True` — no flip
  (was 0.706 / 0.067 / 0.985 / 25.3%).
- Docs: `docs/signals/sortino_drawdown.md` (new re-run section), `docs/VALIDATION_STRATEGY_FIX_LOG.md`
  (Resolved pointer + new entry). Generated `reports/*.html` not committed.
