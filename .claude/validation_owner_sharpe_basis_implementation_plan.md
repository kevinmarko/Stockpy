# Validation owner Sharpe basis — implementation plan (for review, nothing built)

Slug: `validation_owner_sharpe_basis`. Evidence and decision: `.claude/validation_owner_sharpe_basis_finding.md`.
Tier: validation/execution gating ("Everything else" in CLAUDE.md): plan reviewed first, branch + PR, `make local-ci`
table in the PR. Feature-freeze status: measurement/observability of existing behavior — allowed.

## Decision being implemented

Keep the full-sample basis as the pass/fail judgment (no verdict logic change, no threshold change,
`RISK_GATE_VALIDATION_OWNER_ENABLED` untouched). Make the verdict say how much real evidence stands behind the
number. Reject the CPCV nanmean basis.

## Phase A — in scope, small, additive (recommend doing now)

Goal: the preflight / risk-gate reason for V3X reads "fails on its own: DSR(15 trials)=0.132, Sharpe=0.134 —
replay active on 619 of 5004 days since 2024-06-06; active-span Sharpe 0.26" instead of just the two failed
numbers.

1. `validation/paper_rules_replay.py` — add `active_span_metrics(returns)` next to `headline_metrics`: first
   non-zero-return date, `active_days`, `total_days`, `active_share`, active-span Sharpe/MaxDD via the same
   `sharpe_ratio` / `_max_drawdown`. Returns `None` fields (never 0.0) when the series has no non-zero day or
   fewer than 2 active days (CONSTRAINT #4). Pure function, vectorized.
2. `scripts/refresh_validations.py::_compute_paper_rules_family` (diagnostics assembly, ~L3277) — add
   `headline["active_span"] = prr.active_span_metrics(sim.returns)` per variant. Additive key; old reports lack
   it, so every consumer must treat it as optional.
3. `execution/validation_owner.py::_resolve` — read `vdiag.headline.active_span` if present and (a) append it to
   `metrics` (`active_days`, `first_active_date`, `active_span_sharpe`), (b) add one clause to the failure /
   pass reason. It is **never** part of the `failures` list and never changes `deployable`. Missing key (old
   report) → clause omitted, not fabricated. Update the module docstring (gate list now says what is
   disclosed).
4. `scripts/preflight_check.py::check_validation_reports` — no logic change; the reason string passes through.
   Confirm the message length stays readable.
5. Tests (targeted only):
   * `tests/test_paper_rules_replay.py`: `active_span_metrics` on an all-zero series (None, not 0), a series
     flat then active (first date, counts, Sharpe equals `sharpe_ratio` of the tail), one active day.
   * `tests/test_validation_owner.py`: verdict unchanged for a fixture with and without `active_span`
     (same `deployable`, same failures); reason contains the clause only when the key exists; non-finite
     `active_span_sharpe` → clause omits the Sharpe, never `0.0`.
   * `tests/test_refresh_validations.py`: diagnostics include `headline.active_span` for every variant.
   * Run: `pytest tests/test_validation_owner.py tests/test_paper_rules_replay.py tests/test_refresh_validations.py`
     only (not the full suite; another session may be running one on this 16 GB Mac). `make local-ci` once at
     PR time, serialized.
6. Regenerate the reports once after merge (`python -m scripts.refresh_validations --strategies
   paper_rules_family --workers 4`) so the live diagnostics carry the new key; until then the clause is simply
   absent (fail-soft).

Docs touched in Phase A (documentation is part of the deliverable):

* `docs/VALIDATION_STRATEGY_FIX_LOG.md` — dated entry: V3X honest FAIL, why two Sharpe bases disagree (NaN-path
  averaging, flat history), the new disclosure.
* `docs/architecture/validation-and-signals.md` — `paper_rules_replay` section: `headline.active_span`.
* `docs/architecture/execution.md` — validation owner: judged basis (full-sample) stated explicitly, disclosure
  clause, "CPCV mean-OOS is not the judged basis and why".
* `docs/RUNBOOK.md` — only if the preflight `validation_reports` wording an operator sees changes meaningfully
  (check the existing paper_rules paragraph first).
* `docs/FEATURE_TIER_HISTORY.md` — one dated line.
* `CLAUDE.md` / `AGENTS.md` (mirrors): **no change** — no rule, command or top-level fact changes.
* `docs/settings_field_census.*` / `settings_liveness.json`: no new setting in Phase A, so not regenerated.

Risk: none to trading — the verdict inputs are unchanged and the new data is read-only text. Only failure mode
is a malformed `active_span` mapping; guard with `isinstance(..., Mapping)` and `_finite` like the neighbouring
reads, and fail soft (clause omitted).

## Phase B — needs an operator decision before any code

Problem: `validation/metrics.py::run_cpcv_evaluation` takes `mean_oos_sharpe` / `mean_oos_max_dd` with
`_nanmean_or`, dropping every NaN path and never reporting how many. With the OOS gate on, those are the
harness's gate numbers. 17 of 46 latest CPCV reports have NaN paths (28/45 for all HMM-gated paper_rules
variants and `vrp_premium_selling`; 36/45 for the credit spreads; 6/45 for four EDGAR-PIT modules).

Options (a threshold or fail-closed rule is a behavior change, hence the decision):

1. **Disclose only:** add `oos_paths_total` / `oos_paths_valid` to `ValidationReport` and the summary JSON;
   show in preflight research lines. No gate change.
2. **Fail closed on sparse evidence:** `deployable=False` when valid-path fraction < X (X to be chosen by the
   operator; it is a new threshold in `validation/thresholds.py`). Would flip some currently-passing standalone
   strategies, so it needs its own run of `refresh_validations` and a fix-log entry per strategy.
3. **Leave as is** (not recommended: the nanmean silently turns "traded in 2 of 10 blocks" into a flattering
   Sharpe).

Recommendation: 1 now (cheap, honest), decide on 2 once we see which strategies it would flip. Touches
`validation/metrics.py`, `validation/harness.py`, `docs/signals/<name>.md` Backtest Validation sections for any
strategy whose status changes, and `docs/VALIDATION_STRATEGY_FIX_LOG.md`.

## Not in this plan

* Extending the PIT HMM macro history (why `reading_available_pct` is 13%): investigate separately; it would
  give the replay real evidence for 2007–2022 and may dissolve the question.
* Isolating the 0.134 → 0.090 input drift between the 11:27 family report and my rebuild (see finding, item 7).
  Worth a short follow-up: diff the macro store / bars between runs.
* Any change to thresholds, `DSR_MIN`, or the family trial count.

## Review checklist

* Agree Phase A leaves verdicts bit-identical (tests assert it).
* Agree the CPCV nanmean basis is rejected.
* Pick Phase B option 1/2/3.
