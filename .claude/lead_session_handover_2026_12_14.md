# Stockpy lead session handover (2026-12-14)

This is the takeover plan and the handover for the next **Stockpy lead session**. The lead session runs
the live platform for the operator day to day. It:
- deploys merged code;
- verifies cycles;
- measures performance;
- fixes what it finds through PRs;
- keeps the handoff file current.

Read all of this before acting. The live, append-only log of everything done so far is on the operator's Mac at
`/Users/kevinlee/.stockpy_local/claude_session_handoff.md`. Read its last ~60 lines too.

## 0. First 15 minutes (startup ritual)

1. **Attach the Mac.** Call `list_computer_folders`, then `request_computer_folder` for
   `kevins-mac-mini` / `Stockpy-live`. The operator approves it on their side. Every live check runs there
   (`_host: kevins-mac-mini`, project `/Users/kevinlee/Stockpy-live`).
2. **Sync the cloud checkout:** `git fetch origin && git log --oneline -5 origin/main`. Compare it with the
   Mac's `git -C /Users/kevinlee/Stockpy-live log --oneline -1` and with the daemon's start time
   (`ps -o pid,lstart -p $(pgrep -f desktop.orchestrator_daemon)`). A merge is not live until the daemon has
   restarted on it.
3. **Health check, read-only:** use the `deploy-and-verify` skill's health-check section. It checks:
   - the last 3 cycles are COMPLETE (`cycle-profile --last 3`);
   - `deploy_verify.py counts` shows the four closed-trade counts AGREE with 0 unverified;
   - there are no new ERROR or Traceback lines in `~/.stockpy_local/logs/investyo.log`.
   **Known, normal lines you can ignore:**
   - the ABR `dividendYieldTTM` "percent" ERROR. FMP sends 127% where a fraction is expected; the code
     records NaN by design and does not guess.
   - the sentiment 60 s budget warning and the FMP analyst 40 s budget warning. Each defers some symbols to
     the next cycle; both happen daily.
4. **Append a dated line to the handoff file** saying you took over.

## 1. State at handover (Mon 2026-12-14, ~11:30 ET)

**What's live:**
- Daemon pid 79517, restarted Sun 2026-12-13 22:15:20 ET on `d37eb852`. That build includes #1709, #1710
  and #1711.
- Monday cycles 04:16, 05:16, 06:16, 07:16, 08:16, 09:16 and 10:16 completed.
- Counts AGREE at 137 x 4 (06:46 check), with 0 unverified.
- Cycles run hourly at about :16, from 04:00 to 20:00 ET on weekdays.

**PR #1712 (`lab-sleeve-exit-dust`): squash-merged 2026-12-14 at `0ad7b625`, NOT deployed.**
- The bug: at L5's 12-14 rebalance, CMCSA's exit left 9.99e-07 shares, which the lab planner's
  tolerances skipped forever.
- The fix: lab exits now sell the exact held quantity, and dust already held is sold.
- To go live it needs a daemon restart, and only with the operator's OK.
- After the restart, the live CMCSA dust closes at L5's next fill day (weekly, Monday 12-21). Check that
  the lab ledger then shows 50 L5 positions and no `abs(qty) < 0.001` row.
- Doc: `docs/known_issues/sleeve_exit_dust_zero_qty_2026_12.md` (follow-up section).

**L5 rebalance on 12-14** (first regular-hours cycle; the `lab_sleeves` step finished 10:37:00 after 232.6 s):
- 94 orders, all filled.
- 45 old names sold (`lab_rebalance`), 44 entries, 5 top-ups, OKLO left in band.
- Result: 50 real names, about $4,912 of the $5,000 arm. Lab cash $62,786.78.
- P&L is deliberately not reported: the lab no-peek rule.

