"""
validation/thresholds.py
========================
Single source of truth for all deployability gate thresholds used by:
  - validation/harness.py  (``ValidationReport.deployable``)
  - gui/strategy_health.py (``DeployabilityGate`` evaluations)

**Never hard-code these numbers elsewhere.** Any caller that needs to check or
display a threshold must import from this module so the GUI and the validation
harness can never drift apart.

Threshold semantics
-------------------
``PBO_MAX``            — Probability of Backtest Overfitting must be BELOW this.
``DSR_MIN``            — Deflated Sharpe Ratio must be ABOVE this.
``NET_SHARPE_MIN``     — Net-of-cost Sharpe must be ABOVE this.
``MAX_DRAWDOWN_MAX``   — Max Drawdown (fraction, e.g. 0.30 = 30 %) must be BELOW this.
``STRESS_MAX_DRAWDOWN`` — Options-selling tail-scenario max-drawdown limit (50 %).
                          Applied by ``passes_stress_gate()`` in
                          ``validation/stress_scenarios.py``.
``FAMILY_WISE_ALPHA``  — Target false discovery rate for the Benjamini-Hochberg
                          correction applied ACROSS the full family of signal
                          modules (not just one strategy's own trials). Applied
                          by ``validation/multiple_testing.py::benjamini_hochberg``.
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# Standard deployability gates (all strategies)
# ---------------------------------------------------------------------------
PBO_MAX: float = 0.50
"""Probability of Backtest Overfitting must be strictly less than this."""

DSR_MIN: float = 0.95
"""Deflated Sharpe Ratio must be strictly greater than this."""

NET_SHARPE_MIN: float = 0.50
"""Net-of-cost Sharpe Ratio must be strictly greater than this."""

MAX_DRAWDOWN_MAX: float = 0.30
"""Maximum Drawdown (fractional) must be strictly less than this."""

# ---------------------------------------------------------------------------
# Options-selling tail-scenario gate (options-selling strategies only)
# ---------------------------------------------------------------------------
STRESS_MAX_DRAWDOWN: float = 0.50
"""Max Drawdown limit for each dated shock window (Lehman/Volmageddon/COVID/Yen).
Strategies exceeding this in *any* window are not deployable."""

# ---------------------------------------------------------------------------
# Multiple-testing correction across the signal-module family
# (validation/multiple_testing.py)
# ---------------------------------------------------------------------------
FAMILY_WISE_ALPHA: float = 0.05
"""Target false discovery rate for the Benjamini-Hochberg correction applied
across the full family of signal modules (see signals/registry.py) and their
trials — distinct from any single strategy's own within-strategy DSR/PBO
gates above, which do not account for testing ~17 modules independently."""

# ---------------------------------------------------------------------------
# Liquidity floor (what a backtest may hold)
# ---------------------------------------------------------------------------
MIN_MEDIAN_DOLLAR_VOLUME: float = 1_000_000.0
"""A backtest may hold a name only while its median daily dollar volume
(as-traded close x as-traded volume) is at least this. Chosen by the operator on
2026-12-28, before any result under the rule was seen. A research setting: do not
tune it until a strategy passes. See ``validation/liquidity_floor.py``."""
DOLLAR_VOLUME_WINDOW: int = 20
"""Sessions in the liquidity floor's median."""
DOLLAR_VOLUME_MIN_SESSIONS: int = 15
"""Measured sessions the window needs; fewer and the name is not eligible."""

# ---------------------------------------------------------------------------
# Universe coverage gate (cross-sectional strategies)
# ---------------------------------------------------------------------------
MIN_UNIVERSE_COVERAGE_PCT: float = 0.90
"""Fraction of a strategy's declared universe (``STRATEGY_REGISTRY[name][2]``)
that must have actually been fetched this run for the run's deployability
verdict to be trusted. A cross-sectional strategy's PBO/DSR/Sharpe/MaxDD
depend on ITS ENTIRE UNIVERSE — dropping tickers that failed to download
(never fabricated — CONSTRAINT #4, see ``scripts/refresh_validations.py``'s
``_download_closes``) is correct, but a strategy whose universe was only
partially fetched (e.g. concurrent FMP rate-limit throttling under multiple
simultaneous validation runs sharing one machine) computes a confident-
looking verdict off a random subset that can flip run-to-run with zero code
changes. Below this threshold, ``ValidationReport.deployable``
(validation/harness.py) fails closed regardless of how the other four gates
read — see ``ValidationReport.universe_coverage_ok`` and
``docs/known_issues/xsec_universe_coverage_concurrency_variance.md``.
Applies uniformly to every adapter; single-ticker adapters are always
1/1 = 100% coverage by construction, so this is a structural no-op for
them."""

# ---------------------------------------------------------------------------
# Pairs Trading Thresholds
# ---------------------------------------------------------------------------
PAIRS_ENTRY_Z_SCORE: float = 2.0
PAIRS_STOP_LOSS_Z_SCORE: float = 4.0
PAIRS_ADF_EXIT_PVALUE: float = 0.10
