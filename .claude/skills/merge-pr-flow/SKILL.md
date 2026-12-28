---
name: merge-pr-flow
description: >-
  Take a Stockpy pull request from "ready" to merged and synced: rebase it on
  origin/main in its own worktree, resolve conflicts (append-only docs keep
  both sides, via the bundled script), run the tiered pre-merge gate and paste
  its result, push with a lease, mark it ready and squash-merge it with
  `gh api` pinned to the verified sha, then sync the local and live checkouts.
  Use whenever you merge a PR in this repo (your own, another session's or
  a task card's), when a PR is behind or conflicting, when the operator
  says "merge it", "merge PRs as they come", "rebase and merge", or before
  merging held PRs in a set order (e.g. the paper-lab PRs after the nightly
  pass). Also covers which commands the repo's hooks block and how to split
  them.
---

# Merge a PR the Stockpy way

The repo has no remote CI: `.github/workflows/` was deleted on purpose. Your
local gate run **is** the evidence the PR is safe, so the order below is built
so that the commit you tested is exactly the commit that merges.

GitHub access is REST only: `gh api ...`. GraphQL is refused, so `gh pr view`,
`gh pr merge` and `gh pr create` fail. Owner/repo is `kevinmarko/Stockpy`.

## 0. May this merge now?

Check these before spending time on a rebase:

- **Nightly is green.** On the Mac (`_host: kevins-mac-mini`):
  `cat ~/.stockpy_local/logs/nightly_ci/last_status` should contain `exit=0`
  (the line is `<stamp> exit=<rc> log=<path>`). `exit=deferred` means the
  nightly's memory precheck never passed (low free memory, memory pressure or
  another heavy job) and **nothing ran**: it is not red, but it is not a green
  run either (`scripts/nightly_local_ci.sh`). Treat it as "unknown", look at
  the previous night's `exit=` in the older `nightly_ci_*.log` files, and tell
  the operator the nightly did not run rather than merging as if it had
  passed. Never rerun it yourself on the 16 GB Mac.
  If a second Mac runs the nightly (RUNBOOK §5.1b), its result is in
  `~/.stockpy_local/logs/nightly_ci/other_mac_report.json` on the mini
  (`result`, `finished_at`, `head`); use the newest of the two that really ran.
  The repo rule: a red nightly is fixed first, before more **runtime** PRs
  merge. Docs/tests-only PRs, and the PR that fixes the nightly, may still
  merge. If it's red, read the `FAILED` lines in
  `~/.stockpy_local/logs/nightly_ci/latest.log` and fix or hand off that
  first.
- **No hold.** Some PRs wait on an event: the paper-lab PRs wait for the
  02:30 ET lab pass (see the `paper-lab-group` skill), and a study's code waits
  for its pre-registration. Respect a hold the operator or the plan set, and
  respect a stated merge order.
- **Operator approval where required.** Real-money / live-execution changes
  (Robinhood queue sizing or gating, `DANGEROUS_KEYS`), new capabilities
  (a new signal module, strategy, Pilot, screen, data source or ML model) and
  anything the operator said to hold need their explicit OK.
- **You've read the full diff.** Including another session's PR. Check that
  it does what its title says and nothing else.

## 1. Worktree and rebase

Container (cloud checkout under `/home/user`; the Mac is not involved until
`deploy-and-verify`):

```bash
git -C /home/user/Stockpy fetch -q origin main <branch>
git -C /home/user/Stockpy worktree add /home/user/wt-<slug> <branch>     # or reuse its worktree
ln -s /home/user/Stockpy/.venv /home/user/wt-<slug>/.venv
ln -s /home/user/Stockpy/webapp/node_modules /home/user/wt-<slug>/webapp/node_modules
cd /home/user/wt-<slug> && git rebase origin/main
```

The two symlinks matter. Without `webapp/node_modules`, `local_ci`'s webapp
steps fail in a way that looks like a code error.

**Conflicts.** List them with the bundled script (container):

```bash
python3 .claude/skills/merge-pr-flow/scripts/resolve_append_only.py --list
```

- **Append-only docs** (`docs/known_issues/README.md`,
  `docs/VALIDATION_STRATEGY_FIX_LOG.md`, study files' dated notes, the
  testing index, …): both sides added rows at the same place and both
  belong. Run the script on those paths: it keeps main's lines first, then
  yours, and refuses anything else. Re-read the result. For dated notes,
  check that the order is still chronological, and check the order for
  **newest-first** tables too (e.g. `docs/known_issues/README.md`, where a new
  row goes at the top): the script puts main's lines first and yours second,
  so move your row above main's if the table is newest-first. The script's
  `--allow-any` flag overrides its path allowlist; don't use it without the
  operator's OK.
- **Code, tests, registries:** resolve by hand, faithful to **both** sides'
  intent: keep main's new behavior and re-apply yours on top. Then say what
  the conflict was and how you resolved it, in the PR body. Never pick a
  side silently.

Then `git add <files by name>` and `GIT_EDITOR=true git rebase --continue`.

## 2. The tiered gate (run it, show it green)

Run in the container unless stated otherwise.

