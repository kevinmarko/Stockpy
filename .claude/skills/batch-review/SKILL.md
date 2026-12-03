---
name: batch-review
description: >-
  Run Stockpy's post-merge batch review: after about five runtime PRs have
  merged since the last review, review each merged PR's diff in the context
  of today's full files for wiring gaps, correctness/honesty bugs and speed
  problems, verify every finding against the real code, and fix the verified
  ones in one "Batch review N fixes" PR. Runs on the Message Batches API with
  prompt caching under a hard dollar cap (scripts in the operator's
  `~/stockpy_api_audit/` on the Mac), or with in-session reviewer subagents
  when no API budget is left. Use when the operator says "batch review",
  "review the last merges", "audit what we merged", when the merge count since
  the last review reaches ~5, or before a risky deploy.
---

# Post-merge batch review

Reviewing each PR before it merges catches what that PR's author was looking
at. A batch review rereads the merged PRs a few days later, against
**today's** versions of the files they touched. That's where the
cross-PR bugs show up: a new field one consumer never learned, a gate applied
on the paper path but not the Robinhood queue, a cache keyed on something a
later PR changed. Reviews 1–13 each found real defects. Number 13 found 19,
18 of which were fixed.

## 1. Pick the PRs

Start from the **set the last review covered**, not from its fix PR's sha.
The previous review's number and its reviewed PRs are in the opening
paragraph of `docs/known_issues/batch_review_<N>_fixes_*.md` (review 13's
reads "review of PRs #1561-#1566 and #1572-#1576 raised 19 findings"); the
next number is N+1. That doc does not name its own fix PR: find it as the
`(#NNNN)` at the end of the subject of the commit that added the doc
(`git log --format='%h %s' -- docs/known_issues/batch_review_<N>_fixes_*.md`;
review 13's is #1581). Other PRs often merge while a review runs, before its
fix PR. So `git log <fix-sha>..origin/main` silently misses them. (Review 13
covered #1561–#1566 and #1572–#1576. Its fix PR #1581 merged after
#1577–#1580, which nobody had reviewed.)

Run on the container (the repo checkout there; nothing in this step needs the
Mac):

```bash
git -C /home/user/Stockpy fetch -q origin main
git -C /home/user/Stockpy log --oneline -40 origin/main   # squash merges: one commit per PR, "(#NNNN)" at the end
```

Take every PR merged after the highest-numbered PR in the last review's set,
plus that review's own fix PR (nobody has re-read it; fix PRs touch safety
paths and are a common home for cross-PR regressions). Keep runtime PRs. Drop
docs-only PRs, settings-census regenerations and PRs already re-reviewed.
Write the reviewed set into the new review's known-issues doc, so the next
review can start from it. There is no stored merge counter: "about five
runtime PRs since the last review" is derived from `git log origin/main`
after the highest PR in the last review's reviewed set, dropping docs-only
PRs.

## 2a. Run it on the API (preferred while credit remains)

Everything in this section runs on the Mac (`_host: kevins-mac-mini`); the
scripts are in `/Users/kevinlee/stockpy_api_audit/` (outside
the repo, operator-owned). They read the key from
`~/.config/stockpy/console_api_key`. **Never print, paste or move the key,**
and never put it in a command line, env var or file in the repo.

1. Copy the newest `stockpy_api_batchreview.py` to the new review number and
   edit only its constants: the output dir (`batchreview<N+1>`), `PRS`
   (number → one-line title), `SPENT` (the running total of real spend so
   far) and `CAP_USD`.
2. `python3 stockpy_api_batchreview<N+1>.py plan` prints request count,
   bundle sizes and the **worst-case** cost. Proceed only if the worst case is
   under `CAP_USD` **and** under the credit the operator has left. The operator
   doesn't want to owe anything: if the money isn't there, shrink the plan
   (fewer lenses, a smaller per-bundle character cap, fewer PRs) or switch to
   2b. Tell the operator the planned worst case before submitting.
3. `submit`, then `status` until it ends (usually well under an hour; poll
   sparingly), then `collect`, which writes `findings_detail.md` and the
   actual cost. Update the running spend total wherever the session tracks it.

How the script keeps cost down: one bundle per PR (the squash diff plus the
current full text of each non-test file it touched, smallest files first, up
to the cap) carries a 1-hour prompt-cache breakpoint, so the second lens
reads the bundle at about 5% of the input price. The Batches API halves the
rest. The lenses are **defects** (wiring + correctness/honesty) and **speed**.

## 2b. In-session fallback

Without API budget, spawn reviewer subagents (within the session's agent cap), one per PR or
small group of PRs. Give each one the diff
plus the current file paths and the same two lenses. Ask for findings with
file:line, the concrete input/state and the wrong outcome, and say that an
empty list is a fine answer. Pick the model per CLAUDE.md's "Model tier per
subagent" rule (Agent Workflow section): set `model` on every subagent, start
reviewers on Sonnet (`model: sonnet`; first-pass code review is listed there),
and re-run a piece on Opus only if the Sonnet agent stalls or returns shallow
work. Say in chat which tier you chose and why. Don't start on Opus "to be
safe".

## 3. Verify before you fix

Container work: read the code and run tests in the cloud container, not on the
Mac.

Model findings include false positives: an issue already fixed on main, a
misread of a guard, a style point dressed up as a bug. For each finding:

- Open the cited code **on current main** and trace the claimed input to the
  claimed wrong outcome. If you can, write the failing test first; it's the
  best proof.
- Classify each one: **important** (wrong money/paper behavior, a fail-open
  safety path, a fabricated value, a crash), **minor** (wrong label, a slow
  path, an edge case with no live effect today), or **not a bug** (say why
  in one line).
- Ask the operator only about findings whose fix changes paper/real-money
  behavior in a way they haven't approved, or whose right answer is a
  method choice. Give options with a recommendation.

## 4. Fix in one PR

Branch `batch-review-<N>-fixes` (container worktree). For each verified
finding: the fix, a test that fails before and passes after, and a row in
`docs/known_issues/batch_review_<N>_fixes_<YYYY>_<MM>.md`. The Testing health
strip (`pilots/testing_health.py::batch_review`) parses that doc, so keep its
format exactly (compare `batch_review_13_fixes_2026_11.md`):

- H1 `# Batch review N fixes (YYYY-MM-DD)`.
- An opening paragraph containing the phrase `raised N findings` (review 13:
  "...PRs #1561-#1566 and #1572-#1576 raised 19 findings (br001-br019)").
- One table row per finding, starting `| brNNN |` (three or more digits).
  Review 13's tables use the columns `Id | Where | What was wrong | Fix`;
  follow that. Findings left open or turned into follow-ups still get a row.
- The last line is the footer
  `<!-- batch-review: raised=N fixed=N open=N -->`
  (`docs/known_issues/README.md` requires it from review 14 on; without it the
  strip shows the open count as "—", never 0).

Then add a row at the top of
`docs/known_issues/README.md`, plus the
`.claude/batch_review_<N>_fixes_{implementation_plan,task,walkthrough}.md` artifacts. Findings that
need their own design become task cards (`spawn_task`, a standalone prompt
with file paths and the finding text) and are named as follow-ups in the
known-issues doc. Then `merge-pr-flow` (runtime tier: targeted tests +
`local_ci --profile quick`; container) and `deploy-and-verify` (Mac).

## 5. Report

Tell the operator: which PRs were reviewed, real cost against the cap (and
remaining credit), findings by class (important / minor / not a bug),
what was fixed and merged (PR link), what became a follow-up, and the live sha
with its four-count check. There is nothing to reset: the next review
comes after about 5 more runtime merges, counted from `git log` after this
review's reviewed set (step 1).
