# Sweep fixes: safety gates (group A) — implementation plan

Scope: 11 code-review sweep findings touching real-money and safety gates (sw149, sw001, sw224,
sw299, sw269, sw152, sw088, sw301, sw084, sw111, sw061, sw096). Verify each against the code first;
skip any that is wrong and say why.

## Approach per finding
1. sw149 — `validate_toggle_write` also refuses keys outside `LIVE_PATCHABLE_KEYS` and any
   `DANGEROUS_KEYS` member (the webapp sends only capability toggle/provider keys).
2. sw001 — add `PAPER_TRADING`, `ROBINHOOD_MAX_NOTIONAL_PER_ORDER` to `SAFETY_CRITICAL_KEY_REASONS`;
   keep `PUT /automation/execution-mode`'s existing confirmation set; mock parity.
3. sw224 — success only for PENDING/ACCEPTED/PARTIALLY_FILLED/FILLED; else `mark_failed`.
4. sw299 — kill-switch parser `allow_abbrev=False`; gate counts prefix / `--flag=value` spellings.
5. sw269 — read settings and kill switch separately; `start_burnin` refuses unknown modes.
6. sw152/sw088 — `allow_live_fetch=False`.
7. sw301 — match receipts by `client_order_id`, else only since the queue's `generated_at`;
   consume placed receipts once; help text.
8. sw084 — provider checks subject active in multi-user mode; deactivation revokes tokens.
9. sw111 — `sleeve_risk_skip_keeping_missing_macro(macro_dto)` for module and lab sleeves only
   (forward-test sleeves documented as intentional). Merge after #1575, #1568, #1567.
10. sw061 — NaN + `data_unavailable` for None/non-finite yield curve, OAS, VIX.
11. sw096 — verify; pin test.

## Tests
A regression test per fix, proven to fail against the pre-fix source.

## Documentation
`docs/known_issues/sweep_safety_gate_fixes_2026_11.md` + README row;
`docs/architecture/execution.md` (sleeve carve-out, DTO, DANGEROUS_KEYS, kill-switch CLI);
`docs/architecture/observability-and-apis.md` (`/llm/setting`, OAuth, `/data/sync`, receipts);
`shared/help_content.py` (receipt matching). CLAUDE.md unchanged (no rule or command changed).

## Gate
Targeted `tests/test_<module>.py` for every touched module + `make local-ci ARGS="--profile quick"`.
