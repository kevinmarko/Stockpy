# Validation refresh after PR #1186 — walkthrough

Task: re-run `macro_regime_pit` and `signal_replay_balanced_blend`, whose stored results predated the #1186 Sahm-rule rebuild (live formula, release-date UNRATE lag, BAA10Y fallback in the replay, fail-closed missing inputs). Then record the verdicts.

1. Fast-forwarded the operator's live checkout (`/Users/kevinlee/Stockpy-live`, `main`) to `9bc70c3b8` with `--ff-only`. Its local runtime edit to `ml/registry.yaml` was left untouched, as the operator chose. Confirmed that FRED_API_KEY and FMP_API_KEY load (checked as booleans only).
2. Ran `python -m scripts.refresh_validations --strategies macro_regime_pit,signal_replay_balanced_blend --workers 2 --json` from that checkout. Exit 0, coverage 100% for both.
3. Results: both strategies are still `deployable=True`, so no verdict flipped. `macro_regime_pit` Sharpe 0.740, PBO 0.000, DSR 0.9997, MaxDD 13.7%. `signal_replay_balanced_blend` Sharpe 0.871, PBO 0.000, DSR 0.9999, MaxDD 15.9%.
4. Docs, written in a separate worktree because the daemon runs from the live checkout:
   - `docs/signals/macro_regime.md`: new re-run section.
   - `docs/VALIDATION_STRATEGY_FIX_LOG.md`: a re-run entry, plus "Resolved" pointers on the three PENDING entries.
   - `docs/signals/{graham_value,dividend_quality}.md`: one resolution line each, for their replay PENDING notes.
5. Not done: the daemon restart (`launchctl kickstart -k`) was refused by this session's permission classifier and is left for the operator. The live daemon keeps running the code it loaded at its 2026-11-16 start until it is restarted. `sortino_drawdown` still needs its own Sortino-fix re-run.
