---
name: deploy-and-verify
description: >-
  Deploy merged main to the live Stockpy checkout on the operator's Mac and
  prove the daemon still works: fast-forward, rebuild the webapp if it
  changed, wait for an idle daemon, restart the launchd stack, run one cycle,
  then check that the four closed-trade counts agree with 0 unverified
  closes. Use this after ANY runtime PR merges (anything beyond docs,
  `.claude/` or tests), when the operator says "restart the daemon",
  "deploy" or "pull it onto the Mac", after merging another session's PR,
  and before telling the operator a fix is live: a merge is not live until
  the daemon has restarted on it. A pure health question ("is the daemon
  OK?") does NOT deploy anything: use its read-only health check section.
---

# Deploy and verify

A merge changes `main` on GitHub. The live system is the checkout at
`/Users/kevinlee/Stockpy-live` on `kevins-mac-mini`, run by the launchd job
`com.investyo.stack` (the orchestrator daemon). The daemon imports its code
once at start-up, so a merged fix is not live until the checkout has been
fast-forwarded **and** the daemon restarted. The operator relies on "deployed"
meaning that, so never say a change is live before this skill has finished.

Everything below runs **on the Mac** (`_host: kevins-mac-mini`, zsh, from the
checkout root). Each Mac command is capped at 10 minutes, which is why the
script runs one phase per call.

## Health check only ("is the daemon OK?")

Read-only. Do not pull, restart or trigger a cycle for this. On the Mac:

1. `curl -s http://127.0.0.1:8601/health` should answer
   `{"status":"ok","daemon_alive":true}` (Control API,
   `api/control_api.py`; `daemon_alive: false` means the API is up with no
   daemon attached). `curl -s http://127.0.0.1:8602/health` should answer
   `{"status":"ok"}` (Pilots API liveness only; it says nothing about the
   daemon).
2. The last finished cycle:
   `grep "Daemon memory (after run" ~/.stockpy_local/logs/investyo.log | tail -1`
   (logged by `desktop/daemon_runtime.py`). Its time should be within about
   one interval of now during 04:00-20:00 ET on a weekday.
3. No `ERROR` or `Traceback` lines in `investyo.log` since that line (or
   since the last restart).

Report what you saw with times; if any of the three fails, say which and stop
(`incident-triage` is the next step), do not restart on your own.

## Before you start

1. **Review what you are about to deploy.** If you didn't write the merged PR
   (another session's, or a task card's), read its diff first
   (`git diff <old>..origin/main -- <files>`). You are the last check before
   it trades paper money. Look for the usual failure classes: a fail-open
   safety check, NaN passing a comparison, a missing value written as 0.
2. **Never deploy around an unknown local edit.** The script refuses if the
   checkout isn't on `main` or has uncommitted changes. Don't stash (a
   repo-wide rule: `refs/stash` is shared by every worktree) and don't
   discard anything. Report it to the operator: it may be their work.
   The one known exception today is the operator's own edit to
   `ml/registry.yaml`: pass `--allow-dirty ml/registry.yaml` to `pull`. The
   script then keeps the edit and still refuses (merging nothing) if the
   incoming commits change that file. Never add a path to `--allow-dirty`
   just to get past a refusal; ask first.
3. **Pick the gap between cycles.** The daemon runs hourly, 04:00–20:00 ET on
   weekdays. Find the last finished cycle with
   `grep "Daemon memory (after run" ~/.stockpy_local/logs/investyo.log | tail -1`,
   and the next one from the restart's "first interval wait" line. Deploy right
   after a cycle ends (a warm cycle takes ~10 minutes: the 12:08 ET cycle on
   2026-12-01 logged its "after run" line at 12:17). The Mac and the cloud
   container agree on UTC (checked 2026-12-01), but the Mac logs in ET. A
   background wait loop in the container is killed at its default 30-minute
   limit, so give it an explicit longer `timeout` when it waits for a cycle.

4. **Not around the Robinhood login.** The daemon starts the day's
   Robinhood device-approval login at `ROBINHOOD_SCHEDULED_LOGIN_TIME_ET`
   (default `08:40`, `settings.py`; the live deployment runs with
   `ROBINHOOD_SCHEDULED_LOGIN_ENABLED=true`, see CLAUDE.md). It claims the day
   before prompting, so a restart inside the window can lose the approval
   watcher and will not prompt a second time that day
   (`desktop/daemon_runtime.py::maybe_run_scheduled_robinhood_login`). Don't
   restart between about 08:35 and 08:55 ET; wait, or ask the operator. If the
   operator changed the setting, use their time instead.

## The four phases

```bash
.venv/bin/python .claude/skills/deploy-and-verify/scripts/deploy_verify.py pull --allow-dirty ml/registry.yaml
.venv/bin/python .claude/skills/deploy-and-verify/scripts/deploy_verify.py restart
.venv/bin/python .claude/skills/deploy-and-verify/scripts/deploy_verify.py cycle
.venv/bin/python .claude/skills/deploy-and-verify/scripts/deploy_verify.py counts
```

Optional flags (`pull` only; any other phase refuses them):

- `--allow-dirty PATH` as above.
- `--force-build` runs the webapp build even when nothing new was pulled.
  Use it when a previous `pull`'s build failed or a restart was skipped:
  re-running a plain `pull` says "already at ..." and redoes nothing (it
  prints a warning saying so).

`pull` also prints a loud `DEPENDENCIES CHANGED` line when a
`requirements*.txt` changed. Stop there: the new packages must be installed on
the Mac before the restart, and installing is the operator's call, so ask.
It counts a restart as needed for any changed path that is not `*.md` and not
under `tests/`, `.claude/`, `legacy/` or `docs/` (not only `.py`).

Run them in order, each as its own Bash call with a 600000 ms timeout. Each
phase exits 0 on success, 1 when a check failed, 2 when it refused to act.
Stop at the first non-zero exit and report it. Don't push past it.

| Phase | What it does | Why |
|---|---|---|
| `pull` | `git fetch`, `merge --ff-only origin/main`; prints the commits pulled and whether runtime/webapp files changed; when `webapp/` changed, builds with `scripts/build_webapp_prod.sh` (fetch is capped at 120 s and the build at 420 s so the call fits the Mac's 10-minute limit) | `--ff-only` means the live checkout never gets a merge commit of its own. The PWA is served from `webapp/dist`, so a webapp change isn't visible until it's rebuilt. Use the prod script, not a bare `npm run build`: the bare build silently ships **mock data** unless `webapp/.env.production.local` sets `VITE_USE_MOCK=false`, and the script refuses that. It's the one webapp build allowed on the 16 GB Mac (no suites, no parallel builds). The script writes `webapp/.env.production.local` (the Vite production env, not the protected `.env`) only when that file is missing, generating it from `tailscale status`; an existing file is never overwritten, and the build refuses unless it sets `VITE_USE_MOCK` to false. It is git-ignored (`webapp/.gitignore`: `*.local`), so it never trips the dirty-checkout refusal; leave it alone |
| `restart` | waits up to 4 min for a live daemon (`daemon_alive`) with `is_running` false (a detached daemon never counts as idle or up), then `launchctl kickstart -k gui/<uid>/com.investyo.stack`, waits for the Control API, then checks that every API port (8601–8604) is held by a process started by this restart, polling up to 60 s for a port that has not bound yet (the Pilots API on 8602 binds a few seconds after the Control API). A port still empty after that prints a loud `!!! port N: NO LISTENER` line but does not change the exit code; a port held by an old process exits 1 | A restart in the middle of a cycle abandons it: orders mid-flight, half-written state. `get_status()` can briefly return `None` after a restart, which the script treats as "not up yet". A standalone uvicorn left over from `launch_webapp.command` survives a stack restart and keeps serving the **old** code on its port. The script reports it; ask the operator before killing anything that isn't clearly a leftover |
| `cycle` | `trigger_run()` (a 409 attaches to the running cycle), then polls `get_run_status` until `succeeded`/`failed` (up to 9 min) | A clean import isn't proof. One full cycle exercises every step (data, forecasts, advisory, paper broker, sleeves, lab) on the new code. Typical: 250–480 s. If it hits the 9-minute wait, run `cycle` again; it attaches to the same run |
| `counts` | prints the four closed-`main_pipeline` trade counts and `unverified_closes`; exit 1 unless all four agree and unverified = 0 | See below |

**`cycle` costs a full FMP pull.** An extra manual cycle downloads quotes,
news and fundamentals again (about 860 calls / 1.4 MB warm, much more cold),
which works against the "no double pulling" rule. When the next timed cycle
is less than ~30 minutes away, skip `cycle` and instead confirm the timed
cycle finished cleanly on the new code: its "Daemon memory (after run" line,
no `ERROR`/`Traceback` lines since the restart, and `/health` on port 8602.
Run `cycle` when the fix must be proven now or the next cycle is far off.

If `pull` says "restart needed: no" (docs or tests only), skip `restart` and
`cycle`. Still run `counts` if anything under `data/`, `execution/` or
`transactions_store.py` moved.

## Why four counts

The paper track record (the number that ended the feature freeze and gates
the operator's go-live decision) is computed by four independent readers:

1. `scripts/feature_freeze_status.py --json` → `closed_pipeline_trades`
2. `main_orchestrator._model_paper_closed_count()`: what the daemon itself uses
3. `group_round_trips_df(filter_model_trades(TransactionsStore().closed_trades_df()))` (both in
   `execution.model_trade_policy`): what Kelly sizes from. One position round trip is one
   trade: an exit the paper participation cap split into two fills is two rows in the
   ledger, so counting raw rows reads one high (a false DISAGREE, 2026-12-08)
4. `pilots.paper_outcomes.compute_paper_outcomes()` → `main_pipeline` `n_closed`: what the PWA shows

Each one filters out sleeves, shadow legs, lab trades, manual and excluded
trades on its own. They have drifted apart before when a change taught one
filter about a new sleeve id and missed the others. Agreement is cheap
evidence that nothing leaked into, or fell out of, the track record. A
disagreement or any unverified close is a stop: don't merge more runtime
PRs. Find which reader is out of step, and tell the operator.

## Report

Tell the operator, in this shape (fill in real numbers, never estimates):

```
Deployed <old9> → <new9> (<n> commits: #A, #B). Webapp rebuilt: yes/no.
Daemon restarted; cycle <run_id8> succeeded in <s> s.
Counts: <n> × 4 agree, 0 unverified.
```

Add anything unusual, e.g. "the cycle attached to a running one" or "the
build printed a warning". Record the new live sha wherever the session tracks
deployments: the next deploy diffs against it.

## Don't

- Restart while a cycle runs, or kill the daemon by PID. Use `kickstart -k`
  through the script.
- Touch `.env`, the runtime flags store, `DAEMON_AGENTIC_QUEUE_MODE`, Robinhood
  or credentials. A deploy never changes a setting. If a PR says
  "Defaults changed", the defaults change through the merged code, not by
  hand.
- Run the full test suite, `make local-ci` or extra webapp builds on the Mac
  (16 GB; `docs/known_issues/mac_mini_ram_exhaustion_2026_11.md`). Tests run
  in a cloud container before the merge.
- Use `claude -p` or install LaunchAgents on the Mac.
