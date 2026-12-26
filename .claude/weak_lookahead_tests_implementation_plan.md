# Weak lookahead tests: implementation plan (approved by the operator, 2026-12-26)

**Problem.** An audit of the lookahead test files that do not use `tests/lookahead_check.py` planted one
leak at a time. Several tests could not fail for what they claim to check.

**Design.** Fix each at its cause: a drifting future and a direct look at the half-life's input (pairs);
a redirect that keeps the class, plus a positive control (news signal); the feature builder and the
training labels instead of identical inputs (HMM, LightGBM); indicators computed on all bars before
comparing (bar store); future data really injected, a fixed clock and published-before/after pairs
(sector heat); the whole day compared (sentiment index).

No production code changes. **Documentation:** `docs/architecture/testing.md`.
