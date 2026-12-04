# Task tracker: paper_ca_dividend_calendar_gate

Branch `paper-ca-dividend-calendar-gate`. Plan: `.claude/paper_ca_dividend_calendar_gate_implementation_plan.md`.

- [x] Worktree from origin/main
- [x] `fmp_client.dividends_calendar` (path `dividends-calendar`, params from/to)
- [x] `data/dividend_calendar.py` (8-day window, 2,500 row cap, single-flight, 900 s failure memo, disk copy)
- [x] `PaperAccountStore.corporate_action_full_checks` / `mark_corporate_action_full_check` (split wrappers kept)
- [x] Runner: `DividendCalendarView`, `_DividendCalendarGate`, `_build_dividend_gate`, `_DIVIDEND_GATE_LEDGERS`,
      report fields, memo `dividend_calendar` / `holds_dividends`, widening INFO line
- [x] Step wiring (lab only) and a one-line log
- [x] Setting `PAPER_CA_DIVIDEND_CALENDAR_ENABLED` (default on) + `ALLOWED_KEYS`
- [x] Process-global cache registry entries
- [x] Tests (gate class, data module, store records); failing-first shown on origin/main sources
- [x] Docs (module docstring, FMP_INTEGRATION, FMP_API_USAGE_GUIDE, architecture, known issues + README row)
- [x] Targeted tests green, `local_ci.py --profile quick`
- [x] Push (no PR, no merge)
- [ ] After deploy (operator): measure with `cycle-profile` and `fmp-usage-measure` on the first and second session; record in
      `docs/known_issues/paper_corporate_actions_dividend_calls_2026_12.md`
