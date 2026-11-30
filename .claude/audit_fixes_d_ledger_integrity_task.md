# Audit fixes D: ledger and cycle integrity - task tracker

- [x] w224 daemon honors settings.DRY_RUN (test_audit_group_d_daemon_dry_run)
- [x] w056/w175 reset_account clears dividend effects + exit state; markers kept (test_audit_group_d_paper_reset)
- [x] w033 calibration_curve / evaluate_portfolio / advisory excursion read model trades only (test_audit_group_d_manual_trades_filtered)
- [x] w150 bootstrap_meta_registry unregisters (test_audit_group_d_meta_bootstrap_unregister)
- [x] w217 S5 keys disclosed + block deployable; ALLOWED_KEYS guard (test_audit_group_d_validation_owner_s5)
- [x] w253 failed refresh login not ok (test_audit_group_d_login_worker_refresh)
- [x] known-issue doc + README row + architecture docs
- [ ] targeted tests green, `make local-ci --profile quick` table in the PR
