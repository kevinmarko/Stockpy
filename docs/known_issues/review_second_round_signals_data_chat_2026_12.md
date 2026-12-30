# December 30 review, second round: signals, data, summary and chat fixes

Eleven small fixes from the December 30 code review, one commit each. A twelfth finding is left open
(last section). Tests ran in a cloud session with stand-ins for the packages missing there; the full
`make local-ci` was not run.

| # | What went wrong | Fix |
|---|---|---|
| 1 | `signals/lgbm_ranker.py` compared the registry row's `artifact_file` with `None`, so a model that passed the gate still read as not deployable. Latent: today's model does not pass. | The gate names the newest saved pickle. No pickle, or a newer unmeasured one, stays off. |
| 2 | A moved earnings date left its old row behind and readers took the earliest, so `Earnings_Date` / `Days_To_Earnings` showed the old date. | `get_earnings_events` and `next_earnings_by_symbol` take `prefer_latest_fetch`; the display read and the live blackout read use it. An empty latest fetch keeps the stored date. **Study arm H's read is unchanged** so its rule does not change mid-study. |
| 3 | The end-of-day summary used the UTC date, so a run after 7 PM Eastern reported no closed trades for the day. | Exit times are compared on the US/Eastern date. Still before trading costs: the trade store records none. |
| 4 | Sector exposure reported 0.0% of equity when equity was unknown, and counted an unpriced holding as $0. | The share is NaN (`pct_label` "unknown"); unpriced holdings are listed in `unpriced_symbols`. The MCP table in `investyo_mcp_server.py` still formats the raw number and would print `nan%`; use `pct_label` there. |
| 5 | Ulcer index and the per-regime max drawdown missed a loss on the first day. | The peak is floored at the starting 1.0, as `compute_max_drawdown` does. |
| 6 | `compute_numba_backtest_metrics` turned an unmeasured Sharpe, ulcer index, UPI or profit factor into 0.0. | They stay NaN. (`validation.metrics` itself still returns 0.0 for a UPI or profit factor with no gains; pinned by its tests, not changed.) |
| 7 | Holdings advice read "up -12.00%" / "lock in -12.00%" for a loss, and a made-up "0.00%" when dividends had paid back the whole cost. | Says down / at a loss of; says the percentage can't be measured when break-even is 0 or less. Leading phrases unchanged. |
| 8 | Fundamentals backtests could use a filing on the day it was filed. | `_pit_asof_frame` shows a row from the session after its date. Backtest only; stored validation results were not re-run and may move slightly. |
| 9 | AI Chat's three Claude ids and the default were retired models, so every Claude choice failed. | New setting `ANTHROPIC_CHAT_MODEL` (default `claude-sonnet-5-6`) drives the default, the list and the chat route. The generated settings census and liveness files were not regenerated. |
| 10 | Live-trade approvals showed "expires in 5h" for a 5-minute proposal outside UTC. | Proposal times are sent with `+00:00`. |
| 11 | Rule Tests entry and adoption times showed 4 to 5 hours late. | Naive store times are sent as UTC. |

## Left open: the EDGAR backfill replaces that day's live fundamentals row

`fundamentals_history` is keyed by `(symbol, as_of)`. A backfill row whose filing date is a day that
already has a live row replaces it (and a live write on a filing day replaces the EDGAR row). One row
cannot hold both without mixing a provider `info` payload with point-in-time ratios, and making
`_read_fundamentals_row` skip EDGAR rows only moves the loss to the EDGAR row. The clean fix adds
`source` to the primary key, which means rebuilding the table on the live database. That was not done
from a cloud session: it needs a backup and a run on the machine that owns the data.
