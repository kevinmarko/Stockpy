# Batch review 16 leftovers: walkthrough (2026-12-10)

**Why now.** The operator asked to make sure every open bug is fixed. The batch-review footers showed one
review with open findings: review 16 (`open=3`), parked on 2026-12-02 "until the file is next touched or
batch review 17". Reviews 17-27 passed without picking them up.

**br020, the scoreboard's lab read dates.** `pilots/lab_scoreboard.py::_lab_reads` consulted a group's
eligibility record only for groups with a `start_rule` (L7, L8). Every other group showed its registered
fidelity/edge reads forever, even when the dates-move rule had moved them (a read frozen after the lab
start) or when the group was decided not to paper trade. Now the record is read for every group:
moved reads win, "does not paper trade" means no paper read, and nothing changes while a group is
undecided or the eligibility file is unreadable. Live check (read-only): L4's record, frozen 2026-12-04,
carries the registered dates (first fill 2027-01-04 = registered start), so no live date was wrong; L4's
reason now says "set from the actual start", which is what its record says.

**br022, L4's random rules.** `random_rule_schedules` recomputed the same inverse-vol slots for each of
20 rules on every traded day. They depend only on the day. Hoisting them keeps the RNG draws in the same
order, so every schedule is bit-identical (pickle comparison on three synthetic panels, and a test that
pins the output to the old formula). About 5x faster. L4's read is frozen and never recomputed.

**br003, the advisory live-quote retry.** Measured instead of changed: the whole advisory step takes
8.1-9.2 s for 266 symbols (12-10 cycles), and the retry touches only first-time actionable names outside
the live-quote set. A partial re-pricing route through the real-money evaluation is not worth that.

**Verification.** `tests/test_pilots_lab_scoreboard.py`, `tests/test_pilots_api_lab_scoreboard.py`,
`tests/test_lab_etf_trend.py`, plus the quick local-ci gate (results in the PR).
