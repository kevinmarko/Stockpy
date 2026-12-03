# Log hygiene, SEC 404 negative cache, FMP quote pass, hourly-bar alignment: implementation plan

Branch `log-hygiene-kelly-edgar-entryprice`. Spec: lead's brief (five items plus a PRAX root-cause check).
Behavior-preserving except item 3b (a real alignment bug, fixed with a failing-first test).

1. Kelly: `sizing/kelly.py` band warning through `warn_once_per_cycle`; add `cached_cycle_value`
   (per-cycle memo, cleared with the cycle state); `engine/advisory.py` verbose win-rate estimate goes
   through it. `tests/_process_global_caches.py` registers `_CYCLE_MEMO` as scoped.
2. EDGAR: `fetch_companyfacts_status` (wrapper keeps `fetch_companyfacts`); `sneqr_live_quality_facts`
   negative entry (`not_found`, 30 d), INFO once, transient failures unchanged. Tests that patched
   `fetch_companyfacts` for this path move to `fetch_companyfacts_status`.
3. Entry price: symbol in the message, once-per-process WARNING keyed by (symbol, entry, price, reason).
   3b: localize naive hourly stamps from ET to UTC in `_maybe_fetch_intraday_hold_period`; bump
   `hold_window_bars._FORMAT_VERSION`.
4. Paper marking: `_warn_unpriced_once` keyed by (ET date, frozenset(symbols)).
5. `_quotes_one_by_one`: remove the wall-clock budget and the misleading WARNING; fix docstrings.

Documentation: `docs/known_issues/log_hygiene_kelly_edgar_entryprice_2026_12.md` plus the top row of
`docs/known_issues/README.md`. CLAUDE.md/AGENTS.md need no change (no rule, command or top-level fact moved).

Tests: failing-first on origin/main for every new behavior test (see walkthrough).