| The PR touches | Run |
|---|---|
| Docs, `.claude/`, comments, tests only | the changed/mapped `tests/test_<module>.py` (+ `tests/test_agent_docs_sync.py` for CLAUDE.md/AGENTS.md) |
| Runtime code (anything else) | those targeted tests **and** `.venv/bin/python scripts/local_ci.py --profile quick` |
| Shared test infra (`conftest.py`, `tests/_*.py`) or deps (`requirements*.txt`, `webapp/package*.json`) | the full `make local-ci`. Check the diff's file list for these *before* merging, including another session's PR: #1603 touched `conftest.py` and merged on the quick gate, so the full run had to happen after the fact |
| `webapp/src/` with a visible change | also a real browser check (`/verify-webapp`) |

Find the targeted tests from the diff: `tests/test_<module>.py` for each
changed module, the PR's own new tests, and the module's `test_<module>_*.py`
family. Run them in the cloud container, never as full suites on the Mac.
Long runs go in the background, so you can poll the output file.

Put the result in the PR: the `local_ci.py` table, the pytest pass count,
the sha you tested. "Should pass" is not evidence.

## 3. Push, update the body, ready, merge

All `git`/`gh api` commands here run in the container.

```bash
git push --force-with-lease=<branch>:<sha-the-remote-had> origin <branch>
```

The explicit lease only overwrites the remote if it still holds the sha you
rebased from. A bare `--force` would silently delete a commit someone else
pushed in the meantime.

A new PR (draft first; the body file uses the template headings from
`.github/pull_request_template.md` (Summary, Domain touched, Test plan) plus
Defaults changed and Operator notes):

```bash
gh api -X POST repos/kevinmarko/Stockpy/pulls -f title="<title>" -f head=<branch> -f base=main \
  -F draft=true -F body=@/path/to/body.md --jq '.number,.head.sha'
```

`-F body=@file` reads the file; never inline a long body in the command.
Check `gh api repos/kevinmarko/Stockpy/pulls/<N> --jq .mergeable_state`
before merging: `clean` or `unstable` is fine; `dirty` means conflicts, rebase;
`behind` means the base moved, rebase onto `origin/main` and re-run the gate;
`blocked` means a branch rule is unmet. In this repo that is usually a rule
still requiring CodeQL or the old workflow checks, which no push can satisfy
(CLAUDE.md, "no GitHub Actions, ever"): only the operator can remove it
(repo Settings → Rules). Say so once, and don't retry the merge until they
have.

```bash
gh api -X PATCH repos/kevinmarko/Stockpy/pulls/<N> -F body=@/path/to/body.md
gh api -X POST  repos/kevinmarko/Stockpy/pulls/<N>/ccr/ready_for_review      # if it's a draft
gh api -X PUT   repos/kevinmarko/Stockpy/pulls/<N>/merge -f merge_method=squash -f sha=<tested head sha>
```

- Add a **"Re-verified after rebase onto <main sha>"** section to the body,
  with the gate output. Keep the PR template headings. The body ends with
  the Claude Code footer and session URL. Say which defaults changed ("Defaults
  changed: none" is a valid answer), because a pull now changes paper behavior.
- `sha=` makes GitHub refuse the merge if the head moved after your test run.
  If it refuses, fetch, re-check what changed, re-run the gate and retry.
- Merge style is **squash**. Never merge with remote CI as evidence; there is
  none.

## 4. After the merge

1. Sync the local main checkout:
   `git -C /home/user/Stockpy fetch -q origin && git -C /home/user/Stockpy merge --ff-only origin/main`
   (the live Mac checkout is handled by `deploy-and-verify`).
2. **Runtime PR → run the `deploy-and-verify` skill.** It isn't live until the
   daemon restarts on it.
3. There is no stored backlog or counter for the batch review: its count is
   derived from `git log origin/main` since the last review's reviewed set
   (`batch-review` step 1). After about 5 runtime merges since then, run the
   `batch-review` skill.
4. Remove the worktree only when it is provably finished: merged, nothing
   unpushed (`git log origin/<branch>..<branch>` is empty), and no running
   agent still using it.

## Commands the hooks block (and how to split them)

A blocked command line runs **nothing**, including any heredoc in it, so
split instead of retrying:

- `git commit -a`, `--amend`, `--no-verify`, `-n`; `git add -A`, `-p`, `-f`, `.`:
  add files by name, make a new commit, never amend a published one.
- pytest's `-n 6` or `-p no:cacheprovider` on the **same line** as
  `git add`/`git commit` trips the same check. Run tests and git in separate
  Bash calls.
- `git stash`: forbidden (shared across worktrees). Use a WIP commit.
- The hooks read the **whole command text**, including heredocs, quoted
  strings and commit messages. A Python heredoc or a commit message that
  merely *mentions* a blocked command or flag is blocked too. Put such text
  in a file (Write tool) and reference the file (`git commit -F <file>`,
  `python3 <script>`).
- Writing a file named `.env` is hard-denied. Never create a `.env` symlink
  either.

Commit message trailer and PR footer: use the attribution lines the session's
system reminder gives. Never put a model ID (e.g. `claude-...`) in commits, PRs
or docs; the attribution trailer the session's system reminder gives is the
one exception.
