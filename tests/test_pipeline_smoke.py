"""
tests/test_pipeline_smoke.py
============================
End-to-end smoke tests for the InvestYo advisory pipeline.

All network I/O is monkeypatched — no live API calls are made in this file.

TestAdvisoryOverlayPipeline
    The daemon's advisory loop via pipeline.production_steps.AdvisoryOverlayStep
    (the main.run_once() version was archived to legacy/tests/ in step 5.5):
      • Fills ctx.recommendations and the Advisory_* dashboard columns.
      • Dead-letter: one rigged symbol failure → 1 error + N-1 recommendations,
        no unhandled exception propagates out of the step.
      • All-failure universe never raises.

TestAdvisoryTailoringRules
    Advisory engine holding-aware overlay via engine.advisory.evaluate():
      • Case B: held position + high cumulative dividends + weak signal → HOLD
        (dividend-hold bias rule fires; BUY is suppressed).
      • Case A: held position below cost + bearish 30-day forecast → SELL
        (loss-escalation rule fires regardless of raw signal).
      • Non-held + bullish strategy signal + positive GARCH vol → BUY with
        0 < suggested_position_pct ≤ CONFIG["max_single_position_pct"].

TestNoOrderFunctions
    Static source-code guard (AST walk):
      • No Python module outside execution/ defines a function whose name
        matches the order-submission patterns (submit_order, buy_order,
        sell_order, place_order, place_equity_order, place_option_order, or
        any function starting with "place_").
      • Backtrader notify_order callbacks and auditor mock stubs are excluded.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Optional
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest
from tests._repo_walk import iter_repo_files

if TYPE_CHECKING:
    from engine.advisory import Recommendation


# ---------------------------------------------------------------------------
# Shared helpers / factories
# ---------------------------------------------------------------------------

def _make_bars(n: int = 252, start_price: float = 100.0) -> pd.DataFrame:
    """Synthetic OHLCV DataFrame for monkeypatching the market provider."""
    idx = pd.date_range(end=datetime.today(), periods=n, freq="B")
    closes = np.linspace(start_price * 0.90, start_price, n)
    return pd.DataFrame(
        {
            "Open":   closes * 0.999,
            "High":   closes * 1.005,
            "Low":    closes * 0.995,
            "Close":  closes,
            "Volume": np.full(n, 100_000, dtype=float),
        },
        index=idx,
    )


def _make_quote(price: float = 100.0, is_stale: bool = False):
    """Return a real Quote stub (uses the actual Quote frozen dataclass)."""
    from data.market_data import Quote
    return Quote(
        symbol="TEST",
        price=price,
        bid=price - 0.01,
        ask=price + 0.01,
        timestamp=datetime.now(timezone.utc),
        is_stale=is_stale,
        source="test",
    )


def _make_market_provider(
    price: float = 100.0,
    bars: Optional[pd.DataFrame] = None,
    fundamentals: Optional[Dict[str, Any]] = None,
) -> MagicMock:
    """MagicMock implementing MarketDataProvider with deterministic data."""
    provider = MagicMock()
    provider.get_latest_quote.return_value = _make_quote(price)
    provider.get_intraday_bars.return_value = (
        bars if bars is not None else _make_bars(252, price)
    )
    provider.get_fundamentals.return_value = fundamentals or {}
    return provider


def _make_snapshot(positions: Optional[Dict] = None) -> MagicMock:
    """MagicMock with attributes expected by run_once() → _log_summary()."""
    snap = MagicMock()
    snap.positions = positions or {}
    snap.buying_power = 10_000.0
    snap.total_equity = 100_000.0
    snap.total_dividends = 0.0
    snap.fetched_at = datetime.now(timezone.utc)
    snap.age_hours.return_value = 0.5
    snap.is_stale.return_value = False
    return snap


def _make_position(
    symbol: str,
    quantity: float = 10.0,
    average_cost: float = 100.0,
    dividends_received: float = 0.0,
    current_price: float = 100.0,
) -> MagicMock:
    """MagicMock PortfolioPosition with explicit numeric attributes."""
    pos = MagicMock()
    pos.symbol = symbol
    pos.quantity = quantity
    pos.average_cost = average_cost
    pos.dividends_received = dividends_received
    pos.current_price = current_price
    pos.market_value = quantity * current_price
    pos.unrealized_pl = quantity * (current_price - average_cost)
    pos.name = symbol
    return pos


# Deterministic indicator dict used as the ProcessingEngine return value.
_MOCK_TECH: Dict[str, Any] = {
    "RSI": 55.0,
    "RSI_2": 40.0,
    "MACD_Line": 0.5,
    "MACD_Signal": 0.3,
    "ATR": 2.5,
    "SMA_50": 98.0,
    "SMA_200": 95.0,
    "Aroon Oscillator": 60.0,
    "Chandelier Exit": 92.0,
    "Sortino Ratio": 0.8,
    "Max Drawdown": -0.12,
    "RS vs SPY": 0.03,
    "RS-MACD": 0.2,
    "ROC_12M": 0.08,
    "ROC_6M": 0.04,
    "Momentum_Vol_Scaled": 0.01,
    "Realized_Vol_60D": 0.18,
    "VaR 95": -0.02,
    "Coppock Curve": 0.0,
    "Aroon Up": 80.0,
    "Aroon Down": 20.0,
    "Realized Slippage": 0.0,
    "Options IV Edge": 0.0,
    "CoVaR Proxy": 0.0,
}


# ---------------------------------------------------------------------------
# TestAdvisoryOverlayPipeline
# ---------------------------------------------------------------------------

class TestAdvisoryOverlayPipeline:
    """
    Smoke tests for the daemon's advisory loop,
    ``pipeline.production_steps.AdvisoryOverlayStep`` (which replaced
    ``main.run_once()``'s advisory loop; the run_once() version of this class
    was archived to ``legacy/tests/`` in shrink step 5.5).

    The market provider, the input builders and ``engine.advisory.evaluate``
    are patched at the seams the step imports them from, so each test runs
    fully offline.
    """

    @pytest.fixture(autouse=True)
    def _offline_inputs(self, monkeypatch):
        monkeypatch.setattr("data.market_data.get_provider", lambda: _make_market_provider())
        monkeypatch.setattr("pipeline.advisory_inputs.fetch_bars_for_universe",
                            lambda symbols, market: {})
        monkeypatch.setattr("pipeline.advisory_inputs.build_context_extras",
                            lambda symbols, bars, macro, market, **_kw: {})

    def _neutral_macro(self) -> MagicMock:
        m = MagicMock()
        m.market_regime = "RISK ON"
        m.hmm_risk_on_probability = None
        m.vix_value = 15.0
        return m

    def _good_rec(self, symbol: str) -> "Recommendation":
        from engine.advisory import Recommendation
        return Recommendation(
            symbol=symbol,
            action="HOLD",
            strategy="smoke_test",
            conviction=0.60,
            rationale=f"Smoke-test HOLD for {symbol}.",
            suggested_position_pct=0.0,
            forecast=105.0,
            key_indicators={"score": 55.0, "rsi": 52.0},
            data_quality="OK",
        )

    def _run(self, monkeypatch, positions: Dict[str, Any], evaluate):
        from pipeline.context import RunContext
        from pipeline.production_steps import AdvisoryOverlayStep

        monkeypatch.setattr("engine.advisory.evaluate", evaluate)
        ctx = RunContext(
            force_account=False,
            started_at=datetime.now(timezone.utc),
            watchlist_file="watchlist.txt",
            fetch_account_snapshot_fn=lambda *a, **kw: None,
            build_macro_dto_fn=lambda: None,
            get_provider_fn=lambda: None,
            fetch_bars_fn=lambda *a: {},
            build_context_extras_fn=lambda *a: {},
            advisory_evaluate_fn=lambda *a, **kw: None,
        )
        ctx.snapshot = _make_snapshot(positions=positions)
        ctx.symbols = sorted(positions)
        ctx.macro_dto = self._neutral_macro()
        ctx.dashboard_df = pd.DataFrame({"Symbol": list(ctx.symbols)})
        AdvisoryOverlayStep().run(ctx)
        return ctx

    def test_returns_recommendations_shape(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The step fills ctx.recommendations and the Advisory_* columns."""
        ctx = self._run(monkeypatch, {"AAPL": _make_position("AAPL")},
                        lambda symbol, **kw: self._good_rec(symbol))

        assert ctx.context_extras.get("advisory_overlay_ok") is True
        assert len(ctx.recommendations) == 1
        assert len(ctx.errors) == 0
        assert ctx.recommendations[0].symbol == "AAPL"
        assert list(ctx.dashboard_df["Advisory_Action"]) == ["HOLD"]

    def test_dead_letter_on_symbol_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """
        When evaluate() raises for one symbol, that symbol is dead-lettered:
        ctx.errors contains it; the other symbol's recommendation is
        unaffected. No exception propagates out.
        """
        def _eval(symbol: str, **kw: Any):
            if symbol == "FAIL":
                raise RuntimeError("Simulated network error")
            return self._good_rec(symbol)

        ctx = self._run(monkeypatch, {"AAPL": _make_position("AAPL"),
                                      "FAIL": _make_position("FAIL")}, _eval)

        assert len(ctx.recommendations) == 1, (
            "Only the healthy symbol should appear in recommendations."
        )
        assert len(ctx.errors) == 1, (
            "The failed symbol should produce exactly one error entry."
        )
        err = ctx.errors[0]
        assert err["symbol"] == "FAIL"
        assert "error_type" in err
        assert "stage" in err
        assert "message" in err
        assert "timestamp" in err

    def test_all_failures_never_raise(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """All symbols failing must never raise out of the step."""
        def _always_fail(symbol: str, **kw: Any):
            raise ValueError("catastrophic failure")

        ctx = self._run(monkeypatch, {"BOOM": _make_position("BOOM")}, _always_fail)

        assert len(ctx.recommendations) == 0
        assert len(ctx.errors) == 1


# ---------------------------------------------------------------------------
# TestAdvisoryTailoringRules
# ---------------------------------------------------------------------------

class TestAdvisoryTailoringRules:
    """
    Verify the three holding-aware overlay cases in engine.advisory.evaluate().

    A real (in-memory) TransactionsStore is injected so Kelly sizing uses the
    vol-target fallback path (< 30 trades) rather than reading the production DB.
    All heavy engines (ProcessingEngine, TechnicalOptionsEngine, ForecastingEngine,
    StrategyEngine) are monkeypatched with deterministic stubs.
    """

    def _run(
        self,
        symbol: str,
        position: Any,
        strategy_signal: str,
        strategy_score: int,
        forecast_30: float,
        current_price: float = 100.0,
        fundamentals: Optional[Dict] = None,
        garch_vol: float = 0.20,
        model_trades: int = 0,
    ):
        """Helper: patch engines, call evaluate(), return Recommendation.

        ``model_trades`` closed main_pipeline trades are seeded into the ledger
        (break-even mix, < 30 so Kelly declines and the cold-start ramp applies).
        """
        from engine.advisory import evaluate
        from transactions_store import TransactionsStore

        ts = TransactionsStore(db_url="sqlite:///:memory:")
        _now = pd.Timestamp.now("UTC")
        for i in range(model_trades):
            tid = ts.record_trade(symbol="SEED", side="long", entry_ts=_now, entry_price=100.0,
                                  shares=1.0, strategy="main_pipeline")
            ts.close_trade(tid, exit_ts=_now + pd.Timedelta(days=i),
                           exit_price=101.0 if i % 2 else 98.0)
        market = _make_market_provider(
            price=current_price,
            bars=_make_bars(252, current_price),
            fundamentals=fundamentals or {},
        )
        snapshot = _make_snapshot()

        pe_mock = MagicMock()
        pe_mock.calculate_technical_metrics.return_value = {symbol: dict(_MOCK_TECH)}

        toe_mock = MagicMock()
        toe_mock.estimate_gjr_garch_volatility.return_value = garch_vol
        # advisory.py now fits the full {horizon: annualized_vol} term
        # structure in one call (see
        # estimate_gjr_garch_volatility_term_structure) rather than the
        # single-horizon estimate_gjr_garch_volatility -- a flat stub across
        # every horizon reproduces this fixture's single garch_vol value.
        toe_mock.estimate_gjr_garch_volatility_term_structure.return_value = {
            h: garch_vol for h in (1, 10, 30, 60, 90)
        }

        fe_mock = MagicMock()
        fe_mock.generate_forecast.return_value = {
            "Forecast_30": forecast_30,
            "MC_Target": forecast_30,
        }

        se_mock = MagicMock()
        se_mock.evaluate_security.return_value = {
            "Action Signal": strategy_signal,
            "Score": strategy_score,
            "Kelly Target": 0.04,
            # Neutral regime / no MetaLabeler, as the real engine reports; the
            # advisory BUY size composes with both (size_position, 2026-11-25).
            "Regime_Multiplier": 1.0,
            "Meta_Label_Composite": 1.0,
            "buyRange": "Buy Zone: $98 - $100",
            "sellRange": "Sell Zone: $103 - $107 | Stop @ $95.00",
        }

        with patch("engine.advisory.ProcessingEngine", return_value=pe_mock), \
             patch("engine.advisory.ForecastingEngine", return_value=fe_mock), \
             patch("engine.advisory.GarchVolatilityEstimator", return_value=toe_mock), \
             patch("engine.advisory.StrategyEngine", return_value=se_mock):

            return evaluate(
                symbol=symbol,
                position=position,
                market=market,
                snapshot=snapshot,
                transactions_store=ts,
            )

    def test_case_b_held_high_dividends_weak_signal_gives_hold(self) -> None:
        """
        Case B (dividend-hold bias): holding with ≥ $50 cumulative dividends and
        a weak signal (score < buy_score_threshold = 55) → HOLD, even when raw
        StrategyEngine signal is BUY.

        Setup:
          qty=10, avg_cost=100, price=101 → ~1% nominal gain (below 10% Case-C
          threshold on effective cost, so Case C doesn't fire first via the elif chain).
          dividends_received=$75 (≥ $50 hold-bias threshold → _high_yield_holder=True).
          strategy_signal=BUY, score=45 → Case B inner condition fires.
        Expected: action == "HOLD".
        """
        pos = _make_position(
            symbol="TEST",
            quantity=10.0,
            average_cost=100.0,
            dividends_received=75.0,  # ≥ $50 threshold
            current_price=101.0,
        )
        rec = self._run(
            symbol="TEST",
            position=pos,
            strategy_signal="BUY",
            strategy_score=45,    # below CONFIG["buy_score_threshold"] = 55
            forecast_30=103.0,    # mildly bullish → Case A doesn't fire
            current_price=101.0,
        )
        assert rec.action == "HOLD", (
            f"Expected HOLD (Case B dividend-hold bias) but got {rec.action!r}.\n"
            f"rationale: {rec.rationale}"
        )

    def test_case_a_held_below_cost_bearish_forecast_gives_sell(self) -> None:
        """
        Case A (loss + bearish escalation): holding a position with ≥ 10%
        unrealised loss AND a bearish 30-day forecast → SELL, regardless of
        the raw strategy signal.

        Setup:
          qty=10, avg_cost=100, price=85 → -15% unrealised P&L.
          forecast_30=78 → (78−85)/85 ≈ −8.2% < −3% bearish threshold.
          dividends_received=$0 → Case B doesn't fire.
          strategy_signal=HOLD.
        Expected: action == "SELL".
        """
        pos = _make_position(
            symbol="TEST",
            quantity=10.0,
            average_cost=100.0,
            dividends_received=0.0,
            current_price=85.0,
        )
        rec = self._run(
            symbol="TEST",
            position=pos,
            strategy_signal="HOLD",
            strategy_score=45,
            forecast_30=78.0,    # (78−85)/85 ≈ −8.2% — clearly bearish
            current_price=85.0,
        )
        assert rec.action == "SELL", (
            f"Expected SELL (Case A loss + bearish forecast) but got {rec.action!r}.\n"
            f"rationale: {rec.rationale}"
        )

    def test_non_held_bullish_signal_gives_buy_within_cap(self) -> None:
        """
        Non-held symbol: all holding-aware rules are skipped.  A bullish
        strategy signal with a positive GARCH vol → BUY with a position size
        that is strictly positive and bounded by CONFIG["max_single_position_pct"].

        GARCH vol = 0.20 → vol-target fallback = 0.10/0.20 = 0.50, capped at
        kelly_cap 0.20 and ramped 15/30 (the paper cold-start rule since
        2026-11-25) = 0.10, clamped to max_single_position_pct = 0.05.
        Expected: action == "BUY" and 0 < suggested_position_pct ≤ 0.05.
        """
        rec = self._run(
            symbol="TEST",
            position=None,       # no holding → all overlay cases skipped
            strategy_signal="BUY",
            strategy_score=75,
            forecast_30=108.0,   # (108−100)/100 = +8% — strongly bullish
            current_price=100.0,
            garch_vol=0.20,
            model_trades=15,
        )
        from engine.advisory import CONFIG

        assert rec.action == "BUY", (
            f"Expected BUY for non-held bullish signal but got {rec.action!r}.\n"
            f"rationale: {rec.rationale}"
        )
        assert rec.suggested_position_pct > 0.0, (
            "BUY recommendation must carry a positive position-size suggestion."
        )
        assert rec.suggested_position_pct <= CONFIG["max_single_position_pct"] + 1e-9, (
            f"suggested_position_pct {rec.suggested_position_pct:.4f} exceeds "
            f"CONFIG['max_single_position_pct'] = {CONFIG['max_single_position_pct']:.4f}."
        )


# ---------------------------------------------------------------------------
# TestNoOrderFunctions
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def _repo_py_files() -> list[Path]:
    """Every ``.py`` file under the repo root, walked once per test session
    (module-scoped) instead of once per test that needs the full file list."""
    repo_root = Path(__file__).parent.parent
    return iter_repo_files("*.py", repo_root)

    def test_non_held_bullish_buy_on_an_empty_ledger_sizes_zero(self) -> None:
        """No model trades at all: the cold-start ramp is 0/30, so the BUY is
        recommended but not sized (the paper pipeline's rule, live queue since
        2026-11-25; the queue drops a 0-notional BUY)."""
        rec = self._run(
            symbol="TEST", position=None, strategy_signal="BUY", strategy_score=75,
            forecast_30=108.0, current_price=100.0, garch_vol=0.20, model_trades=0,
        )
        assert rec.action == "BUY"
        assert rec.suggested_position_pct == 0.0


class TestNoOrderFunctions:
    """
    Static source-code guard: walk the repository for Python modules that are
    NOT part of the designated execution layer (execution/) and assert that none
    define a function whose name matches order-submission patterns.

    This test enforces the advisory-only / read-only contract of the non-execution
    pipeline — accidental inclusion of order-placement code in advisory modules,
    orchestrators, or data loaders must be caught at review time.

    Excluded from the scan:
      execution/                   — legitimate order code lives here
      tests/                       — test code may define mock broker implementations
      .venv/                       — third-party libraries
      .claude/, .gemini/           — other agents' nested worktree checkouts (often a
                                      different branch); scanning one risks a spurious
                                      failure over code that isn't even part of this
                                      tree, and needlessly re-scans the whole repo a
                                      second (or third) time over
      Gravity AI Review Suite.py   — auditor file; contains inline mock broker stubs
      ai_verification_prompts.py   — auditor code
    """

    # Function names that signal order-submission capability.
    _ORDER_NAMES = frozenset({
        "submit_order",
        "buy_order",
        "sell_order",
        "place_order",
        "place_equity_order",
        "place_option_order",
    })

    # If any part of the file's path tree contains one of these, skip it.
    _EXCLUDED_PATH_PARTS = frozenset({
        "execution",
        "tests",
        ".venv",
        "__pycache__",
        ".claude",
        ".gemini",
    })

    # Specific file stems (name without extension) excluded by filename.
    _EXCLUDED_STEMS = frozenset({
        "Gravity AI Review Suite",
        "ai_verification_prompts",
    })

    @classmethod

    def _is_excluded(cls, path: Path, repo_root: Path) -> bool:
        # Check the subpath RELATIVE to repo_root, not the absolute path —
        # the repo itself may be checked out under an ancestor directory
        # that happens to contain a literal ".claude"/".venv"/etc. component
        # (e.g. a Claude Code worktree lives at <repo>/.claude/worktrees/<name>/),
        # which would otherwise match every single file in the tree and make
        # the scan below vacuous.
        try:
            rel_parts = path.relative_to(repo_root).parts
        except ValueError:
            rel_parts = path.parts
        if set(rel_parts) & cls._EXCLUDED_PATH_PARTS:
            return True
        if path.stem in cls._EXCLUDED_STEMS:
            return True
        return False

    @classmethod
    def _order_function_names_in(cls, path: Path) -> list[str]:
        """Return order-submission function names found by AST walk."""
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(source, filename=str(path))
        except SyntaxError:
            return []
        found = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = node.name
                if name in cls._ORDER_NAMES or name.startswith("place_"):
                    found.append(name)
        return found

    @pytest.mark.repo_guard
    def test_no_order_functions_outside_execution(self, _repo_py_files) -> None:
        """
        Every .py file in the repository tree that is NOT under execution/ must
        define zero functions matching order-submission naming patterns.

        Pattern rationale:
          submit_order / buy_order / sell_order / place_* → clear order-placement intent
          place_equity_order / place_option_order → Robinhood / broker API names
          notify_order (Backtrader) does NOT match → correctly excluded
        """
        repo_root = Path(__file__).parent.parent
        violations: list[str] = []

        for py_file in _repo_py_files:
            if self._is_excluded(py_file, repo_root):
                continue
            hits = self._order_function_names_in(py_file)
            for fn_name in hits:
                rel = py_file.relative_to(repo_root)
                violations.append(f"{rel}: def {fn_name}()")

        assert not violations, (
            "Order-submission function(s) found outside execution/:\n"
            + "\n".join(f"  {v}" for v in violations)
        )

    # Belt-and-suspenders scan for files that live INSIDE the excluded
    # execution/ zone (so the repo-wide scan above skips them) but are, by
    # design, the seam closest to live execution — they must NEVER define a
    # place_* / submit_order / *_order function or class (only emit a gated
    # JSON queue; the Robinhood MCP placement happens in a Claude Code agent,
    # not in committed Python). Uses the STRICTER check from
    # legacy/tests/test_pilots_mirror.py (archived)::TestNoOrderSymbols (exact names ∪
    # startswith("place_") ∪ endswith("_order"), and FunctionDef/
    # AsyncFunctionDef/ClassDef all scanned) rather than the repo-wide scan's
    # looser ``_ORDER_NAMES ∪ startswith("place_")`` — the repo-wide check
    # deliberately does NOT include endswith("_order") because that
    # false-positives on real Backtrader callbacks (simulation_engine.py's and
    # pairs/simulation.py's `notify_order`, pinned not to regress by
    # test_repo_wide_scan_does_not_flag_notify_order below); the stricter
    # per-file check is safe to apply ONLY to files we've hand-verified don't
    # define any such legitimate name.
    #
    # THIS IS A MANUAL ALLOWLIST, not a closed guard: a new execution/ file
    # is unscanned by EITHER check until it is added here. Add every new
    # execution/ module that builds or emits order-adjacent data (queues,
    # intents, netted composites) to this tuple when it lands.
    #
    # execution/priority_queue.py (opt-in leaky-bucket order-priority queue,
    # settings.EXECUTION_PRIORITY_QUEUE_ENABLED) was added by this maintenance
    # contract's own definition -- it holds OrderIntent objects in a queue --
    # but was never added here, leaving it covered by NEITHER the repo-wide
    # scan (excluded: it lives under execution/) NOR this per-file check.
    # Audit finding: a real coverage gap (no live violation -- the file
    # currently defines no forbidden name), closed here.
    # execution/options_queue_builder.py was archived to legacy/ (step 4b,
    # options desk archive) -- it never had any active-code importer left,
    # so it's no longer part of the live execution/ zone this guard covers.
    _EXECUTION_ZONE_GUARDED_FILES = (
        "execution/queue_builder.py",
        "execution/compose.py",
        "execution/priority_queue.py",
        "execution/macro_snapshot.py",
        "execution/agentic_preflight.py",
        "execution/agentic_research.py",
        "execution/agentic_cycle.py",
        "execution/agentic_review.py",
        "execution/agentic_dryrun.py",
        "execution/dryrun_markers.py",
        "execution/regime_explainer.py",
        "execution/agentic_order_guard.py",
    )

    _STRICT_FORBIDDEN_EXACT = frozenset({
        "submit_order",
        "buy_order",
        "sell_order",
        "place_order",
        "place_equity_order",
        "place_option_order",
    })

    @classmethod
    def _strict_forbidden_names_in(cls, path: Path) -> list[str]:
        """FunctionDef/AsyncFunctionDef/ClassDef names matching the stricter
        exact-names ∪ place_* ∪ *_order check (mirrors
        legacy/tests/test_pilots_mirror.py (archived)::TestNoOrderSymbols._defined_names)."""
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        found = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = node.name
                if (
                    name in cls._STRICT_FORBIDDEN_EXACT
                    or name.startswith("place_")
                    or name.endswith("_order")
                ):
                    found.append(name)
        return found

    @pytest.mark.parametrize("rel_path", _EXECUTION_ZONE_GUARDED_FILES)
    def test_execution_zone_file_defines_no_order_symbol(self, rel_path: str) -> None:
        """Every file in ``_EXECUTION_ZONE_GUARDED_FILES`` must define zero
        function/class names matching the stricter order-submission check.

        Was previously hard-coded to `execution/queue_builder.py` alone,
        leaving `execution/options_queue_builder.py` (also inside the
        excluded execution/ zone, also emitting an order-adjacent JSON queue
        via `main.py`) covered by NEITHER the repo-wide scan NOR any
        per-file guard — a real, pre-existing gap.
        """
        target = Path(__file__).parent.parent / rel_path
        assert target.exists(), f"{rel_path} is missing"
        hits = self._strict_forbidden_names_in(target)
        assert not hits, f"{rel_path} must define no order-submission symbol; found: {hits}"

    def test_repo_wide_scan_does_not_flag_notify_order(self) -> None:
        """Regression guard for a false-positive fix that must never be
        'helpfully' re-broken: `endswith("_order")` is deliberately NOT part
        of the repo-wide `_order_function_names_in` check (only
        `_ORDER_NAMES` ∪ `startswith("place_")`), because it would flag real
        Backtrader callbacks — `notify_order` in simulation_engine.py and
        pairs/simulation.py are legitimate broker-event handlers, not
        order-submission code. If someone adds `endswith("_order")` to the
        repo-wide scan later (as the STRICTER per-file check above already
        safely does, for a hand-verified allowlist only), these two files
        would wrongly fail the repo-wide scan."""
        repo_root = Path(__file__).parent.parent
        for rel in ("simulation_engine.py", "pairs/simulation.py"):
            path = repo_root / rel
            assert path.exists(), f"{rel} is missing"
            assert not self._is_excluded(path, repo_root), f"{rel} unexpectedly excluded from the scan"
            hits = self._order_function_names_in(path)
            assert not hits, (
                f"{rel} was flagged by the repo-wide scan (found: {hits}) — "
                "notify_order must never match _ORDER_NAMES/place_*."
            )
            # And it genuinely does define notify_order (proving this test
            # isn't vacuously passing because the function doesn't exist).
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            defined = {
                n.name for n in ast.walk(tree)
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            assert "notify_order" in defined, f"{rel} no longer defines notify_order"
