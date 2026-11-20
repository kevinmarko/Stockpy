# Feed hygiene (FMP / GDELT / Wikipedia / WATCHLIST) - implementation plan

Scope: bug fixes only; no new settings flags; no change to what trading data is fetched (except the wrong FMP economic-calendar path).

1. FMP `economics-calendar` -> `economic-calendar` (live probe first); `FMPNotFound` + log-once for repeated 404s.
2. `_mark_endpoint_dead`: INFO instead of ERROR when `fmp_plan_skips.json` already records the endpoint. Log level only.
3. `FMP_NEWS_ENABLED` description text corrected.
4. `load_env_watchlist`: value starting with `#` is blank; strip trailing ` # note` per token.
5. GDELT: per-ticker cooldown skip lines at INFO via `GDELTCooldownOpen`.
6. Wikipedia: legal-suffix-stripped fallback title (>= 2 words remaining); module throttle + bounded 429 retry.

Docs: `docs/FMP_INTEGRATION.md`, `docs/known_issues/feed_hygiene_log_noise_2026_11.md` + README row; regenerate settings census/liveness (settings.py description changed).
Verification: touched modules' tests, then `make ci`.
