# Rule studies run concurrently: walkthrough

What changed: five rule studies may now collect at once, so S4, S6 and S5 activate on the next daily queue run
beside S2 and S3 (one pass, in order, one shared start date, S5 at the live 2.5 multiple).

The blocker removed: S2 and S5 each listed the ATR multiple in `control_keys`, so each deferred its own adoption
while the other was unsettled. S5 now lists only `TRAIL`/`TSTOP`. Consequences, all tested in
`tests/test_rule_study_promotion.py::TestRuleStudiesRunConcurrently`:
- S2's ADOPT applies while S5 collects, and S5 pauses (`control_setting_changed`); the adopted alert says so.
- If both hold a frozen ADOPT, S2 applies first and S5 is refused `baseline_changed`.
- S5's ADOPT still defers on S2, S3, S4 and S6; it can expire (30 ET sessions) while waiting on S4, then the
  operator applies it by hand (accepted, documented in `docs/experiments/s5_exit_rules.md`).
- The adoption block graph is acyclic (tested).

Known limits, disclosed in the study docs: an S3 regime-floor adoption shifts S6's weights mid-sample (no pause);
concurrent studies read the same entries, so the false-adoption bound is k*alpha, not 1-0.95^k.

Operator action after merge: restart the daemon so the Pilots API reports max 5.
