# Paper-lab backtest gate: a market-relative drawdown leg

## Context

The lab's rule 4 sends an arm to paper only if its 2005 to 2026 backtest passes the harness gate:

- DSR > 0.95;
- net Sharpe > 0.5;
- max drawdown < 30%;
- PBO is not measurable for a single-configuration arm.

The backtest window includes 2008, when SPY fell about 55%. Almost any long-only stock book falls
more than 30% in that window: the equal-weight control, raw momentum, low volatility, value and the
random control. So the gate would block most arms for living through the market rather than for
being bad.

Since kevinmarko/Stockpy#1527, a group whose primary control fails the gate does not paper trade at
all. That means a failing equal-weight control would stop L5, L6 and L8 together.

The operator said "just fix that". The fix has to land **before any return is computed**:

- The phase 1 reads run Dec 7–23.
- The coverage passes recorded today state that no return, d_t or gate was computed.

Loosening a gate after seeing results is exactly what pre-registration forbids, so the dated note
records the timing.

## The rule (recommended)

An arm passes the drawdown leg if **either** of these holds:

1. **Absolute (unchanged):** the harness's max drawdown is below 30%.
2. **Relative (new):** the arm's max drawdown is no more than **15 percentage points deeper than
   SPY's** over the same days.
   - Both drawdowns use `validation/lab_stats.py::max_drawdown` on the arm's comparison window.
   - SPY means dividend-adjusted closes, which every lab run already loads as its calendar
     (`CALENDAR_SYMBOL`).
   - The 15 points mirror the lab's existing paper safety stop ("drawdown more than 15 points worse
     than its control's").

The rule can only pass an arm the old rule failed, never the reverse. The other legs stay exactly as
before:

- DSR > 0.95 and net Sharpe > 0.5;
- the stress gate and universe-coverage flags from the harness summary;
- PBO still reported as not measurable.

The new rule fails closed. If the SPY returns are missing or too short (`< lab_stats.MIN_OBS`), the
relative leg is `None` and only the absolute leg counts.

The main platform's deployability gate (`validation/thresholds.py`, `STRATEGY_REGISTRY`) is **not
changed**. This applies to lab gate runs only.

## Changes

### 1. `scripts/lab_backtest.py`

**`gate_book(book, start, study, reports_dir, ..., benchmark=None)`:**
- Keep the harness call as it is.
- Store `harness_deployable` (the harness's own verdict) for the record.
- Compute `drawdown_window` (the arm's), `benchmark_drawdown` (SPY's on the same days) and
  `drawdown_relative_pass`.
- Set `deployable` = DSR pass ∧ Sharpe pass ∧ (absolute drawdown pass ∨ relative pass) ∧
  `stress_gate_passed is not False` ∧ `universe_coverage_ok is not False`.
  - Use the thresholds from `validation.thresholds` (`DSR_MIN`, `NET_SHARPE_MIN`,
    `MAX_DRAWDOWN_MAX`).
  - Add a new module constant `LAB_RELATIVE_DRAWDOWN_POINTS = 0.15`.
- Change `gate_basis` to "DSR, Sharpe and max drawdown (below 30%, or within 15 points of SPY's on
  the same days); PBO not measurable".
- Keep the error path unchanged.

**`main()`:**
- Have the `gate` closure pass `benchmark=` built from `data["adj_close"][CALENDAR_SYMBOL]`
  (`pct_change`).
- The L1, L3, price-study and L9 runners all call `gate(book, start)`, so all of them pick it up
  without changes.

**Terminal read:** print each arm's absolute and relative drawdown legs beside its verdict.

**Module docstring:** one paragraph on the rule.

### 2. `validation/lab_lottery.py`
- The gate count's `"basis"` string matches the new `gate_basis` wording.
- L9's pass count already reads `deployable`, so it follows automatically.

### 3. Tests: `tests/test_lab_backtest.py`, using the existing `FakeHarness` pattern
- An arm with a harness drawdown ≥ 30% but within 15 points of SPY's passes; `harness_deployable` is
  False.
- An arm more than 15 points deeper than SPY's fails.
- An arm under 30% passes with no benchmark.
- A missing or short benchmark means the relative leg is `None` and only the absolute leg decides
  (fail closed).
- The DSR or Sharpe leg failing still fails the arm, whatever its drawdown.
- `gate_basis` pins the new text.
- Update the lottery basis pin if one exists.

### 4. Docs: appended dated notes only, no existing text changed
- **`docs/experiments/lab_README.md`:**
  - The rule above, why (2008), and when it was recorded: before any return, coverage passes only.
  - The caveat that this session can't see the operator's `OUTPUT_DIR/lab_studies/`. A group with
    an already-frozen read keeps the old gate, per the guard's timing rule.
- **`l5`, `l6`, `l7`, `l8` study files:** a short note in each, because they restate "max drawdown
  < 30%".
- **`l9`:** a note that its gate-pass count uses the same rule.
- **`docs/architecture/testing.md`:** test entry. **`docs/architecture/validation-and-signals.md`:**
  a line under the lab runner, if it is described there.
- **`.claude/paper_lab_relative_drawdown_gate_{implementation_plan,task,walkthrough}.md`.**

## Disclosed, not changed: the Sharpe leg

Net Sharpe > 0.5 over 2005 to 2026 is also near what a long-only equal-weight book earns, since
uninvested cash earns 0%. It may fail the equal-weight control on its own. This is market history,
not lab data; nothing has been computed. I'll flag it in the PR and the reply for the operator to
decide. Like this fix, any change to it must land before Dec 7.

## Verification
- **Targeted pytest:**
  - `tests/test_lab_backtest.py`
  - `test_lab_backtest_price_studies.py`
  - `test_lab_backtest_coverage_studies.py`
  - `test_lab_backtest_lottery.py`
  - `tests/test_lab_lottery.py`
  - `tests/test_lab_registry.py`
- **Mutation check:** set the new leg's margin to 0 and confirm the within-15-points test fails.
- **Gate:** `make local-ci ARGS="--profile quick"`, because `scripts/` and `validation/` are runtime
  code.
- **Synthetic end-to-end:** an offline `run_price_study` with `FakeHarness` and a synthetic −50% SPY
  crash prints both legs, and the strict-JSON report carries the new fields.
- **PR:** draft first; self-review the full diff; squash-merge per CLAUDE.md rule 5; sync main.
  Defaults changed: none.