**Bar store (#1709 and #1710, live in the daemon since 12-13 22:15):**
- Weekend and holiday bars are never served.
- The mismatch alert counts only full refetches; rule-1 upserts of the newest bar don't count.
- The **lab scheduler (02:30 ET, Tue–Sat) has not yet run on this code.** Its first pass is
  Tue 12-15 02:30 ET.

## 2. Scheduled checks (do these on time)

| When (ET) | What | How / expect |
|---|---|---|
| **Tue 12-15 ~03:35** | First lab-scheduler pass on #1709 and #1710 | Read `~/.stockpy_local/output/scheduled_lab_scheduler.out` and `.err`, plus the exit code. Expect one INFO line per bar job: "N newest-bar revisions upserted (rule 1); largest Close change X% (SYM variant date)". Expect **no** "FMP bar mismatch rate high" ERROR unless FMP really revised history beyond the newest bar; if it fires, read the job's numbers first. Record the largest Close-change values: after a few weeks they decide whether rule-1 revisions need a size threshold. |
| Every weekday morning | Health check (section 0, step 3) | Report only what changed. |
| **Mon 12-21, first regular-hours cycle (~10:16)** | L5 weekly rebalance, and the CMCSA dust exit if the dust-fix deploy happened | Read the lab ledger read-only (see "DB reads" below). Expect 50 L5 positions and no dust. |
| Before **2027-01-04** | L7 `--preview`; L3 and L4 first fills (L3 quarterly, L4 monthly) | Use the `paper-lab-ops` skill. Preview only, no hand-run scheduler. |

## 3. Open work, in priority order

1. **Deploy the dust fix** (needs the operator's explicit OK; never 08:35–08:55 ET).
   - Run `.venv/bin/python .claude/skills/deploy-and-verify/scripts/deploy_verify.py pull`, then
     `restart`, then `counts`, on the Mac.
   - Skip the `cycle` phase when a timed cycle is due within about 30 min: an extra cycle is a full FMP pull.
   - Then verify the next timed cycle.
2. **Batch review 29 is due.** Runtime PRs merged since review 28's set (#1692–#1700): #1583 (L2),
   #1703, #1704, #1709, #1710, #1711 and #1712, which is 7 (the threshold is about 5). Use the
   `batch-review` skill.
   - API budget: the last recorded figure was $284.28 of $314.92 before review 28 cost $6.22, so about
     $24 is left. Check the ledger in `~/stockpy_api_audit/` first.
   - Refuse any job estimated at $15 or more. With little budget left, the skill's in-session subagent mode
     (Sonnet reviewers) is the fallback.
3. **Re-run the 7 validations** whose windows ended 12-04 because of the weekend-bar defect: aroon,
   coppock, garch_vol_target, macd, relative_strength_xsec, rsi14, rsi2.
   - This is an admitted FMP job and a long-lived Mac job, so **ask the operator first**, and the operator
     starts it.
   - Command: `python -m scripts.refresh_validations --strategies <names> --workers 4`.
   - Then record the verdicts in `docs/VALIDATION_STRATEGY_FIX_LOG.md` (the 12-12 entry already notes the
     re-run is pending) and in each `docs/signals/<name>.md`.
4. **Triage three stale draft PRs** opened 12-03 by other sessions:
   - #1638 (L7 reuses stored /earnings rows);
   - #1633 (`paper_lab_ledger --status` quote-free, plus `--live-marks`);
   - #1632 (App.test.tsx order-dependence fixes).
   For each, check whether it is still needed against today's main. Rebase, gate and merge it, or tell the
   operator it is superseded. Don't take over someone else's PR without saying so.
5. **12-14 lab summary.** Use the `paper-lab-ops` skill; the no-peek rule applies (operations only: fills,
   cash, pauses, guard logs).
6. **Operator decisions still open** (remind them; don't act):
   - **UPS:** a brownout rebooted the Mac on 12-07; `pmset autorestart 1` is set.
   - **GDELT re-enable:** the source has been dead since November.
   - **Optional `pip uninstall tensorflow` in `.venv`:** CNN-LSTM is archived and the daemon maps no TF.
7. **After a few weeks of the new INFO lines:** decide whether rule-1 newest-bar revisions need a size
   threshold.

## 4. Standing rules (operator; all still in force)

**Security**
- Never print the API key or any `.env` value.
- The batch-review key at `~/.config/stockpy/console_api_key` is never printed, pasted or moved.
- Agents never write the `.env` file (hook-enforced).

**The Mac**
- No test suites, builds or headless agent waves on the Mac. It has 16 GB; use the cloud container.
- Mac commands are capped at 10 min.
- Long-lived Mac jobs are started by the operator.

**Deploys**
- Each restart or deploy needs the operator's explicit OK for that deploy.
- Never restart between 08:35 and 08:55 ET (the Robinhood login window).
- If the Mac's classifier denies a restart, don't work around it, and don't edit permission settings.

**Lab**
- No-peek: no P&L or performance reads before the pre-registered read dates.
- Never run `lab_sleeves --unpause`, `paper_lab_ledger --set-starting-cash`, or a hand-run `lab_scheduler`.

**FMP**
- No double pulls.
- Never trigger a cycle or call FMP just to measure. The log and the byte ledger already hold the numbers.
- The FMP MCP connector is for quotes and small lookups only, never bar history.

**DB reads, read-only only**
- Open with `sqlite3 'file:<path>?mode=ro'`.
- Use `&immutable=1` only when the database is not in WAL mode, or its `-wal` file is 0 bytes and no cycle
  is writing.
- The lab and sleeves ledgers are now in WAL mode. At 10:35 an immutable read during a write returned torn
  numbers (50 positions, then 9).
- `python -m data.eod_bar_store status` opens the bar store **writable**, so don't use it for reads.

**Git**
- No `git stash`, no `-a`, no `--amend`, no `--no-verify`.
- Run `git add <absolute paths>` as its own command and `git commit -F <file>` as its own command.
- The repo hook blocks a `git add` in a command that also contains a heredoc. Write the commit message
  with the Write tool.
- No `git add -A`, `.` or `-p`; no `ruff --fix`.

**GitHub**
- Use REST `gh api` only.
- Merge flow:
  1. Mark the PR ready: `gh api -X POST repos/kevinmarko/stockpy/pulls/N/ccr/ready_for_review`.
  2. Squash-merge pinned to the verified sha: `gh api -X PUT .../pulls/N/merge -f merge_method=squash -f sha=<sha>`.
- The `merge-pr-flow` skill has the whole sequence.

**Commits and PRs**
- No model IDs in commits, PRs or code comments.
- Commit trailer: `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`, plus your own session's
  `Claude-Session:` URL.
- PR footer: `🤖 Generated with [Claude Code](https://claude.com/claude-code)`, plus your session URL.

**Pre-merge gate (tiered)**
- Runtime code: the targeted tests plus `make local-ci ARGS="--profile quick"` in the container. In a git
  worktree, symlink `webapp/node_modules` from the main checkout first, or the three webapp steps ERROR.
- Docs and tests only: the targeted tests.

**Subagents**
- Sonnet by default; Opus only for the hardest work; Fable as advisor. Always set the model explicitly and
  say why.

**Communication**
- The operator wants detailed answers that teach the why.
- Refuse any API job estimated at $15 or more.

## 5. How the platform fits together (orientation)

- **Daemon:** `desktop.orchestrator_daemon`, run under launchd with the stack `com.investyo.*`.
  - It runs the async pipeline once an hour. Steps: data fetch → paper corporate actions → pipeline
    (macro, trend, processing, forecasting, strategy) → advisory → agentic queue (primary) → broker
    execution (paper) → rule shadow → forward-test, module, rule-arm and lab sleeves → discovery watchlist
    → state snapshot.
  - Control API on :8601, Pilots API on :8602.
- **Ledgers:**
  - Main paper account: the track record and Kelly come only from here.
  - Lab ledger `paper_lab.db`: $100k, $5k per arm.
  - Sleeves ledger `paper_sleeves.db`: $1M; forward-test, module and rule-arm sleeves since 12-07.
  - Sleeve, lab and shadow trades never count toward the track record.
- **Nightly jobs:**
  - Lab scheduler at 02:30 ET, Tue–Sat. It builds frozen lab targets and runs the bar-store top-ups.
  - Nightly `local-ci` on main. A red nightly run is fixed first, before more runtime PRs merge.
- **Skills to reach for:** `deploy-and-verify`, `cycle-profile`, `fmp-usage-measure`, `paper-lab-ops`,
  `merge-pr-flow`, `batch-review`, `incident-triage`, `strategy-validation`.
