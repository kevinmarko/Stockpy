# Webapp pages review + perf (Paper Broker, Forecasts, Agentic, Rule Tests): walkthrough

Source: an xhigh code review (15 findings, all pre-existing) and a design critique of the four pages,
2026-11-25. Five agents built it on separate files; two independent reviews (correctness, speed) and
three fixers followed.

## Backend
- `pilots/paper_broker.py::get_account` returns `{equity, cash, buying_power, unpriced_symbols, error}`.
  A missing `paper_account` table or account row, a NULL/non-finite cash, or a failed read gives all
  None plus `error` (was a fabricated $0 account). `unpriced_symbols` names positions valued at cost.
- Every paper read helper disposes its read-only engine in `finally` (no cached store: it would break
  the per-test DB redirect).
- `/pilots/paper-broker/account` never 500s; `/positions`, `/orders`, `/closed-trades` return 503
  with the reason instead of a bare 500 (an empty list would fabricate "none").
- `pilots/rule_study_lab.py::compute_study_detail`: 30 s TTL cache, per-study single-flight lock,
  deep copies, degraded or error payloads never cached; registered in `tests/_process_global_caches.py`.

## Screens
- Paper Broker: one-line Equity/Cash/Buying Power (null is "—", "partly at cost" note), collapsible
  session chip, tabs moved up; Orders/Closed trades load on first open, refetch in the background on
  re-open, never while hidden, with an "updated" caption; reset/Quick Trade reload them; reset modal
  clears its old error; autopsy modal ignores stale responses; workbench detail is sticky beside the list.
- Agentic: no skeleton flash on poll; Reload refreshes the execution queue; disconnect errors shown;
  one mode badge; phone-push buttons say so; order is approvals, queue, controls first; the demo
  ladder sits in a collapsed disclosure that mounts nothing until opened.
- Rule Tests: one poll refreshes studies, promotions, the open study's detail (and the S1 log only
  when S1 is open); S1 reuses the parent's entry-decision fetch; unknown `?study=` shows a notice and
  falls back; Entries newest first, 50 at a time; pace estimate (re-based studies measure pace from
  `rebased_at`, the hard stop from the start date; unavailable with a reason otherwise).
- Forecasts: remembered last symbol so chart and ledger load in parallel with the table; per-horizon
  gate summary ("a model beat naive for X of K recorded"), "unavailable" when nothing is recorded,
  no counts in shadow mode (the snapshot does not record shadow outcomes).

## Not done (pre-existing, follow-ups)
- Paper Broker's cold load still marks positions against live quotes in more than one endpoint
  (`/account` and `/portfolio`).
- A shared read-only engine would beat per-request create/dispose on Postgres; it needs a test-safe
  reset hook first.

## Verification
Full `make local-ci --workers 3` on 6ec16bb58: all steps PASS. Browser check against a live
`uvicorn api.pilots_api:app` (port 8712, CORS in that process only) on all four pages.
