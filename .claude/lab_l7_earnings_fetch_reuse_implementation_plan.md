<!-- Approved 2026-12-03. Implementation notes and measured results: lab_l7_earnings_fetch_reuse_walkthrough.md -->
# Plan: reuse L7 `/earnings` rows between nightly lab passes (batch review 17, br006 follow-up)

## Context

Every nightly `lab_scheduler` pass runs the sleeve builder (`scripts/lab_sleeve_build.py`). It calls FMP
`/earnings` for every candidate symbol, one at a time through the shared 0.25 s FMP throttle, in two
places:

- `SleeveBuilder.snapshot_l7_estimates` (~1041): all candidates, every pass until L7 is decided not to trade.
- `SleeveBuilder._l7_loader` (~790): L7's members, on any night an L7 target is built. L7 uses the `event`
  cadence, so every session is a signal day.

Both go through `_l7_rows` (~808) → `bt.load_symbol_cache(..., l7_events_<pinned>.pkl, as_of=pinned)`.
`load_symbol_cache` throws the cache away when it was fetched before `as_of`, so each new pinned date
means a full refetch. The calls fetch the **full earnings history** (`fetch_earnings_rows(symbol, strict=True)`,
limit=None), so bytes, not just calls, scale with the universe.

**Goal:** cut the nightly `/earnings` calls and bytes without weakening lookahead safety or the
point-in-time estimate rule.

Not changed: `record_pre_event_estimates` / `apply_pre_event_estimates`, the L7 read (`lab_backtest`, its
`l7_events_<e>.pkl` and every frozen read), the arm rules, `usable_events`, `l7_schedules`, and the
`FetchIncomplete` → "no targets built" path. `/earnings` is metered (`_fmp_get`) but not an admitted
`fmp_usage.admit` job today. Only the bars job is admitted. This change adds no FMP call of any kind,
only removes calls. I will say so in the PR.

## Step 0 — measure first (needs your OK)

The byte ledger (`~/.stockpy_local/fmp_usage/ledger.db`) is on your Mac, not in this cloud container.
`list_computer_folders` shows `Kevins-Mac-mini` / `Stockpy-live` online. On approval I will call
`request_computer_folder` and run read-only:

- `.claude/skills/fmp-usage-measure/scripts/cycle_usage.py --start/--end` over the 02:30 ET lab-scheduler
  window of the last nights (12-02, 12-03), filtered to path `earnings`: calls, KB and distinct symbols per
  night, and callers. A direct read-only `sqlite3` query on the `requests` table gives the same per-night
  split by `caller`.
- That is the baseline for the PR body. After merge and deploy, the same query on the first reuse night and
  a typical night gives the measured reduction. If you decline the attach I will not invent a baseline: the
  PR will carry only the fixture call counts (labelled as a fixture, not a measurement).
- The first night after deploy is a full fetch (empty store), so the real saving shows from night 2.

## Design

### 1. Pure refetch policy — `validation/lab_events.py` (new section, no I/O)

`L7ReuseParams` (frozen dataclass, operational constants, not registered method) and
`l7_refetch_reason(symbol, stored_rows, fetched_on, pinned, params) -> Optional[str]` (None = reuse).
Refetch when any of these holds, evaluated against the **stored rows and the current pinned session**:

| reason | rule | why |
|---|---|---|
| `no_entry` / `failed` | nothing stored for the symbol | never reuse what was never fetched |
| `bad_stamp` | `fetched_on` unparseable or after `pinned` | defensive, fail closed |
| `upcoming` | a row dated in `(pinned, pinned + 14]` calendar days | the pre-event estimate snapshot is still being taken (record_pre_event_estimates updates it nightly while the report is ahead) |
| `settling` | a row dated in `[pinned - 3, pinned]` | actual and estimate revisions land in the first days |
| `pending_actual` | a row dated in `[pinned - 14, pinned]` with `eps_actual` null | the actual has not reached FMP yet. L7 catch-up (note item 7) needs it as soon as it exists |
| `next_unknown` | no row after `pinned`, and `latest_event + 60 d <= pinned + 14 d`, and the latest event is within 200 d of pinned | FMP lists no next date but one may be due. Dead or non-reporting names (nothing within 200 d) fall through to the age cap only |
| `max_age` | `pinned - fetched_on >= 7 + crc32(symbol) % 7` days (7..13) | safety net for a vendor date that moved earlier. The per-symbol stagger spreads the full refresh evenly instead of one big night |

