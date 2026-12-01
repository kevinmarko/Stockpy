# Paper-sleeves ledger — PR 1 walkthrough (inactive infrastructure)

Plan: `.claude/paper_sleeves_ledger_implementation_plan.md` (its final section overrides the
earlier ones). Tracker: `.claude/paper_sleeves_ledger_task.md`. Was stacked on #1590; rebased
onto main after #1590 (093997f9) and #1592 (0b2373c3) merged.

## What this PR does

Builds the separate paper-sleeves ledger and the main-ledger guards that PR 2's routing will rely
on, with the switch date **unset** (amendment F2), so every guard is dormant and the sleeve runners
keep trading the main account exactly as before. The one live effect: the daemon creates and seeds
`LOCAL_DATA_ROOT/paper_sleeves.db` ($1,000,000) at start. No orders, no routing change.

| Piece | Where |
|---|---|
| Ledger module (only opener; seed, audited cash change, switch date, sticky marker, `entries_moved`, `opens_exposure`, DB-only status) | `execution/paper_sleeves_ledger.py` |
| DB resolver (main and lab refused; a lab/sleeves collision is refused on the sleeves side only) | `db_config.py` |
| Settings + keysets + editor group + mock mirror | `settings.py`, `settings_keysets.py`, `shared/env_io.py`, `api/pilots_api.py`, `webapp/src/api/mock.ts` |
| Store: `ledger="sleeves"`, main-ledger switch guard, unconditional multi-leg/roll/retag refusal | `data/paper_account_store.py` |
| Broker step 1c (pre-quote) | `execution/fmp_paper_broker.py` |
| Start-of-day file | `execution/start_of_day_equity.py` |
| Corporate actions on sleeves + `FetchMemo` | `execution/paper_corporate_actions.py`, `pipeline/production_steps.py` |
| Daemon seed | `desktop/daemon_runtime.py` |
| Test isolation | `conftest.py`, `tests/_process_global_caches.py` |
| CLI | `scripts/paper_sleeves_ledger.py` |

## The guard, precisely

On the MAIN ledger, for a paper-sleeve id (`is_paper_sleeve_strategy`), once `entries_moved()`
(switch date set and the ET session on/after it, OR the marker row exists in the main DB's
`paper_ledger_switches`):

* `apply_fill`: the sleeve-switch state is read before the account lock; under the lock, the
  existing `(symbol, strategy_id)` row decides `opens_exposure` (no row, same-direction add, or a
  fill larger than the position = flip = opening). Opening → `False`, nothing written (no order
  row). Reductions/closes book as before. The idempotency check runs first, so a retry of an
  already-FILLED id is still a no-op.
* `record_entry_snapshot` → `ValueError`.
* `FMPPaperBroker` step 1c → REJECTED with "sleeve entries trade only on the sleeves ledger since
  <date>" before any quote fetch (only for sleeve ids; a lock-free read; `apply_fill` stays
  authoritative).
* `apply_multi_leg_fill` / `apply_roll_fill` / `retag_position` refuse sleeve ids on main whatever
  the date (verified: the only multi-leg caller is the broker's options path; roll and retag have
  no production caller; sleeves trade equities only).

Fail closed, but not on a transient error while dormant (review S1): `entries_moved_reason()`
returns `"date"`, `"marker"`, `"unreadable"` or None. While the date is unset, a good "no marker"
read is cached per main database (`_NO_MARKER_SEEN`, RESETTABLE for tests) and reused for 60 s
without any database read; a failed read reuses the last good one whatever its age (only
`mark_switched` writes a marker, and it needs the date set). Only a process that never read the
marker successfully, or any failed read once the date is set, fails closed as `"unreadable"`, with
its own refusal text ("the paper-sleeves switch marker could not be read ..."), never "since the
recorded switch".

When `apply_fill` itself refuses on ledger grounds (after a stale pre-quote read, or a wrong
ledger), the store records the reason by `client_order_id` and the broker reports it
(`pop_refusal_reason`, quote-context code `ext_ledger_refused`) instead of "Insufficient funds or
inventory" (review S4).

## The marker (F3)

`mark_switched(now, actor=)` inserts once into the main DB's `paper_ledger_switches` (own
metadata), refusing while the date is unset or not reached; a second call returns the first row
unchanged. `switched_at_utc` is the honest switch instant, shown by `--status`. It is cached
in-process once seen (`_MARKERS_SEEN`, registered RESETTABLE for tests). Moving the date later or
clearing it cannot reopen main entries once the marker exists. PR 2's runners call it.

## Deviations from the plan, and why

