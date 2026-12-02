# Walkthrough: paper-sleeves ledger PR 3, webapp ledger awareness (batch review 15 br015)

## What was wrong
PR 2 (#1617) made `GET /pilots/paper-broker/portfolio` return `positions = main + sleeves` rows, each tagged
`ledger`, while `account`, `owners` and `concentration` stayed main-only. The webapp had no idea `ledger`
existed, so from the 2026-12-07 switch the Paper Broker workbench would have:
- weighted a merged row by MAIN equity while its sleeves legs' own `pct_of_equity` is against the SLEEVES
  equity (in a sandbox with a $100k main and $1M sleeves ledger that is a 10x error);
- counted both accounts in "All" (24) while the owner chips (main-only) summed to 20;
- given a legacy main leg and a new sleeves leg of the same (symbol, strategy) the same React key;
- let the operator select a sleeves-only symbol, whose detail (main-only) reads "Not held now" next to
  Buy/Sell buttons that trade the MAIN account;
- and Experiments hid `main+sleeves` rows behind the "All" chip.

A second, quieter bug surfaced while wiring it: `client.ts::ledgerQs` only emitted `?ledger=lab`. Widening
`PaperLedger` alone would have made `getPaperBrokerPositions("sleeves")` silently fetch the main account and
label it sleeves; a typecheck cannot see that. It now sends every non-main ledger (pinned in `client.test.ts`).

## What changed
Backend: `?ledger=sleeves` on account / positions / orders / closed-trades (`pilots/paper_broker.py`,
`api/pilots_api.py`). The sleeves account adds its switch state from `sleeves_status()` (database-only).
`LedgerUnavailable` replaces `LabLedgerUnavailable` (alias kept).

Webapp: the workbench lists only main-ledger legs (`isMainLedgerLeg`; untagged = main), so count, merge,
weights, selection, detail and Buy/Sell are all one account; a notice counts the sleeves legs it leaves out
(or names the ledger's unavailable reason) and links to the new read-only **Sleeves ledger** tab
(`PaperLedgerPanel({ ledger: "sleeves" })`, generalised from the lab panel). Keys are `ledger::symbol::sid`.
Experiments: `Sleeves` chip; `main+sleeves` rows appear under Main and Sleeves; ledger cell "Main + Sleeves"
with "N legacy open on main".

## Verification (run in this session)
- `pytest tests/test_paper_sleeves_ledger.py tests/test_paper_lab_ledger.py -k Api`: 20 passed (8 new).
- `npm run typecheck`: clean. `npx vitest run`: 202 files, 2761 tests passed. `npm run build`: ok.
- Browser, mock mode: workbench 20 main rows, "All 20", notice "4 positions on the separate paper-sleeves
  ledger…", link opens the Sleeves tab; sleeves panel cash $996,094.40 (= $1M minus the fixture's cost),
  "moved here at …", unpriced XLE, M1 "withheld"; merged WMT stays one main_pipeline row; Experiments chips
  All/Main/Sleeves/Lab/Shadow. No console errors.
- Browser, live: `uvicorn api.pilots_api:app` on a seeded post-switch `LOCAL_DATA_ROOT` (legacy module leg
  on main, new legs on sleeves incl. the same `DIV`/`module/multifactor` pair on both ledgers, a recorded
  marker). Workbench lists the 3 main legs once each, the notice counts 3 sleeves legs, the Sleeves tab
  shows the ledger's own rows and the recorded switch, Experiments' Sleeves chip lists the sleeve rows.
  No 4xx/5xx from the Pilots API; the only failed host was :8601 (Control API, not started).
  Seeding also showed PR 2's guard refusing a sleeve entry on main once the date was set.
- `make local-ci ARGS="--profile quick"`: see the PR.

## Not changed / follow-ups
- The position-detail route stays main-only by design (the workbench never asks it about a sleeves leg).
- br016 / br017 (latent, backend) remain open in the batch-review doc.
