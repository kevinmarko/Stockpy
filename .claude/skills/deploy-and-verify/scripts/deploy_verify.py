#!/usr/bin/env python3
"""Deploy main to the live checkout and prove the daemon still works.

Run from the live checkout's root with its own interpreter, one phase per call
(each phase finishes well inside the Mac's 10-minute command cap):

    .venv/bin/python .claude/skills/deploy-and-verify/scripts/deploy_verify.py pull
    .venv/bin/python .claude/skills/deploy-and-verify/scripts/deploy_verify.py restart
    .venv/bin/python .claude/skills/deploy-and-verify/scripts/deploy_verify.py cycle
    .venv/bin/python .claude/skills/deploy-and-verify/scripts/deploy_verify.py counts

pull     fetch origin, fast-forward main only, rebuild the webapp when webapp/
         changed. Refuses a non-main branch and any uncommitted change except a
         path named with --allow-dirty that the incoming commits leave alone
         (never stashes). --force-build runs the webapp build even when
         nothing new was pulled (use it after a failed build or a skipped
         restart: a re-run of `pull` otherwise sees "already at" and does
         nothing). Prints a loud line when requirements*.txt changed.
restart  wait for the daemon to go idle (alive and not running a cycle),
         `launchctl kickstart -k` the stack, wait for the Control API to
         answer again with a live daemon, then poll up to 60 s for every API
         port (8601-8604) to be held by a process started by this restart. A
         port still empty after that prints a loud "!!! ... NO LISTENER" line
         (exit code unchanged: 0); a port held by an old process exits 1.
cycle    trigger one cycle (a 409 attaches to the running one) and wait for
         it to finish; prints its state, duration and error.
counts   the four closed-trade counts plus unverified closes (reads the
         trades ledger read-only); exit 1 if the counts disagree or any close
         is unverified.

Paper only: nothing here touches .env, runtime flags, queue mode, Robinhood or
credentials. Exit codes: 0 ok, 1 check failed, 2 refused / could not run.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[4]
if not (REPO / "main_orchestrator.py").is_file():
    print(f"refused: {REPO} is not the Stockpy repo root", file=sys.stderr)
    sys.exit(2)
sys.path.insert(0, str(REPO))
os.environ.setdefault("NO_VENV_REEXEC", "1")

STACK_LABEL = "com.investyo.stack"
IDLE_WAIT_S = 240
UP_WAIT_S = 120
CYCLE_WAIT_S = 540
# After the Control API answers, each API port may bind a few seconds later
# (the Pilots API on 8602 did, on 2026-12-03). restart worst case: IDLE 240 +
# UP 120 + this 60 + a few seconds of lsof/ps stays under the Mac's 600 s cap.
LISTENER_WAIT_S = 60
LISTENER_POLL_S = 2
PORTS = ("8601", "8602", "8603", "8604")
FETCH_TIMEOUT_S = 120
# The Mac caps one command at 600 s. pull = fetch + (optional) build, so keep
# FETCH_TIMEOUT_S + BUILD_TIMEOUT_S <= 540 s (60 s left for git and printing).
BUILD_TIMEOUT_S = 420
# Paths that never need a daemon restart (docs, tests, agent config, archive).
NO_RESTART_PREFIXES = ("tests/", ".claude/", "legacy/", "docs/")
TERMINAL = {"succeeded", "failed"}  # desktop/daemon_runtime.py::RunState: queued, running, succeeded, failed


def _git(*args: str, timeout: int = 60) -> str:
    out = subprocess.run(["git", "-C", str(REPO), *args], check=False, capture_output=True, text=True, timeout=timeout)
    if out.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {out.stderr.strip()}")
    return out.stdout.strip()


def _status() -> dict:
    from shared import daemon_client as d

    try:
        return d.get_status() or {}
    except Exception as exc:  # noqa: BLE001 -- the API can be down mid-restart
        return {"_error": str(exc)}


def _daemon_up(s: dict) -> bool:
    """True when /status answered AND reports a live daemon. api/control_api.py
    answers ``{"daemon_alive": False}`` (no ``is_running`` key) when the API
    process is up but no daemon is attached: that must never read as idle/up."""
    return bool(s) and "_error" not in s and bool(s.get("daemon_alive"))


def _needs_restart(path: str) -> bool:
    return not path.endswith(".md") and not path.startswith(NO_RESTART_PREFIXES)


def _is_requirements(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return name.startswith("requirements") and name.endswith(".txt")


def _build_webapp() -> int:
    # build_webapp_prod.sh, not a bare `npm run build`: a bare build silently
    # ships MOCK data unless webapp/.env.production.local sets
    # VITE_USE_MOCK=false; the script refuses that (docs/RUNBOOK.md §0.2). It
    # may also write that file (from `tailscale status`) when it is missing.
    print("building webapp (scripts/build_webapp_prod.sh)")
    try:
        b = subprocess.run(["bash", str(REPO / "scripts" / "build_webapp_prod.sh")],
                           check=False, capture_output=True, text=True, timeout=BUILD_TIMEOUT_S, cwd=str(REPO))
    except subprocess.TimeoutExpired:
        print(f"webapp build TIMED OUT after {BUILD_TIMEOUT_S}s: do not restart until it is fixed")
        return 1
    tail = (b.stdout + b.stderr).strip().splitlines()[-5:]
    print("\n".join("  " + t for t in tail))
    if b.returncode != 0:
        print("webapp build FAILED: do not restart until it is fixed")
        return 1
    return 0


def phase_pull(allow_dirty: tuple[str, ...] = (), force_build: bool = False) -> int:
    branch = _git("rev-parse", "--abbrev-ref", "HEAD")
    if branch != "main":
        print(f"refused: the live checkout is on {branch!r}, not main")
        return 2
    # The operator keeps known local edits in the live checkout (e.g.
    # ml/registry.yaml). They are allowed only when named with --allow-dirty
    # AND the incoming commits do not touch them, so a fast-forward can never
    # overwrite or conflict with them. Anything else dirty is refused.
    # `diff --name-only HEAD` (staged + unstaged, tracked files) has no status
    # prefix to parse; _git() strips output, which would eat a porcelain one.
    dirty_paths = [p for p in _git("diff", "--name-only", "HEAD").splitlines() if p.strip()]
    unexpected = [p for p in dirty_paths if p not in allow_dirty]
    if unexpected:
        print("refused: the live checkout has uncommitted changes (never stash; ask the operator):\n  "
              + "\n  ".join(unexpected) + "\n(pass --allow-dirty PATH only for a known operator edit)")
        return 2
    old = _git("rev-parse", "HEAD")
    _git("fetch", "-q", "origin", "main", timeout=FETCH_TIMEOUT_S)
    new = _git("rev-parse", "origin/main")
    if old == new:
        print(f"already at {old[:9]}; nothing to pull")
        print("WARNING: this does not mean the checkout is deployed. If a previous pull's webapp build failed, "
              "or a restart was skipped or not run yet, nothing here redid it: run the build "
              "(`pull --force-build`) and/or `restart` explicitly.")
        if force_build:
            print("--force-build: building the webapp although nothing new was pulled")
            return _build_webapp()
        return 0
    if dirty_paths:
        incoming = set(_git("diff", "--name-only", old, new).splitlines())
        clash = [p for p in dirty_paths if p in incoming]
        if clash:
            print("refused: the incoming commits change a file with local edits: " + ", ".join(clash)
                  + "\nask the operator how to reconcile it; nothing was merged")
            return 2
        print("kept local edits (not touched by the incoming commits): " + ", ".join(dirty_paths))
    try:
        _git("merge", "-q", "--ff-only", "origin/main")
    except RuntimeError as exc:
        print(f"refused: not a fast-forward ({exc}); the live checkout has local commits")
        return 2
    changed = _git("diff", "--name-only", old, new).splitlines()
    webapp = [p for p in changed if p.startswith("webapp/")]
    # Anything that is not a .md file or under tests/, .claude/, legacy/, docs/
    # can change what the daemon runs (code of any extension, config, yaml,
    # requirements): restart for it.
    runtime = [p for p in changed if _needs_restart(p)]
    print(f"pulled {old[:9]} -> {new[:9]}: {len(changed)} files, {len(runtime)} need a restart "
          f"(not .md, not tests/.claude/legacy/docs), {len(webapp)} under webapp/")
    for line in _git("log", "--oneline", f"{old}..{new}").splitlines():
        print("  " + line)
    reqs = [p for p in changed if _is_requirements(p)]
    if reqs:
        print("!!! DEPENDENCIES CHANGED (" + ", ".join(reqs) + "): install them on the Mac before restarting "
              "(the restart would import against the old environment). Stop and ask the operator.")
    if webapp or force_build:
        print("webapp changed: " if webapp else "--force-build: ", end="")
        if _build_webapp() != 0:
            return 1
    print("restart needed: " + ("yes (runtime or webapp changed)" if runtime or webapp else "no (docs/tests only)"))
    return 0


def phase_restart() -> int:
    t0 = time.time()
    while time.time() - t0 < IDLE_WAIT_S:
        s = _status()
        if _daemon_up(s) and not s.get("is_running"):
            break
        time.sleep(10)
    else:
        print(f"refused: daemon still busy, detached (daemon_alive false) or unreachable after {IDLE_WAIT_S}s; "
              f"try again after this cycle")
        return 2
    print(f"idle after {int(time.time() - t0)}s; restarting {STACK_LABEL}")
    k = subprocess.run(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{STACK_LABEL}"],
                       check=False, capture_output=True, text=True, timeout=60)
    if k.returncode != 0:
        print(f"kickstart failed: {k.stderr.strip()}")
        return 1
    t1 = time.time()
    while time.time() - t1 < UP_WAIT_S:
        time.sleep(5)
        s = _status()
        if _daemon_up(s):
            print(f"daemon answering after {int(time.time() - t1)}s; running code {_git('rev-parse', '--short', 'HEAD')}")
            return _check_fresh_listeners(int(time.time() - t1) + 30)
    print(f"daemon did not answer within {UP_WAIT_S}s of the restart: check launchctl list | grep investyo")
    return 1


def _etime_seconds(etime: str) -> int:
    """`ps -o etime=` ([[dd-]hh:]mm:ss) as seconds."""
    days, _, rest = etime.strip().rpartition("-")
    parts = [int(p) for p in rest.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    return int(days or 0) * 86400 + parts[0] * 3600 + parts[1] * 60 + parts[2]


def _listening_owners() -> dict:
    """{port: pid} for every TCP listener on 8601-8604 (one lsof call)."""
    lsof = subprocess.run(["lsof", "-nP", "-iTCP:8601-8604", "-sTCP:LISTEN", "-Fpn"],
                          check=False, capture_output=True, text=True, timeout=30)
    owners: dict = {}
    pid = None
    for line in lsof.stdout.splitlines():
        if line.startswith("p"):
            pid = line[1:]
        elif line.startswith("n") and pid:
            owners[line.rsplit(":", 1)[-1]] = pid
    return owners


def _process_age_s(pid: str) -> int:
    """Seconds since `pid` started, or -1 when ps cannot say."""
    et = subprocess.run(["ps", "-o", "etime=", "-p", pid], check=False, capture_output=True, text=True,
                        timeout=10).stdout
    return _etime_seconds(et) if et.strip() else -1


def _check_fresh_listeners(max_age_s: int, *, probe=_listening_owners, age_of=_process_age_s,
                           clock=time.monotonic, sleep=time.sleep,
                           wait_s: float = LISTENER_WAIT_S, poll_s: float = LISTENER_POLL_S) -> int:
    """Every API port (8601-8604) must be served by a process started by this
    restart. A standalone uvicorn left from launch_webapp.command survives a
    stack restart and keeps serving the OLD code on its port.

    The Control API (8601) answers before the Pilots API (8602, hosted in the
    daemon process) has bound, so a port with no listener is polled for up to
    ``wait_s`` before it is reported. A port already held (even by an old
    process) ends its own wait: staleness is judged by age, never waited out.
    A listener still missing after the wait prints a loud line but keeps the
    exit code (0): this check has never failed a restart for a missing port."""
    t0 = clock()
    owners = probe()
    while any(port not in owners for port in PORTS):
        left = wait_s - (clock() - t0)
        if left <= 0:
            break
        sleep(min(poll_s, left))
        owners = probe()
    waited = clock() - t0
    if waited >= 1:
        print(f"  waited {int(waited)}s for the API ports to bind")
    # A fresh process may have started as late as the end of the wait.
    limit = max_age_s + int(waited)
    stale = []
    missing = []
    for port in PORTS:
        p = owners.get(port)
        if p is None:
            missing.append(port)
            continue
        age = age_of(p)
        print(f"  port {port}: pid {p}, up {age}s")
        if age < 0 or age > limit:
            stale.append(port)
    for port in missing:
        print(f"!!! port {port}: NO LISTENER after {int(wait_s)}s of waiting: that API did not come up "
              f"(check the daemon log and `curl http://127.0.0.1:{port}/health`)")
    if stale:
        print(f"STALE listener(s) on {', '.join(stale)}: an old process is serving old code. Ask the operator "
              f"before killing anything that isn't clearly a leftover launch_webapp.command uvicorn.")
        return 1
    return 0


def phase_cycle() -> int:
    from shared import daemon_client as d

    r = d.trigger_run()
    run_id = r.run_id or r.existing_run_id
    if not run_id:
        print(f"trigger refused: ok={r.ok} error={r.error} kill_switch={r.kill_switch_reason}")
        return 1
    print(("attached to running cycle " if r.existing_run_id else "triggered cycle ") + run_id)
    t0 = time.time()
    st: dict = {}
    while time.time() - t0 < CYCLE_WAIT_S:
        time.sleep(15)
        st = d.get_run_status(run_id) or {}
        if str(st.get("state", "")).lower() in TERMINAL:
            break
    else:
        print(f"still running after {CYCLE_WAIT_S}s: run `cycle` again to keep waiting (it attaches)")
        return 1
    state = str(st.get("state")).lower()
    print(f"cycle {run_id}: state={state} duration={st.get('duration_seconds')}s error={st.get('error')}")
    return 0 if state == "succeeded" else 1


def kelly_basis_count(closed_trades_df) -> int:
    """Reader 3: closed main_pipeline trades on Kelly's own basis, i.e. allowlisted
    model trades (``filter_model_trades``) with each position's partial closes merged
    into one round trip (``group_round_trips_df``), as ``sizing/kelly.py`` samples them.
    Counting raw rows instead put this reader one ahead whenever an exit filled in two
    pieces (2026-12-08: CRAC's pre-market stop capped by ext_adv_participation, 72 vs
    71 x 3), a false DISAGREE."""
    from execution.model_trade_policy import filter_model_trades, group_round_trips_df

    return len(group_round_trips_df(filter_model_trades(closed_trades_df)))


def phase_counts() -> int:
    counts: dict = {}
    ff = subprocess.run([sys.executable, str(REPO / "scripts" / "feature_freeze_status.py"), "--json"],
                        check=False, capture_output=True, text=True, timeout=180, cwd=str(REPO))
    try:
        counts["feature_freeze_status"] = json.loads(ff.stdout).get("closed_pipeline_trades")
    except ValueError:
        counts["feature_freeze_status"] = None
    import main_orchestrator as mo
    from data.paper_account_store import PaperAccountStore
    from pilots.paper_outcomes import compute_paper_outcomes
    from transactions_store import TransactionsStore

    counts["main_orchestrator"] = mo._model_paper_closed_count()
    counts["transactions_store"] = kelly_basis_count(TransactionsStore(readonly=True).closed_trades_df())
    mp = [s.get("n_closed") for s in compute_paper_outcomes().get("strategies", [])
          if s.get("strategy_id") == "main_pipeline"]
    counts["paper_outcomes"] = mp[0] if mp else None
    unverified = len(PaperAccountStore(readonly=True).unverified_closes())
    for k, v in counts.items():
        print(f"  {k:<22} {v}")
    print(f"  {'unverified_closes':<22} {unverified}")
    values = set(counts.values())
    ok = len(values) == 1 and None not in values and unverified == 0
    print("counts AGREE" if ok else "counts DISAGREE or unverified closes: stop merging and investigate")
    return 0 if ok else 1


PHASES = {"pull": phase_pull, "restart": phase_restart, "cycle": phase_cycle, "counts": phase_counts}

if __name__ == "__main__":
    args = sys.argv[1:]
    allow: list[str] = []
    force_build = "--force-build" in args
    if force_build:
        args.remove("--force-build")
    while "--allow-dirty" in args:
        i = args.index("--allow-dirty")
        if i + 1 >= len(args):
            print("--allow-dirty needs a path")
            sys.exit(2)
        allow.append(args[i + 1])
        del args[i:i + 2]
    if len(args) != 1 or args[0] not in PHASES or ((allow or force_build) and args[0] != "pull"):
        print(__doc__)
        sys.exit(2)
    sys.exit(phase_pull(tuple(allow), force_build) if args[0] == "pull" else PHASES[args[0]]())
