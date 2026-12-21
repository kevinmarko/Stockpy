# L12 walkthrough
Built: see `lab_wave2_l12_implementation_plan.md`. Verified by `tests/test_lab_l12_residual_momentum.py` (hand-built alpha/beta/residuals, an independent polyfit reference, 30-of-36 and 9-of-11, degenerate spread, lookahead perturbation, selection vs L1's raw schedules, runner and scheduler wiring on synthetic bars) plus the existing lab backtest, scheduler, registry, experiments, iterrows and naming tests. No real data was read or run.
Open: wave-2 Holm (m = 3) and the 200-draw lottery guard attach in PR #1715; until then L12's guards print "unavailable".
