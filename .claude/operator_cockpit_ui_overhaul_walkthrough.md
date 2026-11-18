# Operator Cockpit & UI Overhaul — Walkthrough (Phase 1: A + B)

## Why
The home screen was a Pilots-marketplace portfolio page. The operator's real questions are:

- is everything healthy?
- what needs me?
- what did the system decide today?
- how close is the freeze exit?

Answering them took four screens and a terminal. Freeze progress, the metric that currently decides
what may be built next, existed only as a CLI exit code.

## How the work was split
| Step | Who | Model |
|---|---|---|
| Survey (4 parallel read-only agents) | Explore | Sonnet |
| Plan review | advisor | Fable |
| A: truth pass | general-purpose | Sonnet |
| B1: readiness backend | general-purpose | Opus |
| Contract (types / client / mock) | lead | — |
| B2: cockpit frontend | general-purpose | Opus |
| Phase D feasibility research | Explore | Sonnet |
| Review | api-parity-reviewer + honesty-auditor | Sonnet |

Sequencing kept agents off each other's files. B-backend was Python only, A-cleanup was
webapp-only, and the lead landed the contract before B-frontend started. B-frontend never edited
`types.ts`, `client.ts` or `mock.ts`.

## What the advisor review caught (before any code)
1. **The track-record script re-exec'd its importer.** `scripts/track_record_status.py` called
   `bootstrap()` at import. Outside pytest that `sys.exit`s into a venv re-exec, which would have
   restarted the API server, and tests could never see it.
   - Fixed by calling it only under `__main__`. A fresh-interpreter test pins it.
2. **`build_status()` was too heavy to call.** It pulls `evaluation_engine` and a writable
   `TransactionsStore`.
   - Readiness uses only `compute_gate_status`.
3. **A missing table would have shown 0/30.** A readonly store returns `[]` for a missing
   `paper_closed_trades` table, which would have rendered a fabricated 0/30.
   - Readiness checks for the table itself.
4. **"Today's decisions" groups that don't exist.** The plan's new/vetoed/placed groups aren't in
   the data. The journal records `acted|passed|modified` in UTC.
   - The widget uses the real values and labels the boundary "Today (UTC)".

## What the honesty audit caught (after the build), all fixed
- **"0 open positions" when the read actually failed.** This was pre-existing in the CLI too.
  - Now `open_pipeline_positions: null` plus `open_positions_error`, and the CLI prints
    "unavailable (…)".
- **"No run this daemon session" counted as healthy at any snapshot age.**
  - It is now `unknown`.
- **Queue mode `off` counted as healthy.**
  - It is now `na`. It is a valid setting, but not evidence the agentic path works.
- **Low-sample label used the wrong denominator.** It used closed trades; win rate is computed only
  over trades with measured P&L.
  - It now uses the measured count.
- **`/data/account` returned 404 for a read failure.**
  - It now returns 503 with the reason; 404 stays for "no snapshot yet".
- **Mock arithmetic didn't match the real functions** (parity review). Fixed:
  - unknown sectors are excluded from `by_sector`;
  - entry dates count closed plus open trades.

## Bug found along the way
`GET /data/account` called `fetch_account_snapshot(force=False)` without
`allow_live_fetch=False`. With `ROBINHOOD_AUTO_REFRESH_ENABLED` and a snapshot older than 20 h, a
plain read could start a device-approval login. The sibling routes already had the fix. A
regression test fails before the change and passes after.

## Not changed, on purpose
The survey called these stale, but the backend still produces all three:
- CNN-LSTM
- `daily_report.html`
- the "Options Desk" settings domain

Removing them would have made the UI less accurate.

## Verification
- Python:
  - `tests/test_pilots_readiness.py` (22);
  - `test_feature_freeze_status`, `test_track_record_status` and `test_pilots_strategy_matrix`
    (176 together);
  - `test_data_api` (81), `test_pilots_api` (379), `test_help_content` + `test_agent_docs_sync`
    (44).
- Webapp: typecheck clean; vitest 162 files / 1900 tests.
- Browser (lead, mock mode, Playwright), 9/9 checks, 0 console errors:
  - Today title and 7/30;
  - the new verdict label;
  - Liquidate gone from home and present on Portfolio;
  - Set as home → `/` shows the view → `/today` still shows the cockpit → Unset;
  - phone width with no horizontal scroll.
- `make local-ci --profile pr`: the table is in the PR body.

---

# Phase 2 — C (navigation)

## C1: five workflow sections (PR kevinmarko/Stockpy#1190, merged)
**Why:** the old four sections (primary / trading / research / operations) grouped screens by
codebase area, not by the operator's job. The hubs were hand-written and had drifted from the nav:
Research had 15 nav items but only 10 hub cards. 9 of the 15 settings pages were reachable only
from cards.

**What changed:**
- Sections are Today / Trade / Strategies / Research / System.
- One `SectionHub` renders every hub from `NAV_ITEMS`, so a hub can no longer forget a screen. A
  test fails if it does.
- `LEGACY_REDIRECTS` keeps `/trading` and `/operations` working. All 54 old paths are tested.
- The settings rail is built from the same list as `App.tsx`'s routes, and a test checks the two
  match.
- The floating settings and chat buttons that covered content on Today moved into the nav.

**Lesson:** a list rendered in two places drifts. The fix is one source plus a test that the two
renderings agree, not a careful one-time sync.

**Verification:** `make local-ci --profile pr` all green: 14,129 offline, 53 slow and 2,072 webapp
tests passed; typecheck, build, bandit and pip-audit passed. After merging two backend-only main
commits, the census, liveness, docs-sync and help tests were re-run (101 passed) and the typecheck
was clean.

# Phase 3 — D (surface hidden capabilities)

## D2 backend + contract (branch `cockpit-d-surface-capabilities`)
- **Four read-tier routes:** `/risk/var-es`, `/validation/pit-coverage`, `/validation/pit-audit` and
  `/agentic/holdings`.
  - Each is a lazy import of a dependency-light `pilots/*.py` helper on the AST allowlist.
  - Each returns an honest `available:false` + `reason` instead of a 500.
- **VaR/ES is login-safe by construction.** Positions come from
  `HistoricalStore(readonly=True).latest_account_snapshot()`, a stored read. Bars come from a
  readonly store with an offline provider, so no network top-up runs and no Robinhood login can
  start.
- **Graduated degrade.** A position without `lookback` stored returns is listed in `unavailable`
  with its reason, and the weights renormalize over the measured positions. `coverage_fraction`
  says how much of the book the number covers. It is never zero-filled.
- **Bringing D2 onto main.** The only conflicts were the generated settings census and liveness
  artifacts. Those are regenerated (`measure_settings_census.py --write`,
  `settings_liveness.py --write`), never hand-merged.
- **Contract mocks are pinned to the backend's formulas.** `riskValidationMock.test.ts` checks:
  - dollars equal the return times the market value;
  - the weights sum over measured positions only;
  - the PIT dated-row total equals the per-symbol sum;
  - `n_evaluable` matches the rows.

  A mock that can't happen trains the UI on shapes the backend never sends.
