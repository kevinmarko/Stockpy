# Paper-sleeves ledger — PR 1 walkthrough (inactive infrastructure)

Plan: `.claude/paper_sleeves_ledger_implementation_plan.md` (its final section overrides the
earlier ones). Tracker: `.claude/paper_sleeves_ledger_task.md`. Built on #1590
(`unpriced-marks-haircut`), which must merge first.

## What this PR does

Builds the separate paper-sleeves ledger and the main-ledger guards that PR 2's routing will rely
on, with the switch date **unset** (amendment F2), so every guard is dormant and the sleeve runners
keep trading the main account exactly as before. The one live effect: the daemon creates and seeds
`LOCAL_DATA_ROOT/paper_sleeves.db` ($1,000,000) at start. No orders, no routing change.

| Piece | Where |
|---|---|
| Ledger module (only opener; seed, audited cash change, switch date, sticky marker, `entries_moved`, `opens_exposure`, DB-only status) | `execution/paper_sleeves_ledger.py` |
| DB resolver (main and lab refused; lab resolver refuses sleeves) | `db_config.py` |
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

Fail closed: an unreadable marker reads as "moved" (sleeve entries on main refused), logged. While
the date is unset and the marker table does not exist, nothing but a `has_table` probe happens.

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
5. **`PAPER_LAB_DATABASE_URL`'s expected liveness changed `live_safe` → `restart_required`** in
   `tests/test_settings_keysets.py`: the store's constructor now resolves the other separate
   ledger's URL to refuse sharing a database, which the liveness classifier counts as a capture
   site. The classifier now agrees with the reason the key is bootstrap.
6. **`PAPER_SLEEVES_LEDGER_SWITCH_DATE` is also in `EXCLUDED_FROM_GUI`** (`shared/env_io.py`):
   `tests/test_gui_env_io.py` requires every field to be classified, and a bootstrap date that
   must not be GUI-written belongs with `KELLY_SAMPLE_START_DATE` there.
7. **Per-family gross/cash use of the live account not stated**: the live database is on the
   operator's machine, not in this session. `python scripts/paper_sleeves_ledger.py --status`
   prints it (DB-only, at cost) — run it before PR 2.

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
