# Scoreboard rows for O1 and A1: walkthrough

**What changed.** Strategies > Experiments > Scoreboard has a sixth section, "Options and agent studies": one row
for the options shadow study (O1) and one for the agent paper test (A1). Counts, dates and status only.

- `execution/options_shadow_status.py` holds O1's status function; the command-line script and the app share it.
- `execution/agent_paper.py::status` also counts closed and open positions per arm.
- `facts[]` on a scoreboard row carries operating counts (days recorded, days missed, answers not used).
- Settings links: only the lab and the new section's switches have an editor (Settings > Paper Broker). The link
  used to go to Feature flags, which has none of these switches; the three other sections now show no link.

**Reviews (two, independent) and what was fixed**
- "Decisions missed" counted lost recording days too. Now only the arms' own decisions count.
- "Days missed" could read 0 when days were lost before the first snapshot, or when the market calendar was
  unavailable. Now the first are counted and the second is unknown with a reason.
- Before anything is recorded, O1 said "unavailable" with a database error. Now it is "not started".
- A1's second look at 504 usable days was not mentioned. Now it is.

**Limits.** Neither study has a read script yet, so a row stays "ready to read" once its read point is reached.
A1's dates are projections and move with every day that has no usable value.
