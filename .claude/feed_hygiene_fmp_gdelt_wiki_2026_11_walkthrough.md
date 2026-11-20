# Feed hygiene - walkthrough

Live probe (2026-11-20, key read from the main checkout's env, not printed): `economics-calendar` HTTP 404; `economic-calendar` 200, 583 rows.

Design notes
- `FMPNotFound(FMPUnavailable)` carries `repeat`; existing handlers are unchanged. fmp_feeds_market logs a repeat at DEBUG. Nothing is latched on a 404.
- Plan-skip file is read only to choose a log level; read before this process persists its own entry.
- WATCHLIST: strips per token (not the whole value) so existing behavior for a stray mid-list `# fragment` token is unchanged (still rejected with a warning).
- Wikipedia: stripped candidate is last and needs >= 2 words, to avoid resolving "Apple Inc." to the fruit article.
- `tests/test_fmp_client.py::client_settings` now isolates the plan-skip file.
