# Walkthrough — make the validation gate judge the strategy that trades

## The problem in one paragraph
Preflight's `validation_reports` demanded that all ~30 registered validations be deployable.
Most are research or controls that honestly FAIL and place no orders, so the check was
permanently red. Meanwhile the order-time `minimum_validation` risk check was never handed any
validation data in production, so it passed every order — including `main_pipeline`, the only
strategy that trades automatically. Write-up: `docs/known_issues/validation_gate_wrong_population_2026_11.md`.

## What changed
1. **`execution/validation_owner.py`** answers "which validation covers this order, and does it
   pass?" For `main_pipeline` it maps the live paper-rules settings to the pre-registered replay
   variant (V0 = everything off) and requires the family report deployable + ≤ 30 days old **and**
   the variant itself to clear DSR (family-deflated, 14 trials) > 0.95, Sharpe > 0.5, MaxDD < 30%.
   Why both: the family's `deployable` says *some* variant survives multiple testing, not that the
   live one does. Unreplayable settings (earnings blackout, probe weight) are disclosed, not trusted.
2. **Preflight** `validation_reports` judges only that verdict; the new warning-only
   `validation_reports_research` keeps every research result visible by name and names the order
   sources no backtest covers (the Robinhood queue).
3. **Order time** (flag `RISK_GATE_VALIDATION_OWNER_ENABLED`, default off): resolved once per
   cycle; a non-pass withholds `main_pipeline` BUYs. `minimum_validation` never blocks a SELL, so
   exits always run.

## Demo (fixture reports, this session)
```
A) [PASS] validation_reports: main_pipeline: live config = variant V0: DSR(14 trials)=0.990, Sharpe=0.900, MaxDD=12.0%; family deployable (PBO=0.11, DSR=0.9996, 2026-11-21)
   [WARN] validation_reports_research: 2 research/reference validation problem(s) (... not blocking): paper_rules_no_regime: deployable=False; hmm_regime_switch: deployable=False. Order sources with no validation owner (disclosed, not judged): the Robinhood queue (advisory/composed), flatten_on_kill, mcp-agent.
B) [FAIL] validation_reports: main_pipeline (places the automated paper orders): live config = variant V0, which fails on its own: DSR(14 trials)=0.410 <= 0.95
```

## Verification
- Targeted: `test_validation_owner` 46, `test_preflight` + `test_risk_gate` + wiring 336 total pass;
  settings/census/liveness/feature-flags/manifest/completion/agent-docs suites 759 pass.
- Revert check: all new tests fail against the pre-fix source (the two new files can't import it).
- `npm run --prefix webapp typecheck` clean (mock.ts gained the flag's fixture).
- `make local-ci ARGS="--profile pr"`: see the PR body.

## After the rebase onto #1249 (features ship on)
The live defaults became calibrated HMM + 3/day + 2/sector + 2.5× ATR stop (5-day cooldown) +
0.10 run-up filter (+ 5-day earnings blackout, disclosed as not replayable). The resolver maps that
to **no** registered variant (V3RX = run-up on raw HMM; V3 = calibrated, no run-up), so preflight
`validation_reports` honestly FAILs today with "matches no pre-registered variant (unvalidated)".
Operator decision (2026-11-21, asked in session): ship `RISK_GATE_VALIDATION_OWNER_ENABLED` **off**
as a stated exception to features-ship-on (on, it would withhold every paper BUY), and register a
matching calibrated + run-up variant ("V3X") in a follow-up so the Mac replay can validate the
configuration that is actually running. Flip the flag on once that variant passes.
