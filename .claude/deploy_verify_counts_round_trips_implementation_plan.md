# deploy_verify counts: reader 3 on Kelly's round-trip basis (plan)

2026-12-08 11:35 ET `counts` printed 71 / 71 / 72 / 71 (0 unverified). Reader 3 counted
raw `filter_model_trades` rows; CRAC's pre-market ATR stop was capped by
`ext_adv_participation` and filled in two pieces (two ledger rows, one tagged partial).
Kelly (`sizing/kelly.py`), paper_outcomes and the freeze status all merge partial closes
into one round trip (`group_round_trips_df`); on that basis reader 3 reads 71. A
measurement bug in the skill script, not in production.

Change: `kelly_basis_count(df) = len(group_round_trips_df(filter_model_trades(df)))`,
used by `phase_counts`; SKILL.md's reader-3 line updated. Test in
`tests/test_deploy_verify_port_wait.py` (raw rows 3, round trips 2).
