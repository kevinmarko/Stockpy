# Watch alert digest: implementation plan

Operator request (2026-12-21): "Batch the alerts". At 10:15 that day one cycle fired 63 watch alerts. Sent
one by one:
- two pushes were lost to ntfy's rate limit (HTTP 429);
- 63 LLM commentary calls were made in about a second.

## Change
1. `watch_engine.digest_watch_alerts(alerts, threshold=None)`. With more than
   `WATCH_ALERT_DIGEST_THRESHOLD` alerts (new setting, default 5, 0 = off) it returns ONE `WatchAlert`:
   - `rule_type="digest"`, `symbol="*"`, title "InvestYo 🔔 N watch alerts";
   - the body is grouped by transition (or conviction threshold), largest group first, 15 symbols per
     line then "+N more", capped at 3,000 chars (ntfy's message limit is 4,096 bytes);
   - it takes the highest member priority;
   - on any error it returns the alerts unchanged (never loses an alert).
2. `pipeline/agentic_queue.run_watch_engine` digests between evaluate and dispatch, so the digest rides the
   existing outbox / `[Delayed]` retry / restart replay. The state save, ownership guard and return value
   (every evaluated alert) are unchanged.
3. No LLM commentary for a digest. `_fetch_alert_commentary` returns None for it, and the dispatcher's
   worker counts it as template-only, not failed.
4. The setting is registered in `shared/env_io.py` ALLOWED_KEYS and `pilots/settings_domains.py`.

## Tests
`tests/test_watch_alert_digest.py` (10). The existing watch tests (144) are unchanged and pass.

## Docs
- `docs/HOW_TO_GUIDE.md` (Symbol Watch Alerts: how it works)
- `docs/architecture/testing.md`
- the follow-up note in `docs/known_issues/xsec_momentum_short_bar_window_2026_12.md`

## Defaults changed
New `WATCH_ALERT_DIGEST_THRESHOLD`=5, on by default (it's a feature). With more than 5 alerts in a cycle,
you get one push instead of N.
