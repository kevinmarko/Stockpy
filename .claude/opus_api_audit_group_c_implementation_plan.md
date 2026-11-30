# Opus API audit, group C: implementation plan

Scope: 19 audited findings (security / MCP server / stores / data layer). Each is re-verified
against current code, gets a failing regression test first, then a minimal fix.

Order: security first (f0351 SSRF, f0048 lockout, f0763 approval CAS), then MCP-tool honesty
(f0349, f0041, f0039, f0350), then stores (f0784, f0022, f0453), then data layer (f0028, f0027,
f0767, f0771, f0536, f0744, f0334, f0335), then f0712 with webapp parity.

Decisions on the ambiguous ones:
- f0039: the backtrader run exposes no equity curve, so the stats are relabelled as
  underlying-asset buy-and-hold and `deployable` is removed (no ad-hoc thresholds).
- f0349: `size` is not compared to the Kelly cap (weight vs share count, no equity/price
  available); it is validated as finite and positive.
- f0784: several parsable blocks are unusable rather than a list, matching the module's
  "never guessed" rule.
- f0350: coverage below 50% of priced value fails closed.

Documentation: `docs/known_issues/opus_api_audit_security_data_2026_11.md` plus a README row.
No setting, default or `CLAUDE.md` rule changes.

Verification: every test file importing a changed module, then
`scripts/local_ci.py --profile quick`, plus webapp typecheck and vitest for f0712.