Expected refetch share on a normal night is roughly 28-30% (about 16% upcoming, 3% settling, 1-2% pending,
about 10% age cap, with overlap), so about 70% fewer calls and bytes. That is an estimate from the
reporting calendar, not a measurement. Step 0 replaces it.

### 2. Reuse store — `scripts/lab_sleeve_build.py`

- File `symbol_cache_dir / "l7_events_store.json"`. JSON, not pickle, so it is readable and deterministic.
  It does not match the dated `l7_events_<date>.pkl` glob, so the batch-review-17 pruning (not on main yet)
  cannot delete it, and the rehearsal test's `*.pkl` listing stays exact. A test pins the name against the
  dated-pickle pattern.
- Schema `{"kind": "fmp_earnings_rows_store", "version": 1, "items": {SYM: {"fetched_on": "YYYY-MM-DD", "rows": [...]}}}`.
  Written with `lab_files.to_json` + `replace_atomic`. `fetched_on` is the **pinned session**, as `as_of`
  is today, never wall-clock. A missing, unreadable, wrong-kind or wrong-version store means an empty store
  (full fetch). It is a cache, never a record, and never raises.
- `_l7_rows(symbols, end)`:
  1. Read the store. For each symbol, `l7_refetch_reason(...)`. Split into `reuse` and `refetch`.
  2. `fetched = bt.load_symbol_cache(refetch, self.events_fetch, dated_pkl, kind=..., as_of=end, keep=...)`.
     Unchanged helper, so same-night retries and the existing `None` semantics stay as they are.
  3. `rows = {**{s: stored rows for reuse}, **fetched}`. Every symbol still maps to rows or `None`.
  4. Persist: for each successfully fetched symbol set `fetched_on = end` and its rows. Failed (`None`) symbols
     keep their old entry and old stamp untouched, so they stay due and retry next pass. Stored rows are
     **never returned in place of a failed refetch** (a failure stays `None`, so `fetch_failures` →
     `FetchIncomplete` → no target and exit 3 for a frozen read, as today).
  5. Record per-call stats (`requested`, `reused`, `refetched`, `failed`, reasons counter) on the builder.
     `snapshot_l7_estimates` appends them to its existing `estimates_snapshot` event text so the nightly log
     shows the reduction without the ledger.
- Same-night second call (`_l7_loader` after `snapshot_l7_estimates`) finds the store just updated
  (`fetched_on == end`), so it reuses and makes no extra call, like the dated pickle does today.
- `dry_run` and rehearsal: same code, but the store lives in `symbol_cache_dir`, so a rehearsal never touches
  the scheduler's store.
- Module docstring and the `snapshot_l7_estimates` docstring updated to describe reuse.

### 3. Why this is lookahead-safe

- A target is a function of rows with `event_date <= as_of` (`usable_events` drops later rows as
  `after_as_of`). Reuse only changes which fetch night those past rows come from, and a row can change after
  its first sighting only through an actual or estimate revision. Those windows (`upcoming`, `settling`,
  `pending_actual`) always refetch.
- Pre-event estimate snapshots: the last value written before the event comes from the night before it,
  which is inside the `upcoming` window, so it is fetched exactly as before. Entries are only written when
  the value changes (`record_pre_event_estimates`), so reused rows are a no-op there.
- A paper-period event without a snapshot is still `eps_estimated = None` and unusable, never filled from a
  revised value. `apply_pre_event_estimates` is not touched.

Disclosed limit, recorded in the dated note: if FMP moves a **listed** next report date more than 14 days
earlier between two fetches (more than the `upcoming` window), the name is refetched only by the age cap
(at most 13 days). The worst outcome is a missed snapshot (event unusable, fail closed) or an actual caught
up one fill late through the existing catch-up path. It cannot produce an unsnapshotted estimate or a future
value. Byte-identity with a full refetch holds whenever the vendor's rows change only inside the windows.

## Tests — new `tests/test_lab_l7_fetch_reuse.py`, plus pins

Reuse the `lab` fixture, `make_bars`, `earnings_rows` and `_l7_l8_builder` helpers from
`tests/test_lab_sleeve_build.py` / `test_lab_sleeve_build_l7_l8.py`. No network, `events_fetch` is a counting
fake.

1. **Policy known answers** (`l7_refetch_reason`): each reason above; a quiet name is reused; boundary days
   (`pinned+14`, `pinned+15`, `pinned-3`, `pinned-4`); empty rows; dead name falls to the age cap; per-symbol
   age cap is deterministic and spread across 7..13; `fetched_on` after `pinned` refetches.
