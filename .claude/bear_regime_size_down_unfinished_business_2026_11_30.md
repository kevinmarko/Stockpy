# Bear-regime size-down: unfinished business (as of 2026-11-30)

Follow-up to PR #1325 (`HMM_REGIME_GATE_MODE`, merged 2026-11-23). It collects every open item from
that session and the sub-sessions it spawned. **Each item was re-checked against `origin/main` at
646abbe9 on 2026-11-30**, because 246 commits landed in the week after #1325 and several items
resolved themselves. Anything that needs the live Mac is marked **unverified**: the Mac had not
reconnected when this was written, so nothing below claims a live state.

Companion files: `bear_regime_size_down_{implementation_plan,task,walkthrough}.md` (the change
itself) and `docs/RUNBOOK.md` §3.6 (rollback: `HMM_REGIME_GATE_MODE=block`, no restart).

## 1. Still open

### 1.1 Sentiment-audit dedupe was never confirmed (owner: operator; unverified)
- **Origin:** sub-session "Daemon code review and bottlenecks (fork)" merged PR #1279 and ended with:
  *"peer session will run the sentiment dedupe dry run and `--apply` after the daemon restarts"*.
  `docs/known_issues/sentiment_audit_duplicate_rows_2026_11.md` says the cleanup of old rows is
  the operator's. No document records that it ran.
- **State:** new writes are fixed (UNIQUE `doc_key` + `INSERT OR IGNORE`). Old rows (~1.2M rows for
  ~26.6k documents) stay until the script runs.
- **To do (on the Mac):** back up the DB, stop the daemon, then
  `python scripts/dedupe_sentiment_audit.py` (dry run: counts only), read the counts, then
  `python scripts/dedupe_sentiment_audit.py --apply`, restart. The script does not `VACUUM`.
  If the dry run reports nothing to remove, it was already done: record that in the known-issue doc.

### 1.2 The agentic preflight has never run with `size_down` on a real queue (unverified)
- **What was proven:** unit tests (`tests/test_bear_regime_size_down.py`,
  `tests/test_agentic_preflight_regime_check.py`) and a live pipeline cycle on 2026-11-23.
- **What was not:** on 2026-11-23 the queue was empty (the BUY sizes were 0), so the
  preflight never saw a size-down BUY. Expected on the first real run: no `REGIME_RISK_OFF` veto,
  `limits.hmm_regime_gate_mode == "size_down"` in `preflight.json`; stale, unavailable, age-unknown
  and flipped-regime vetoes still fire.
- **Why it is now more likely to be testable:** #1371 (2026-11-25, operator sign-off) changed the
  Robinhood queue's BUY sizing, so non-zero sizes should now reach the queue.
- **Check first:** `AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED` appeared in the Mac's runtime-flags
  override list on 2026-11-23. If it is `false` in the store, the regime check is skipped
  entirely and this item is moot. Read it before reading anything into a clean preflight.
- **To do:** after the next queue with a non-zero BUY, open the newest
  `~/.stockpy_local/output/agentic/<run_id>/preflight.json` and confirm the points above.

### 1.3 Paper-outcome review of the size-down entries has not been done
- **First entries:** MFIN and WTM, opened 2026-11-23 at 0.25 % of paper equity each (the first
  pipeline trades under the new rule). No outcome has been checked since.
- **Baseline for context (2026-11-23, before those trades):** 31 closed `main_pipeline` trades, win
  rate 32 %, realized P&L -$5,302 (gross of entry costs), 26 of 31 closed by `RISK REDUCE`,
  45 % of entries on one day. Nobody has examined *why* those lost; that is the open analysis,
  and the entry/exit rule study (S3, `docs/experiments/`) is the pre-registered place for it.
- **To do:** after enough closes, compare size-down entries against the baseline through the paper
  track-record tile, not by eye.

## 2. Design note to resolve (not a bug)

Two mechanisms now relax the regime vetoes, and they overlap on the paper pipeline:

| Mechanism | Setting (default) | Scope |
|---|---|---|
| #1322 `PAPER_PIPELINE_SKIP_REGIME_GATES` | `True` | `main_pipeline` paper orders only; never the advisory path or the Robinhood queue |
| #1325 `HMM_REGIME_GATE_MODE` | `size_down` | risk gate, regime sizing multiplier floor, advisory penalty and size, agentic preflight |

(#1322 is numbered lower but merged *after* #1325, so it was written without #1325 in the tree.)
On the paper pipeline #1322 skips the vetoes, so #1325's main effects there are the
**0.25 sizing floor** (without it the multiplier would be ~0.015). The rest of #1325 (advisory
penalty 25 -> 10, size factor, preflight) is what reaches the Robinhood queue and the agentic
review. Not yet written down anywhere: which mechanism is the owner of which behaviour, and what
happens if only one is switched off. Decide, then add a short "who owns what" table to
`docs/architecture/execution.md`.

## 3. Optional polish (low priority)
- **Risk-gate pass is not visible at INFO.** The size-down pass reason exists
  (`execution/risk_gate.py`, "size-down mode: HMM risk-off=... > ...") but a passing check is not
  logged at INFO, so `investyo.log` shows nothing on 2026-11-23 even though the orders went
  through. One INFO line per cycle when size-down passes would make the log a usable audit.
  This is an enhancement to an existing feature, so it needs no freeze exemption (the freeze ended
  in #1348).

## 4. Already resolved: do not redo

| Item | How it resolved |
|---|---|
| Spawned task "Fix failing SPY sleeve forward-test tests" (two sleeve tests + a TensorFlow lazy-import test red in `make local-ci`) | Fixed by #1301 ("forward-test clock, TF skip vs sys.modules stub, leaked settings override"). On 2026-11-30, `tests/test_strategy_forward_test.py`: 61 passed. The TF test is skipped where TensorFlow isn't installed. |
| "Feature freeze ends at the operator's call" (31 of 30 trades on 2026-11-23) | Operator ended it: #1348, wording #1391, cockpit tile now "Paper track record" (#1393). |
| "Robinhood queue sized 0 because the real-money Kelly sample is empty" | Superseded: #1371 (operator sign-off 2026-11-25) composes regime x meta-label through `size_position`, with a cold-start fallback and the bear size-down applied once. Real-money sizes changed; tables are in `docs/known_issues/advisory_invented_macro_defaults_2026_11.md`. |
| Local-CI table promised in #1325's description | Posted on the PR on 2026-11-23: every step PASS (offline 793 s, slow, webapp, bandit, pip-audit). |
| Scheduled reminders (daemon cycle check 2026-11-20, agentic rehearsal check 2026-11-23, HMM `as_of` check) | All fired and were answered in session; nothing pending. |

## 5. Limits of this audit
- The Mac (`kevins-mac-mini`) had not reconnected, so 1.1 and 1.2 are unverified live.
- The sub-session list returned only two child records (a code-review fork, archived; and an idle
  session with no activity) while reporting more pages. Other child sessions may exist that this
  file does not cover.
