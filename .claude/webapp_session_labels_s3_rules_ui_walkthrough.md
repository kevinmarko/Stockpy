# Walkthrough: webapp session labels + S3 rules UI

## Session labels
`shared/market_hours.py::classify_paper_session(ts)` turns a stored timestamp into
`"pre" | "regular" | "post" | "closed"` or `None`. It never reads the network (the live
`is_us_market_open_now` is guarded against in its test); the regular-session reading is
`offline_us_market_open` (weekday 09:30-16:00 ET and not an NYSE holiday), and `paper_session`
applies the 13:00 half-day close. A trading day outside every window is "closed" only when the
half-day reading is known; an unavailable calendar is `None`, which the UI shows as "unavailable",
never "Regular".

This labels when a row was stamped. When extended-hours PR-2 starts persisting the intent's
declared session, the order row should prefer that and fall back to this.

`pilots/paper_broker.py::annotate_order_sessions` / `annotate_trade_sessions` add the fields to
`GET /pilots/paper-broker/orders`, `/closed-trades` and the position-detail lists. A failure in
the label returns `None` for that row and never breaks the read.

## S3 arms and the live entry rules
- `pilots/rule_studies.py::_entry_rules_check` lays out, per entry rule, the live paper value next
  to the control arm's registered value, the same comparison `execution/rule_studies.py::
  pause_reason` makes (0 and None both mean off; the floor uses `paper_regime_floor`; the veto is
  the paper switch or block mode with the gates not skipped). Settings only: no return, P&L or
  close is added, so it is safe before a frozen read.
- `pilots/rule_study_lab.py::_arm_rows` now says "sector cap 2 back on (control off)" when the
  control has a rule off and an arm restores it.
- The Rule Tests arm table describes the control from its own rules
  (`ruleStudyRules.ts::entryRulesSummary`), so it reads "no entry caps" after the re-base and the
  true current rules ("sector cap 2 · daily and run-up caps off") before it.

## Verification
- Python: targeted suites listed in the PR; `make local-ci` table in the PR.
- Webapp: typecheck, vitest (RuleTests, PaperBroker, TradeQualityControlsPanel, SessionBadge,
  ruleStudyRules), browser on mock data and on a local `api.pilots_api` with a temp
  `LOCAL_DATA_ROOT` seeded with four orders (pre / regular / post / closed all rendered).