2. **Perturbation / lookahead:** night N fills the store. Night N+1 reuses it. Mutate every vendor row dated
   after the pinned session (new rows, actuals, estimates) for names that reuse and names that refetch. The
   L7 book for every fill day up to the pinned session's fill day is bit-identical. A **mutation check**: with
   `usable_events` patched to ignore `as_of` the same test fails, proving it can catch a leak.
3. **Byte-identical vs full refetch:** two consecutive nights on a fixed fixture, with vendor changes only
   inside the windows (an actual arriving, an estimate revised before a report, a new next date). Builder A
   uses reuse (store from night 1). Builder B has an empty store both nights (full refetch). Assert the
   target JSON bytes for every L7 sleeve and the `estimates/*.json` files are byte-identical, and A made
   strictly fewer `events_fetch` calls.
4. **Failure → refuse:** an in-window symbol whose refetch returns `None` (and one that raises) with stored
   rows present: no L7 target is written, a `fetch incomplete ... retried next pass` error event is
   emitted, stored rows are not substituted, the symbol's store entry and stamp are unchanged, and the next
   clean pass writes the target. A frozen-read parity case through `bt.fetch_failures` stays `None`, not
   `[]`. A corrupt store file yields a full fetch, no crash, and a rewritten valid store.
5. **Call reduction on the fixture:** a 25-session simulation counts calls with and without reuse and asserts
   the reuse total is under 45% of the full total. It is labelled "fixture", not a measurement.
6. **Pins:** store filename does not match the dated-pickle glob; the rehearsal `*.pkl` list assertion in
   `test_lab_sleeve_build_l7_l8.py` still holds.

## Docs (part of the deliverable)

- `docs/experiments/l7_earnings_drift.md`: dated note `2026-12-03`: fetch reuse, "registered method
  unchanged", what is unchanged (arms, usable-event rules, estimate snapshots, fail-closed fetch, frozen reads
  never re-run), the windows, the disclosed limit.
- `docs/experiments/lab_README.md`: matching dated note (append-only, no index change).
- `docs/architecture/testing.md`: new test file entry. `docs/architecture/validation-and-signals.md` lab
  section: one line on the store. `docs/FMP_INTEGRATION.md`: one line under the lab consumers (calls only
  removed, none added, `/earnings` is metered but not admitted).
- `.claude/lab_l7_earnings_fetch_reuse_{implementation_plan,task,walkthrough}.md` (task-scoped names).
- `CLAUDE.md`/`AGENTS.md`: no change (no rule or command changes).

## Process and verification

- Branch: the session's required branch `goteamgo/stoic-feynman-pijkrw` (this overrides the repo's
  kebab-name convention). Files: `scripts/lab_sleeve_build.py`, `validation/lab_events.py`, the new test, docs.
- Gate (runtime tier): `pytest tests/test_lab_l7_fetch_reuse.py tests/test_lab_sleeve_build_l7_l8.py
  tests/test_lab_sleeve_build.py tests/test_lab_events_books.py tests/test_lab_scheduler.py`, then the lab
  family `pytest tests/test_lab_*.py tests/test_pilots_lab_scoreboard.py -n 6`, then
  `make local-ci ARGS="--profile quick"`. The table goes in the PR. The `/verify` hook runs before the
  commit.
- Draft PR with `Defaults changed: none` (no setting added, so no default flips). It is a lab PR that changes
  what the 02:30 pass fetches, so **hold the merge until after a nightly pass** and then run
  `deploy-and-verify`, per the `paper-lab-group` skill. I will not merge it without your go-ahead.
- Subagents: none planned (the work is one tightly coupled change). If I delegate the bulk test writing it
  would be `test-writer` on Sonnet.

## Decisions I'm making for you (change them at approval if you disagree)

1. Windows: 14 d upcoming, 3 d settling, 14 d pending-actual, age cap 7..13 d staggered. These are
   operational, not registered method, so a note rather than an amendment of the method.
2. A JSON store beside the dated pickles rather than reading the previous night's pickle (which the BR17
   pruning would delete and which `load_symbol_cache` discards by design).
3. Full-history refetch stays (incremental `limit=N` merge would cut bytes further but changes the fetch
   shape and the order-safety logic). I would propose it as a follow-up once the measured numbers are in.
