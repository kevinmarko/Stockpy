# .claude/archive

Older PR artifacts (`*_implementation_plan.md`, `*_task.md`, `*_walkthrough.md`) and
one-off briefs, PR bodies and notes, moved here from the top level of `.claude/` on
2026-11-25 with `git mv`, so `git log --follow` still works.

Criterion: the repo is a shallow clone, so every file's last visible commit is
2026-11-23 or later and a date cutoff (older than 2026-11-01) selected nothing. Instead a
file stayed in `.claude/` if it is touched or named by any commit in the visible history,
or is referenced by name from any file outside the archive (docs, source, tests,
scripts, skills, commands, agents). Everything else, and nothing that is still cited,
was archived. Nothing was deleted.

Paths cited inside archived files (for example `.claude/<name>.md`) are historical and
were not rewritten; look in this directory for them. New artifacts still go in
`.claude/` with unique, task-scoped names (CLAUDE.md rule 6).
