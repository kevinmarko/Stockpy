# A1 / O1 review fixes: implementation plan (2026-12-23)

Nine findings from the extra-high review of #1769 and #1770, fixed before either study starts
(2027-01-04), while registered rules may still change. Paper only. The operator asked for all nine.

| # | Finding | Fix | Owner |
|---|---|---|---|
| 1 | One failed quote loses the day's mark | `mark()` skips only when today's latest mark is usable; a later cycle appends again; last line per date wins | A |
| 2 | Exposure mixed with picking | Doc: secondary metric, the twin scaled to the agent's exposure; a picking claim needs both | lead |
| 3 | Twin breaks score ties by alphabet | Ties ordered by sha256 of session and symbol | C |
| 4 | False-verdict rate above 5% | Doc: one-sided p < 0.0075 at each of two looks (about 5% overall in simulation; the textbook 0.0147 gave 8%), an outcome table; power table redone | lead |
| 5 | Loss limits follow main-account settings | Study constants: 6% open loss, 2% daily loss, position limit; passed to every gate | A |
| 6 | Late decisions never trade but count | Last tick 14:00 (11:00 half day); `status` lists decisions with no plan and does not count them; one alert | B, A |
| 7 | One bad print sells | A held price below half its entry is unusable until a later cycle, at least 5 minutes on, sees it again; until then no sale, no NAV, no entries | A |
| 8 | An outage uses both attempts | Only answered attempts count towards two; at most 18 launches a session (one per tick) | B |
| 9 | Early unlisted dividend missed | Expected ex-dates are looked for 7 days either side of the trade window | C |

Files. A: `execution/agent_paper.py`, `tests/test_agent_paper.py`. B: `execution/agent_paper_launch.py`,
the plist, the installer, `tests/test_agent_paper_launch.py`. C: `execution/agent_paper_rules.py`,
`execution/options_shadow_rules.py` and their tests. Lead: `docs/experiments/a1_agent_picks.md`,
`o1_options_shadow.md`, `docs/RUNBOOK.md`.

Checks: targeted tests, two independent reviews of the diff, `make local-ci ARGS="--profile quick"`.
After merge the Mac needs a deploy and the timer re-installed (its schedule changes).
