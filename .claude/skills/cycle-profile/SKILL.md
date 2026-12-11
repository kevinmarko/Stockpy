---
name: cycle-profile
description: >-
  Profile Stockpy daemon cycles from the live log in one command: per-step
  seconds (with run_pipeline's nested steps kept out of the total), the
  forecasting and forecast-ledger phase times, budget-reached warnings, memory,
  and the log "floods" (a message repeated once per symbol, the signature of
  per-cycle work running inside a per-symbol loop), with a before/after diff
  against a baseline cycle. Make sure to use this skill whenever the operator
  asks "why is the cycle slow", "how long do cycles take", "which step is
  slowest", "did the fix speed it up", "profile the daemon", about cycle
  duration or log noise or a log that is growing too fast, when a
  "budget reached" or step-timeout warning shows up, and after ANY performance
  PR is deployed (to measure it instead of trusting the estimate), even if
  nobody says "profile". Read-only: it only reads investyo.log, never calls
  FMP, never restarts anything.
---

# Profile a daemon cycle

The daemon logs a lot about itself: how long each pipeline step took, the
forecasting phase breakdown, every budget cutoff, and one line per symbol for
whatever runs in a per-symbol loop. Answering "why is a cycle slow, and did the
fix help" by hand took a dozen greps each time. `scripts/cycle_profile.py`
does the parsing once and prints the same tables every time, so the work goes
into reading them.

Four recent fixes came out of exactly this workflow: the CNN-LSTM model cache
(#1650), Kelly computed once per cycle (#1654), the analyst-feed refresh
stampede (#1655), and the ledger prefetch. Each started as a number in this
output, was traced to code, and was then checked with this output again.

## 1. Run it (on the Mac, read-only)

The log lives on the Mac, so run the script there: `_host: kevins-mac-mini`,
from `/Users/kevinlee/Stockpy-live` (the checkout must already contain this
skill; fast-forward it first if it does not, see `deploy-and-verify`). It is
stdlib-only, so any `python3` works:

```bash
python3 .claude/skills/cycle-profile/scripts/cycle_profile.py --last 3
python3 .claude/skills/cycle-profile/scripts/cycle_profile.py --last 1 --baseline 40d43540
python3 .claude/skills/cycle-profile/scripts/cycle_profile.py --include-rotated --since "2026-12-03 00:00" \
    --baseline-time "10:09" --json
```

| Flag | What it does |
|---|---|
| `--log PATH` | Log to read, repeatable. Default `~/.stockpy_local/logs/investyo.log` |
| `--include-rotated` | Also read `PATH.N` (`.log.5` oldest first, then the live file); a cycle that spans a rotation is stitched together |
| `--last N` / `--since "YYYY-MM-DD HH:MM"` | Which cycles to show (default the last 3) |
| `--baseline RUN_ID_PREFIX` / `--baseline-time "HH:MM"` | Compare each shown cycle against that cycle (the prefix is the 8 characters in the cycle header; the time may carry a date). The baseline has to be in the files read, so add `--include-rotated` for an older one |
| `--symbols N` | Override the symbol count used for the per-symbol flag (normally the forecasting step's line, else the strategy line's "N symbols scored") |
| `--top-floods K` | How many log templates to list (default 10) |
| `--fmp` | Also attribute FMP requests from the local byte ledger to each step (see "FMP attribution") |
| `--fmp-ledger PATH` | Ledger to read (implies `--fmp`). Default `~/.stockpy_local/fmp_usage/ledger.db` |
| `--fmp-label LABEL` | Only attribute ledger rows with this `label` (default `daemon`; `all` = every process) |
| `--json` | Machine-readable output for further processing (with `--fmp`, each cycle gets an `fmp` object) |

Exit 2 means no readable log, no cycle, or an unknown baseline; it says which.

## 2. Pick the cycles to compare

- **Warm against warm.** A cycle right after a daemon restart is cold (caches,
  models and quote books empty) and is slower and noisier. The first cycle
  after a deploy is the cold one; compare the second with the baseline, or say
  that the first is cold.
- **Same kind of cycle.** Compare an in-hours cycle with an in-hours cycle,
  and a cycle with the same symbol count (the header of the flood table shows
  it). A cycle with 260 symbols against one with 90 says nothing about a fix.
- **One cycle is a sample.** Step times move by a few percent on their own
  (network, machine load). Treat a step change smaller than that, on a single
  pair of cycles, as noise and say so; look at two or three cycles when a
  claim depends on a small number.
- **Do not trigger a cycle just to measure.** A cycle costs a full FMP pull
  and the plan's bandwidth is limited. Use what the log already holds, and if
  there is no suitable cycle yet, say it will be there after the next
  scheduled run.

## 3. Read the output

Each cycle prints, in this order:

1. **Header**: run id (8 characters), start, end, wall seconds, COMPLETE or
   INCOMPLETE. A restart can cut a cycle: it is then INCOMPLETE with no end
   and no wall time. Report it as incomplete; never fill in an end.
2. **Steps**, in log order as `name#occurrence`. Names repeat inside one
   cycle (`macro_volatility`, `execution` each appear twice), so always cite
   the `#n`. `run_pipeline` **contains** macro, processing, forecasting and
   strategy: those rows are indented and left out of the top-level sum.
   Adding them to `run_pipeline` double counts (the sum would pass the wall
   time). The coverage line (top-level sum as a share of wall) should be
   close to 100%; a lot less means time spent between steps that no step
   line explains.
3. **Forecasting** fields: the step wall, and `fits`, `cnn_lstm`, `prophet`,
   `monte_carlo`, `tracker_*`, which are **seconds summed over the workers**,
   so they add up to more than the step wall (450 s over 8 workers is about
   56 s of wall). Read them as shares of the work, not as wall time.
   `tracker_lock_wait` above zero means writers are contending.
   A cycle can log more than one `Forecasting phases (...)` line (an
   on-demand forecast during `execution` logs its own, e.g. "1 symbols, 1
   workers"). The script uses the one logged before `Pipeline step
   'forecasting' finished`, or, with no such step line, the one with the most
   symbols; never simply the last. When there were several, the report says
   so under the `forecasting:` line (`forecasting_source` /
   `forecasting_lines` in `--json`).
   **Strategy phases** (`strategy:` line, from the one `Strategy phases (...)`
   INFO line `StrategyEvalStep` logs per cycle): the step wall, the symbols
   scored, then **serial wall seconds** per bucket in order: `paper_features`,
   `pre_compute`, `pit_snapshot`, `feeds`, `scoring_setup`, `aggregate`,
   `per_symbol` (the whole per-symbol loop) and `post`. They do not sum to the
   step wall: a few untimed statements sit between buckets. After `| nested in
   feeds:` come the sub-spans of `feeds` (`sector_heat`, `trends`,
   `fmp_analyst`, `fmp_earnings`, `fmp_insider`, `fmp_sector`, `fmp_econ`,
   `attention`), which are **already inside `feeds`**, so never add them to
   the buckets. A bucket that did not run (for example `pit_snapshot` on a
   synthetic cycle) is absent, not 0.00s; a step that raised midway logs only
   the buckets it reached, with `symbols scored n/a`. JSON keys: `strategy`
   with `<bucket>_s` and `feeds.<sub>_s`; the baseline diff adds
   `strategy.<field>` rows. Cycles from before this line shipped have an
   empty `strategy` object.
4. **Forecast ledger**: the prefetch (a bulk read before the step, outside
   the step wall) and the flush, with records written, dropped and failed.
   Dropped or failed above zero is a data problem, not a speed one.
5. **Budget warnings**: any WARNING that contains "budget", grouped by
   message shape. A budget hit means a stage stopped early to protect the
   cycle, so the data after it is thinner (symbols "served from archive/NaN
   only"), not just slower. Name the stage and what it gave up.
6. **Memory** at the start and end (RSS, available, swap, pressure). Low
   available memory with swap in use explains slowness the step table
   does not.
7. **Log volume**, errors and tracebacks, and **floods**: log messages with
   numbers, run ids, tickers and symbols replaced by placeholders, counted
   per cycle. A flood marked PER-SYMBOL repeats at least 80% of the cycle's
   symbol count:
   - `PER-SYMBOL(identical text: hoist?)`: the text has no symbol in it, yet
     it is logged once per symbol. This is the signature of work that is the
     same for every symbol (a ledger read, a bootstrap, a model load, a
     benchmark download) running inside the per-symbol loop. 593 kelly lines
     in one cycle were about 260 identical messages: that was this.
   - `PER-SYMBOL(names symbol)`: a progress line that differs by symbol
     ("Retrieved technical time series for X"). Normal per-symbol work;
     at most a log-volume question, not a speed one, unless the lines are
     slow in themselves.

With a baseline, each cycle gets a diff: wall, per-step seconds and percent,
strategy, forecasting and ledger fields, and the flood templates whose counts changed.

## FMP attribution (`--fmp`)

Answers "which step made these FMP calls". The script joins the log's step
timings with the FMP byte ledger (`requests` table, opened `mode=ro`, never
written) and puts every request that falls inside the cycle in exactly one
bucket, so the per-step counts add up to the cycle total.

- **Window.** A step's window is `[end - secs, end + 1 s)`, where `end` is its
  log line (naive ET, converted to epoch). The log has 1-second resolution, so
  a request within a second of a step boundary can land in the neighbor.
- **Innermost wins.** Steps nested in `run_pipeline` take their requests;
  `run_pipeline#1` shows only what it made outside them. A request in no step
  goes to `(between steps)`.
- **Attributed share.** Requests in steps over all requests in the cycle. A low
  share means the work happens between steps (look at that bucket's callers).
- **Per step:** requests, bytes, top paths and callers (full `module:function`), median gap between requests, seconds per request (step seconds
  over request count: a latency-or-pacing hint, not a measured latency) and
  median `elapsed_ms` when the ledger has it. A step with 0 requests shows 0
  and no gap or latency numbers.
- **With a baseline**, the diff adds request counts and seconds per request per step.
- **Which rows.** Only rows with `label = daemon` (the orchestrator process) are
  attributed. Rows from other processes in the same window (`uvicorn:<app>`,
  `script:<mod>`, ...) never enter a step; they appear on one line per cycle,
  `other processes: N req, B bytes, by label: ...`. `--fmp-label LABEL` picks a
  different label and `--fmp-label all` attributes every row. A ledger without a
  `label` column falls back to all rows and says so.
- **Bytes.** A NULL `bytes` is not 0: the figure is then a partial sum marked
  `(N rows unmeasured)` (JSON `bytes_null_rows`). Rows with a malformed `ts`,
  `bytes` or `elapsed_ms` are skipped and counted (`malformed rows skipped: N`,
  JSON `malformed_rows`).
- **Known limits.** Requests near the boundary of back-to-back cycles can be
  counted in both cycles' totals (windows overlap by up to a second). In the
  repeated fall-back DST hour a clock time is ambiguous and the first reading
  wins.
- **Unavailable.** A missing or unreadable ledger, or one without the
  `ts`, `path`, `bytes`, `caller`, `elapsed_ms` columns, prints
  `fmp attribution unavailable: <reason>` (JSON: `"fmp": {"unavailable": ...}`)
  and the rest of the profile prints as usual.

Credit a request to the step that **made** it, not the one that reuses the
data: a price pull in `data` that `processing` later reads is `data`'s call.

## 4. From a finding to the code

1. Take the top finding (the slowest top-level step, a budget hit, an
   identical-text flood) and `git grep` the **message text** (the fixed part,
   without the placeholders) to find the logging call, then read the code
   around it: `git grep -n "closed trades from transactions ledger"`.
2. Check it against the repo rules before proposing anything:
   `CLAUDE.md` "Performance and concurrency" and
   `docs/BUG_HUNTING_PROCESS.md` section 4.E (hoist symbol-independent work,
   no per-call rebuild of cached objects, no blocking I/O in `async def`,
   every wait bounded, single-flight background work, shared throttle per
   host). Name the rule the code breaks, because that is what makes the
   fix reviewable.
3. For a budget hit, find who owns the budget and its setting (`git grep` the
   warning text), and whether the cutoff is the intended behavior or the symptom of
   something upstream that is too slow.
4. State an **expected saving only as a range with its basis**, and
   measure it afterwards with this script. "Removes N repeated reads" is a
   fact; "saves N seconds" is a claim that waits for a cycle. Fixes deployed
   together cannot be told apart in one step's time: say which ones share
   the step, and credit each only with what its own log lines show (a phase
   line, a flood that disappeared). Never quote an estimate from a plan, a
   PR or this file as if it were a measurement.
5. Fixes are runtime code: plan, branch, PR, tests, then `deploy-and-verify`,
   then run this script again on the first warm cycle after the restart.

## What not to do

- **No FMP or other network calls**, and no `POST /run`, restart or extra
  cycle to get a fresh sample. The log already holds what is needed; a
  cycle costs a full FMP pull (see `fmp-usage-measure` for what that is).
- **Never write to the log or the databases.** The script opens log files
  read-only. If you need a DB for a follow-up (the paper ledgers, the FMP byte
  ledger), open SQLite with `file:...?mode=ro`. Add `&immutable=1` only for a file that
  is not being written: the FMP ledger is a WAL database, and `immutable=1`
  ignores its `-wal` file, hiding the newest (uncheckpointed) rows.
- **Do not diagnose from one cycle against nothing.** "Strategy is 45% of the
  cycle" is a share; "strategy went from 224 s to 612 s" is a finding. Get the
  baseline.
- **Do not call a flood a bug without reading the code.** Two callers or
  repeated lines can be legitimate (retries, per-symbol progress).
- **Never filter FMP paths by name prefix** (a `quote*` filter misses
  `aftermarket-quote`). Count every path; the report lists them all.
- **Attribute FMP calls by the step window, not by the step that uses the
  data.** A step that reuses prices fetched earlier made no requests.
- **Do not hand-grep the log to redo what the script prints.** Grep is for the
  follow-up: the lines around one finding (`grep -n -B3 -A3 "<message>"`).

## 5. Report

Keep it short. For each cycle compared, one small table:

| Cycle | Wall | Slowest top-level step | Budget hits | Per-symbol floods |
|---|---|---|---|---|
| `7c1e9a02` 14:09 | 875 s | `strategy#1` 611.8 s (70%) | 1 (analyst feed) | none |

then, ranked by seconds at stake, the findings: what the log shows (with the
step key and numbers), the code it maps to (file and function from the
`git grep`), the repo rule it touches, and the measured or honestly estimated
effect. For a before/after question, lead with the answer in measured
numbers (for example "strategy 224.49 s to 222.71 s, wall 488 s to 486 s";
these figures only illustrate the format), say whether
that is more than noise, and say what is still the largest cost. Mark cold
cycles and incomplete cycles as such. Open follow-ups for real findings in the normal PR
flow; do not fix them in the same breath.

Related: `docs/known_issues/daemon_step_timeout_leftover_threads_2026_11.md`
(a timed-out step's thread keeps running), `docs/RUNBOOK.md` (daemon
operations), `fmp-usage-measure` (the bandwidth side of a slow data step),
`incident-triage` (when the log shows errors rather than slowness).
