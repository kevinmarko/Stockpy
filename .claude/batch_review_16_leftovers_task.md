# Batch review 16 leftovers: task tracker (2026-12-10)

- [x] br020: scoreboard reads moved dates from the eligibility record; test fails on main, passes with the fix
- [x] br022: slots hoisted; bit-identical on 3 panels (pickle compare + test pinned to the old formula)
- [x] br003: measured (advisory step 8.1-9.2 s / 266 symbols); closed, no code change
- [x] br019 remainder: L4 coverage/read frozen 2026-12-04, so moot
- [x] docs: review 16 rows, paragraph, footer; known_issues README row
- [x] gate: targeted tests (120 passed) + local-ci quick (all selected steps passed); then PR, merge; deploy with the next runtime deploy (Pilots API reads the scoreboard)