1. **Settings-description rewording deferred to PR 2.** Plan 1.3 rewords the three
   `*_MAX_ACCOUNT_FRACTION` and cash/enabled descriptions to "of the sleeves ledger's equity (from
   the switch date)". In PR 1 the cap base has not changed, so that text would be false; it ships
   with PR 2's routing.
2. **Broker check placed after the idempotency step (1c), not inside 1a.** A retry of a sleeve
   entry that FILLED before the switch returns its stored fill instead of being rejected.
3. **`sleeves_status` reads the marker directly**, not through the fail-closed guard, so `--status`
   reports `entries_moved: null` plus an error when the main DB is unreadable rather than "true".
4. **`PAPER_SLEEVES_LEDGER_ENABLED` is ALLOWED_KEYS and in the editor group** (plan named only the
   starting cash), following the lab ledger precedent.
5. **Liveness pins unchanged in kind** (review S5): the first version moved
   `PAPER_LAB_DATABASE_URL` to `restart_required` with a wrong explanation. The real cause was a
   `getattr(settings, <variable>)` in `db_config._ledger_candidate_url`, which the classifier
   cannot attribute. Each resolver now reads its DSN by literal name and passes the value in, so
   `PAPER_LAB_DATABASE_URL` is back to `live_safe` and `PAPER_SLEEVES_DATABASE_URL` is `live_safe`
   (the same knowing disagreement as the ports).
6. **`PAPER_SLEEVES_LEDGER_SWITCH_DATE` is also in `EXCLUDED_FROM_GUI`** (`shared/env_io.py`):
   `tests/test_gui_env_io.py` requires every field to be classified, and a bootstrap date that
   must not be GUI-written belongs with `KELLY_SAMPLE_START_DATE` there.
7. **Per-family gross/cash use of the live account not stated**: the live database is on the
   operator's machine, not in this session. `python scripts/paper_sleeves_ledger.py --status`
   prints it (DB-only, at cost) — run it before PR 2.

## Review fixes (independent review, 2026-12-01)

* **S1** dormant marker read: see "The guard, precisely" above (`execution/paper_sleeves_ledger.py::entries_moved_reason`).
* **S2** live behavior change, listed in the PR body: `apply_multi_leg_fill`, `apply_roll_fill`
  and `retag_position` refuse sleeve ids on the main ledger from this PR, whatever the date (no
  production caller does any of these for a sleeve).
* **S4** real refusal reason from the broker (`PaperAccountStore.pop_refusal_reason`).
* **S5** liveness attribution (deviation 5).
* **N1** a sleeves URL naming the lab's database refuses only the sleeves side; the lab resolver
  and `PaperAccountStore(ledger="lab")` no longer check the sleeves database.
* **N3** the sleeves store books a reducing fill for a position it already holds under an id that
  is no longer a recognised sleeve label (re-checked under the account lock); entries, adds and
  flips for such an id stay refused.
* **N5** GUI minimum for `PAPER_SLEEVES_STARTING_CASH` (and the two lab cash fields) is one step,
  not 0, consistent with `gt=0`.
* Skipped: N2 (reason substring match in the lab resolver's Postgres message: cosmetic), N4
  (a process-wide FMP fetch memo keyed by session date + symbol: per-step is enough for one
  fetch per cycle).

## PR 2 must (from the review's S3, not done here)

* Key the switch to the marker's instant, not only the calendar date: the runner calls
  `mark_switched` before its first routed order, and the main-ledger refusal text cites the
  marker's `switched_at_utc` once it exists.
* `mark_switched` stores the caller's `now`; record the insert time (or assert `now` is close to
  it) so the instant is honest.
* The date check uses `datetime.now()` on any `ledger="main"` store: pin
  `PAPER_SLEEVES_LEDGER_SWITCH_DATE=None` in the root `conftest.py` session baseline so no test
  inherits an operator `.env` date.
* A daemon-start warning when the switch date is already past and no marker is recorded.

## Not in this PR (PR 2)

Runner routing (with Q3's forward-test close-on-main/reopen-on-sleeves and F1's re-read-flat
check), `SleeveLedgers`, `mark_switched` calls, union readers (F6/F7), cap base, the S3 reserve
amendment, M1/S3 amendments (F3/F4/F5/F8), client_order_id bucket offset (F9), CLAUDE.md/AGENTS.md,
and setting the date to 2026-12-07.

## Verification

See the PR body for the gate table. Mutation checks: neutering
`PaperAccountStore._sleeve_entries_moved` and the step's fetch memo fails 21 of the 101 new tests;
neutering only `ledger_refusal_for_intent` fails the broker pre-quote test ("Insufficient funds or
inventory" instead of the real reason).
