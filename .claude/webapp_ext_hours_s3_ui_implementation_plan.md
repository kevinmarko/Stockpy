# Webapp: extended-hours sessions, S3 re-base, $1M account — implementation plan

Branch `callingallships/webapp-ext-hours-s3-ui-614a2c`. This branch owns the UI and its read API only. It does
not touch `execution/*`, `main_orchestrator.py`, `pipeline/production_steps.py` or `docs/experiments/*`
(those belong to `paper-extended-hours-pr2` and `s3-no-caps-control`).

## Data sources (exact shapes)
- `paper_orders.order_kind`: `"ext_pre"` / `"ext_post"`. NULL or any other value means regular (operator brief).
- `paper_entry_snapshots.key_indicators_json`: PR-2 adds `{"session": "pre"|"post", "ext_quote": {...}}` on
  extended **entry** fills only.
- `paper_closed_trades.exit_context_json`: PR-2 adds `{"exit_session": ..., "ext_quote": {...}}` on extended
  fills only.
- `ext_quote` = `OrderResult.quote_context` minus `session`: `bid, ask, bid_size, ask_size, quote_ts,
  quote_age_s, spread_bps, limit_price, fill_side, qty_over_touch_size`. Any of them can be missing.
- Entry decisions (PR-2): a `session` column, plus skip `reason` = an `ext_*` code from
  `execution/extended_quotes.py`.
- The clock is `shared/market_hours.py::paper_session(now)` → `"regular"|"pre"|"post"|None`, with
  `paper_session_window`.
- S3 (`s3-no-caps-control`): `RuleStudy.rebased_at` (aware UTC) and `execution.rule_studies.study_starts_at(study)`.
  Arm A has no caps; B..G each add one rule back. Legs, decisions and capacity rows from before the cutoff are
  excluded from the read, and sleeve entries from before it are sold with close reason `voided_rebase`.
  Read it with `getattr`, so the code works both before and after the merge.

## Session resolution rules (CONSTRAINT #4)
- Order: `order_kind` ext_pre → pre, ext_post → post, anything else → regular (`session_source: "order_kind"`).
- Entry (positions, closed trades): the snapshot's `session` key, if present (source `entry_snapshot`).
  Otherwise the snapshot's `client_order_id` → `paper_orders.order_kind` (source `entry_order`). Otherwise
  null = unknown.
- Exit: the `exit_session` key, else null = unknown (the UI shows "unknown", never "Regular").
- A quote field that is missing or non-finite is null. The UI shows "—".

## API contract (types.ts additions; backend must match exactly)
```ts
export type PaperSession = "regular" | "pre" | "post";
export type PaperSessionSource = "order_kind" | "entry_snapshot" | "entry_order" | "exit_context";
export interface PaperExtQuote { bid; ask; bid_size; ask_size; quote_ts; quote_age_s; spread_bps; limit_price;
  fill_side: "ask"|"bid"|null; qty_over_touch_size }   // all number|null except quote_ts string|null
PaperBrokerOrder      += order_kind?: string|null; session: PaperSession|null; session_source; ext_quote: PaperExtQuote|null
PaperBrokerPosition   += entry_session, entry_session_source, entry_ext_quote
PaperPortfolioPosition+= entry_session, entry_session_source, entry_ext_quote   (portfolio + detail legs)
PaperBrokerClosedTrade+= entry_session, entry_session_source, entry_ext_quote, exit_session, exit_session_source, exit_ext_quote
GET /pilots/paper-broker/session -> PaperSessionStatus {
  generated_at; state: "pre"|"regular"|"post"|"closed"|"unknown"; session: PaperSession|null;
  window_start: string|null; window_end: string|null; reason: string|null;
  settings: { max_spread_bps; limit_buffer_bps; max_quote_age_seconds } (number|null);
  ext_skips_today: { reason: string; count: number }[] | null; ext_skips_error: string|null }
Thresholds += paper_ext_max_spread_bps, paper_ext_limit_buffer_bps, paper_ext_max_quote_age_seconds,
  fmp_paper_starting_cash, forward_test_sleeve_cash, module_sleeve_cash, rule_arm_sleeve_cash (number|null)
RuleStudyPreregistered += rebased_at?: string|null; starts_at?: string|null
RuleStudyDetailResponse += rebased_at?: string|null; starts_at?: string|null; excluded_before_start?: number|null
```
`/settings/paper-broker` gains a group named "Extended-hours paper fills" (the three PAPER_EXT_* keys) and a group
named "Sleeve budgets" (FORWARD_TEST_SLEEVE_CASH, MODULE_SLEEVE_CASH, RULE_ARM_SLEEVE_CASH). Every one of these keys is in `ALLOWED_KEYS`.

## Work split (no overlapping files)
1. **Opus (backend + API layer):** new `pilots/paper_sessions.py` (dependency-light, with bulk IN-queries, and
   each JSON parsed once per row); wiring into `pilots/paper_broker.py` and `pilots/paper_portfolio.py`;
   rebase fields in `pilots/rule_studies.py` and `pilots/rule_study_lab.py`; `api/pilots_api.py` (session
   endpoint, thresholds, settings groups); `webapp/src/api/client.ts` and `mock.ts`, with honest
   degraded fixtures; Python tests.
2. **Sonnet (Paper Broker UI):** `webapp/src/components/paper/Session*.tsx`, `webapp/src/lib/extReasons.ts`,
   `PaperBroker.tsx`, `PositionWorkbench.tsx` and `PortfolioAnalytics.tsx` wiring; reset cash taken from the live
   setting; tests.
3. **Sonnet (Rule Tests, help, docs):** `RuleTests.tsx` re-base banner and excluded-legs note,
   `voided_rebase` label, `EntryDecisionPanel.tsx` ext reason labels (through `extReasons.ts`, read-only);
   `helpContent.ts` text built from live thresholds; docs.

`types.ts` additions are committed first by the lead, so every agent codes against the same contract.

## Documentation step
`docs/architecture/webapp-and-gui.md`, `docs/architecture/observability-and-apis.md` (new endpoint),
`webapp/src/help/helpContent.ts`, `docs/HOW_TO_GUIDE.md` (Paper Broker sessions section), this plan plus `_task.md` / `_walkthrough.md`.

## Verification
Targeted pytest for the pilots helpers and the API; `npm run --prefix webapp typecheck`; vitest for the touched
screens; a browser check against a live `uvicorn api.pilots_api:app` on a free port; `/code-review high` twice;
`api-parity-reviewer`; `make local-ci`.
