# MCP tools and alerts: bug fixes (2026-12-30)

Six fixes from the December 30 review, one commit each.

| Id | What was wrong | What changed |
|---|---|---|
| S4-9 | `update_watch_rules("update")` deleted the symbol's other rules and saved rules the engine ignores. | Matches on symbol and trigger, keeps fields not passed, validates with the loader's own `watch_engine.parse_watch_rules`. |
| S4-10 | `configure_alerts` wrote `alert_config.json`; nothing read it. | `notifier.send()` honours its channels. `event_enabled()` is asked by the conviction watch alerts, the cycle's error push and the model staleness alert. No sender exists for a failed PIT audit; the tool says so. |
| S4-11 | With no ntfy topic, alerts went to a fixed public topic and were reported delivered. | Nothing is sent; the channel is reported as failed. |
| S4-12 | A personal address was the default mail recipient and in the EDGAR User-Agent. | `ALERT_EMAIL_TO` is required for mail. EDGAR sends `settings.EDGAR_USER_AGENT`, else a project-only string. |
| S4-15 | `trace_webapp_network` sent no token and called a 401 "503 OFFLINE". | Sends `STATE_API_TOKEN`; reports the server's own status. |
| S4-17 | Three tools read `DailySignals`, which has no writer. | They read `state_snapshot.json` first (`docs/known_issues/daily_signals_missing_table.md`). |

Check before the first run with these changes:

- `ALERT_NTFY_TOPIC`, `ALERT_EMAIL_TO` and `EDGAR_USER_AGENT` in `.env`: alerts that relied on a built-in value now stop.
- An `alert_config.json` already in the checkout takes effect now. Older ones also hold a copy of the channel list; delete that key (or the file) to go back to `ALERT_CHANNELS`.
- A valid order now gets `INCOMPLETE` from `validate_order_compliance`, never `PASSED`, because the size is not checked.
