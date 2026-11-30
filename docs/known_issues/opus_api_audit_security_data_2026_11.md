# Opus API audit, group C: security, MCP server, stores and data layer (2026-11-30)

An automated code audit produced 19 findings in this group. Each was re-verified
against the code before changing it; all 19 were real. Every fix has a regression
test that failed on the previous code. Plan/task/walkthrough:
`.claude/opus_api_audit_group_c_{implementation_plan,task,walkthrough}.md`.

## Security

| Finding | Root cause | Fix | Test |
|---|---|---|---|
| f0351 SSRF | `compare_screen_snapshots` built `http://localhost:5173{route}` from an unnormalized route; `route="@attacker.example/x"` made `attacker.example` the host. | `investyo_mcp_server.py::_local_pwa_url` forces a leading `/`, refuses `@`, backslash, `//` and whitespace/control characters, and asserts the parsed host is `localhost:5173`. A refused route returns a message and never fetches. | `tests/test_investyo_mcp_server_audit_group_c.py` |
| f0048 lockout | `record_login_failure` set `locked_until` only when `fail_count == THRESHOLD`; after the first lock expired the count kept growing and never re-locked (unlimited brute-force budget). | `mcp_oauth_store.py`: an expired lock resets `fail_count`/`locked_until` before incrementing; locks on `>=`. | `tests/test_mcp_oauth_store.py::test_lockout_relocks_after_first_lock_expires` |
| f0763 approval race (real-money gate) | `LiveTradeProposalStore._transition` (approve/reject/mark_*) was read-then-write with no status predicate, so a concurrent approve+reject was last-commit-wins and a late reject could overwrite `executing`. | `execution/live_trade_proposals_store.py::_transition` is one `UPDATE ... WHERE token=? AND status IN (from) [AND not expired]` with a rowcount check; 0 rows re-reads and raises `NotFound`/`AlreadyDecided`. Same pattern `claim_for_execution` already used. | `tests/test_live_trade_proposals_store.py` (two stores on one temp DB; the competing write is injected between the first store's read and its UPDATE) |

## MCP server

- **f0349** `validate_order_compliance`: an unrecognized side now FAILs (`buy`/`long`/`sell` only), a non-finite or `<= 0` size FAILs, and a `DailySignals` row older than 5 days makes the Kelly check UNAVAILABLE. Input checks only ever add FAILs, never a PASS, so a bad input cannot turn an UNAVAILABLE verdict into PASSED. **Not done:** `size` is not compared to the Kelly cap, because the cap is a portfolio weight while `size` is a share count and the tool has no equity/price to convert.
- **f0041** `get_portfolio_summary`: a missing or non-finite quote shows `N/A` and is excluded from the unrealized P&L and holdings totals; the number of unpriced positions is disclosed.
- **f0039** `run_backtest`: the Sharpe/MaxDD came from buy-and-hold price returns, not the strategy (`run_backtrader_simulation` exposes no equity curve, so computing them from it was not small). They are now `underlying_sharpe` / `underlying_max_drawdown` with a `stats_basis` note, and the ad-hoc `deployable` verdict is removed (the real gate is `validation/harness.py`). The backtest tear-sheet widget shows the two as "Asset Sharpe (B&H)" / "Asset Max DD (B&H)". `total_return` still comes from the real backtrader run.
- **f0350** `run_stress_scenario_simulation`: positions with no bars in the window were dropped while their weight stayed in the denominator, and missing days were zero-filled. Weights are now renormalized over covered positions, days missing for any covered symbol are dropped (inner alignment), uncovered symbols and the covered share are reported, and coverage under 50% of priced value fails closed with the reason.

## Stores and data layer

- **f0784** `execution/agentic_inputs.py::_from_content_blocks`: several JSON blocks whose join is not JSON returned only the first. More than one parsable block is now unusable (`(False, None)`, so assemble exits 2), consistent with the module's "never guessed" rule.
- **f0022** `prompt_registry/store.py::LocalJSONStore.publish` replaced a corrupt registry with an empty manifest and atomically overwrote it. Only an absent file starts fresh; a corrupt/unreadable one raises `RegistryFetchError`.
- **f0453** `yaml_comment_io.py::write_yaml_preserving_header` opened the target with `"w"` before `dump_yaml`, so a representer error emptied `watch_rules.yaml`/`registry.yaml`. It now serializes first, writes a sibling temp file, fsyncs and `os.replace`s, cleaning the temp on failure.
- **f0028** `data/sentiment_sources.py`: EDGAR documents were stamped at `filingDate` 00:00 UTC (19:00/20:00 ET the day before), a lookahead. `_edgar_filing_stamp` uses `acceptanceDateTime` when the submissions feed has it, else 20:00 America/New_York on the filing date (EFTS `file_date` is date-only).
- **f0027** same file: the EFTS path scored `"<entity> <form> filing"` for 10-K/10-Q hits with no body and for every other form. Those hits are skipped; no synthesized text is scored.
- **f0767** `data/attention_sources.py::resolve_article_title`: the bare ticker was tried first, so F/T/V/CAT/KEY/NOW resolved to unrelated articles. The company name (then its legal-suffix-stripped form) comes first; the ticker is used only with no usable company name, length >= 4 and not in a small ambiguous-word list. With a company name that does not resolve, the ticker is never a fallback.
- **f0771** `data/historical_store.py::get_sentiment_aggregate_by_symbol`: the numerator summed `final_weighted_score` over all rows while the denominator skipped NULL `credibility_weight`, so a mixed day left [-1, 1]. Both sums are now over the same (non-null) rows; none weighted gives NaN. Bot ratio and mean credibility still describe all rows.
- **f0536** `data/sneqr_quality_facts.py`: with no `max_period_age_days` any old `GrossProfit` beat a fresher revenue-minus-cost period. Both candidates now carry their `period_end` and the later wins (tie: `GrossProfit`).
- **f0744** `engine/agent_sentiment.py`: credibility was invented as 0.5 with no news or no scores. It is now `None` with `credibility_unavailable` set; `SentimentResult.credibility_score` is already `Optional` and its consumers handle `None`.
- **f0334** `cache/cache_store.py::get_history_incremental`: the delta fetch started the day after the last cached bar, so a partial in-progress last bar was never refreshed. It starts at the last bar (inclusive); the existing `duplicated(keep="last")` merge replaces it.
- **f0335** same file: `@cached` stored `None`/empty results for the full TTL, and the cold history path persisted an empty frame. Neither is stored now.
- **f0712** `pilots/portfolio.py::serialize_portfolio`: `total_unrealized_pl` silently skipped positions with a missing/NaN P/L. It is now `None` when any position lacks a finite P/L (a true `0.0` only for no positions), with `unrealized_pl_missing_count`. Webapp: `types.ts` (`number | null`, optional count), honest mock fixture `MOCK_PORTFOLIO_UNPRICED`, Dashboard/Portfolio screens render "—" with a neutral colour; `mock.test.ts` covers it. Verified with typecheck and vitest; no browser check was possible in this session.

## Behaviour changes to note

- `run_backtest` JSON drops `sharpe`, `max_drawdown`, `deployable` (renamed/removed, see f0039); an MCP client reading them must switch.
- `GET /portfolio` `total_unrealized_pl` can be `null`.
- Attention scores for symbols with no company name and a short ticker are now NaN instead of a possibly unrelated article's pageviews.
- Date-only EDGAR documents arrive about 20 hours later in the as-of timeline than before (correctly).
