# cycle-profile skill: walkthrough

## What it is
A project skill plus a read-only stdlib script that profiles daemon cycles from `investyo.log`.

## How the script reads a log
- Record: `YYYY-MM-DD HH:MM:SS  LEVEL  logger — message`. A line that begins with a date but does not
  parse, or text before the first record, is skipped and counted. Un-prefixed continuation lines belong to the
  previous record (a `Traceback` line is counted).
- Cycle start: `Daemon memory (timer wake)` (or a manual/before-run context). End: `Daemon memory (after run
  <uuid>)`, which also gives the run id. A new start, a startup/shutdown context or end of file closes an open
  cycle as incomplete. A wake with no steps and no end is an idle wake, not a cycle. A standalone run with no
  wake line starts at its first step, minus that step's seconds, and is marked inferred.
- Steps keep order and get `name#n`. For `run_pipeline`, the steps that finished immediately before it are
  walked backwards while their seconds fit inside its own (tolerance max(0.25 s, 0.1%)); those are nested and
  excluded from the top-level sum.
- Floods: the message with uuids, quoted or parenthesised tickers, `for XYZ` style symbols, a trailing
  ` - XYZ` and numbers replaced by placeholders, counted per (logger, level, template); only repeated
  templates (2 or more) are listed.

## Tests (tests/test_cycle_profile_skill_script.py)
Parses the sample cycle from the live log; budget grouping; duplicate step names keep order; run_pipeline not
double counted; incomplete cycle at a restart; idle wake; standalone run; flood normalization; 260-line flood
flag and the 80% threshold; identical-text vs symbol-naming floods; errors and tracebacks; malformed lines;
baseline diff (and a step missing on one side); baseline pick by prefix and time; rotated files read oldest first
and a cycle spanning a rotation; `--json` shape; `--since`/`--last`; exit codes; stdlib-only and read-only guard.

## Evals
`slow-strategy-step`, `before-after-fix`, `per-symbol-log-flood` under `.claude/skills/cycle-profile/evals/`.
The fixtures are synthetic (generated, not live logs). Not run by the author; the lead runs them.

## Not done, on purpose
No run against the live log (the Mac is off limits to the authoring session). No logging changes. No change to
CLAUDE.md/AGENTS.md.
