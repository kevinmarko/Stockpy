# Walkthrough: optional $100 minimum per real-money Robinhood BUY (2026-11-25)

## Why
The operator wants real Robinhood buys of $100–$500 on a ~$35K account once they go live. The
per-order cap already existed (`ROBINHOOD_MAX_NOTIONAL_PER_ORDER`, $50 live today). A minimum did
not. The operator chose "round up to $100" for a BUY the risk sizing puts lower. Live stays at the
$50 cap in `review` mode until the tests and studies finish, so the floor ships **off**.

## What changed
| File | Change |
|------|--------|
| `settings.py` | New `ROBINHOOD_MIN_NOTIONAL_PER_ORDER: float = 0.0` (`ge=0`). |
| `shared/env_io.py` | Added to `ALLOWED_KEYS`, so it is GUI-writable like the cap. |
| `settings_keysets.py` | Added to `SAFETY_CRITICAL_KEY_REASONS`, so it is a `DANGEROUS_KEYS` member. It can enlarge a real-money order, so it needs typed confirmation. |
| `execution/queue_builder.py` | `_min_notional()` reads 0 when unset or unreadable. The BUY branch drops a BUY sized at or below 0 first, then applies the floor, then the cap last. A raised intent gets `min_notional_applied` and `sized_notional`. The payload gets `min_notional_per_order` only while the floor is on. |
| `tests/test_queue_min_notional.py` | New. Covers: byte-identical when off, round-up with provenance, cap 500/min 100, today's cap 50 beating min 100, an unsized BUY never rounded up, SELLs untouched, and the setting's contract. |
| `docs/settings_field_census.*`, `docs/settings_liveness.json` | Regenerated. The field is `live_safe`. |
| Docs | `docs/architecture/execution.md`, `docs/GO_LIVE_CHECKLIST.md` (intended go-live values: cap 500, min 100), `docs/RUNBOOK.md`, `docs/HOW_TO_GUIDE.md`. |

## Behaviour
- Off by default, so the queue output is byte-identical. The existing queue goldens and tests pass unchanged.
- With today's live values (cap $50) a $100 floor changes nothing. The cap always wins.
- The agentic preflight is unchanged. It only vetoes, and its whole-share sizing still drops a target below one share's price.
