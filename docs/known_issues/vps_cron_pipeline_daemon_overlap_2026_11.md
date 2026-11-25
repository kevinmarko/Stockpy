# VPS: the daily cron cycle could run next to a daemon cycle (2026-11)

**Status:** Fixed in config (2026-11-25). Takes effect on a VPS/GCP host after
`sudo -u investyo crontab /opt/investyo/deploy/crontab.txt` (the setup scripts do this).

## What was wrong
`deploy/setup_vps.sh` and `deploy/setup_gcp_vm.sh` install both
`deploy/investyo-daemon.service` (the `OrchestratorDaemon`) and `deploy/crontab.txt`. The crontab's
`0 22 * * 1-5` job ran `main_orchestrator.py` directly and then `scripts/daily_briefing.py`. That job
was added on 2026-08-02 for cron-only deployments, where nothing else wrote `DailySignals`.

Nothing serializes the two processes:

- The daemon's single-flight run slot (`OrchestratorDaemon.trigger_run`, `POST /run` -> 409) is
  in-process state. No pidfile, `flock` or `fcntl` lock exists for the pipeline in
  `main_orchestrator.py`, `desktop/`, `pipeline/` or `execution/`. The only cross-process locks
  there are for the agentic cycle (`execution/agentic_cycle.py`, `agentic_inputs.py`) and the
  receipts store.
- The daemon's automatic timer runs inside the `ORCHESTRATOR_EXTENDED_HOURS_ONLY` window
  (04:00-20:00 ET). 22:00 UTC is 17:00 EST / 18:00 EDT, inside that window, and `POST /run`
  (webapp, MCP) is allowed at any hour.

So with `ORCHESTRATOR_INTERVAL_SECONDS > 0`, or after any manual trigger, both could run a full cycle
at the same time. In that case:

- **DB:** two writers of the same SQLite DB (`DailySignals`, forecast ledger, rule-shadow and sleeve
  rows, run history), each holding its own engines and caches.
- **`output/state_snapshot.json`:** both write it atomically, so the last one to finish wins. The
  file is not corrupted, but it is not one consistent cycle either.
- **Agentic queue:** with `DAEMON_AGENTIC_QUEUE_MODE=primary` (live since 2026-10-12) a standalone
  run is also a real queue writer. The queue-writer ownership token in `pipeline/agentic_queue.py` is
  a module global, so the two processes cannot see each other: both write `execution_queue.json` and
  the advisory source and send the summary push.
- **Paper orders:** `BrokerExecutionStep` and the sleeves trade only in regular US hours, so at
  22:00 UTC neither cycle places paper orders. A manual standalone run during market hours would
  overlap here as well: `make_client_order_id` buckets by 60 s, so two cycles minutes apart get
  different ids and both submit.
- **Vendors:** the FMP, EDGAR and GDELT throttles are per process, so two cycles double the request
  rate.

## Options considered
- **`flock -n` on the cron line:** this needs a lock that the daemon also takes. The daemon takes
  none, so it would mean new lock code in the daemon (orchestrator tier). Not chosen.
- **Don't install the pipeline line when the daemon unit is installed:** `ORCHESTRATOR_INTERVAL_SECONDS`
  defaults to `0` (on-demand only; `.env.example`), so on a default VPS this cron job is the only
  thing that runs a daily cycle. Dropping it would bring back the 2026-08-02 bug on daemon hosts.
  Not chosen.
- **Route the cron cycle through the daemon when one exists (chosen):** the daemon already
  serializes its own runs, so asking it for the cycle removes the second writer. No runtime code
  changes.

## Fix
`deploy/run_daily_pipeline.py` replaces the bare `main_orchestrator.py` in the cron line. The
`&& scripts/daily_briefing.py` chain is unchanged.

- **Daemon reachable (`GET /health`):** it calls `POST /run` and polls `GET /run/{id}/status` until
  the run ends. Exit 0 only on `succeeded`. A 409 attaches to the in-flight run if that run is a full
  cycle. A `data`/`metrics` sub-run is waited out and the trigger is retried.
- **`investyo-daemon` unit active or activating but the API not up yet:** it waits up to
  `--startup-wait-seconds` (300 s) for the API. It never starts a parallel standalone cycle next to a
  daemon that is booting.
- **No daemon (cron-only host, or no systemd):** it runs `main_orchestrator.py` as before, as a child
  process with the same exit code.
- **Daemon refuses (423 kill switch, 401/403 token, 503):** it exits 3 with no standalone fallback.
  The daemon is up, so a fallback would be exactly the overlap this fixes, and it would also bypass
  the kill switch. The digest is skipped for that day.
- The whole run is bounded by `--wait-seconds` (4 h, exit 4).

## Known gaps
- A daemon started by hand outside systemd that is still booting (API not answering yet) is not
  seen. The script then runs standalone, which is the same as before.
- With a daemon present, the cycle's log goes to the daemon's journal. `logs/pipeline.log` gets only
  this script's lines (trigger, run id, outcome).

## Tests
`tests/test_deploy_vps_config.py`: the cron line has no bare `main_orchestrator.py` and chains the
digest with `&&`, plus `run_daily_pipeline.main` against a scripted fake daemon client (trigger and
wait, failure, attach, sub-run retry, each refusal, no daemon, booting daemon, timeout). The script
was also run against a stub Control API over real HTTP (`ORCHESTRATOR_API_PORT` pointed at it):
trigger, three status polls, exit 0.
