# Study-code review fixes: implementation plan

Targeted review (2026-12-28) of the experiment and sleeve PRs merged since batch
review 32. This plan covers the findings verified on main.

| # | Finding | Fix |
|---|---------|-----|
| 1 | `macro_kill_switch_check` returns "pass" before it looks at `data_unavailable` when `MACRO_REGIME_GATE_ENABLED` is off (the live Mac's setting). Every paper sleeve relies on that check to refuse buys on missing macro data. | With the flag off, still refuse a risk-increasing order when macro data is unavailable. Exits unchanged. The Robinhood queue has its own check and is untouched. |
| 2 | The lab scheduler's repeat sleeve run judges "has the next session opened?" with the clock from the start of the pass, so a long pass can record a post-open book as yesterday's mark (permanent, insert-if-absent). | `Scheduler.clock` / `SleeveBuilder.clock`: the mark window uses the later of the pass start and the wall clock. Tests that inject `now_utc` are unaffected. |
| 3 | Study A1 takes candidates from `Action Signal`, which the recession / credit-event kill switch turns to HOLD, although its spec says "No regime veto". | When the arms skip the macro check and macro data is present, candidates use `Action_Signal_Pre_Macro` (same rule as the main paper account). Operator decision asked 2026-12-29; recommended option. |
| 4 | A1's spec does not mention the account heat limit, and says `MACRO_REGIME_GATE_ENABLED` must stay on although it is off live. | Dated note in the spec, before any data. |

Docs: `docs/known_issues/study_code_review_fixes_2026_12.md` + README row,
`docs/experiments/a1_agent_picks.md`, `docs/architecture/execution.md`.
No setting default changes. CLAUDE.md is unchanged.
