"""tests/test_retrospective_e2e_acceptance.py — Comprehensive 4-Tier E2E Acceptance Suite
========================================================================================

Authoritative Requirements: .agents/ORIGINAL_REQUEST.md
Architecture & Interface Contracts: .agents/PROJECT.md
Test Infrastructure Specification: .agents/TEST_INFRA.md

Verification Coverage:
- Tier 1: Feature Coverage (>=5 tests per feature across R1-R6) [30 tests]
- Tier 2: Boundary & Corner Cases (>=5 tests per feature across R1-R6) [30 tests]
- Tier 3: Cross-Feature Combinations (pairwise interactions across R1-R6) [6 tests]
- Tier 4: Real-World Scenarios (Authoritative WP-C through WP-H verification) [6 tests]
  * WP-C: Historical/pre-existing trade refusing inferred snapshot ("not captured").
  * WP-D: Forced bridge write failure moving bridge completeness metric.
  * WP-E: Byte-for-byte fidelity of composer MAE/MFE/Edge Ratio against evaluate_portfolio().
  * WP-F: Fabrication-risk check across all 15 template branches (no None/NaN leakage).
  * WP-G: Structural cohort separation (zero blended aggregate stats).
  * WP-H: Honest UI/data state for worst-case multi-failure (manual + pre-feature + failed bridge).

Isolation Guarantee:
- Every test runs against a per-test isolated SQLite temp-file database.
- Guarded by conftest.py::_isolate_paper_and_transactions_db_in_tests and local isolation assertion.
- 100% protection against live quant_platform.db pollution (PR 872 remediation invariant).
"""

from __future__ import annotations

import json
import logging
import math
import re
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from sqlalchemy import create_engine, inspect, text

from settings import settings

# Real M2/M3 deliverables, imported directly (not via the resilient
# `_get_*_module()` adapters below) -- both milestones are complete (see
# .claude/retrospective-learning-loop_task.md), so a genuine breakage in
# either module should fail THIS acceptance suite loudly (an ImportError at
# collection time), not silently fall through to a hand-built reference
# implementation that always trivially agrees with itself. See
# docs/known_issues for the self-confirming-test incident this replaces.
from pilots.retrospective_narrative import build_trade_narrative


@pytest.fixture(autouse=True)
def _bridge_all_equity_strategies(monkeypatch):
    """This file tests the bridge's MECHANICS (fail-open, SAVEPOINTs,
    completeness metrics) with generic/default strategy_ids such as
    'untagged'. Eligibility filtering (manual/hedge/untagged/options are
    never fed to the models) is covered by
    tests/test_paper_marking_and_model_feed.py, so empty the strategy
    exclusion list here and allowlist this file's ids as model strategies
    (the bridge carries only MODEL_TRADE_STRATEGIES since 2026-11-23)."""
    from settings import settings as _settings

    monkeypatch.setattr(_settings, "PAPER_TRADES_BRIDGE_EXCLUDED_STRATEGIES", [])
    monkeypatch.setattr(_settings, "MODEL_TRADE_STRATEGIES", ['breakout', 'main_pipeline', 'mean_reversion', 'momentum', 's', 'trend_following', 'untagged'])


logger = logging.getLogger(__name__)


class _NoOpHistoricalStore:
    """Offline-safe stand-in for HistoricalStore -- a real one falls through
    to a live network fetch on every cache-miss symbol (correct production
    behavior, see RetrospectiveComposer._evaluate_trade_excursion), which
    would make a test that doesn't explicitly inject its own `data_provider`
    silently depend on outbound network access."""

    def get_bars(self, symbol, lookback_days=504, **kwargs):
        return pd.DataFrame()


# ===========================================================================
# Safety & Isolation Fixtures
# ===========================================================================

@pytest.fixture(autouse=True)
def enforce_test_db_isolation(tmp_path):
    """Defense-in-depth safety guard:
    Strictly verifies that neither PaperAccountStore nor TransactionsStore
    points to live quant_platform.db or un-isolated paths.
    """
    from data.paper_account_store import resolve_database_url as pas_resolve
    import transactions_store

    pas_url = pas_resolve()
    assert (
        "pytest_isolated" in pas_url
        or ":memory:" in pas_url
        or str(tmp_path) in pas_url
    ), f"CRITICAL SAFETY VIOLATION: PaperAccountStore pointing at live/non-isolated DB URL: {pas_url}"

    ts_resolve = getattr(transactions_store, "resolve_database_url", None)
    if ts_resolve:
        ts_url = ts_resolve()
        assert (
            "pytest_isolated" in ts_url
            or ":memory:" in ts_url
            or str(tmp_path) in ts_url
        ), f"CRITICAL SAFETY VIOLATION: TransactionsStore pointing at live/non-isolated DB URL: {ts_url}"


@pytest.fixture
def isolated_db_url(tmp_path) -> str:
    """Explicit per-test file-backed SQLite database URL."""
    db_file = tmp_path / "acceptance_test.db"
    return f"sqlite:///{db_file}"


@pytest.fixture
def paper_store(isolated_db_url: str):
    """PaperAccountStore bound explicitly to isolated temp database."""
    from data.paper_account_store import PaperAccountStore
    return PaperAccountStore(db_url=isolated_db_url)


@pytest.fixture
def transactions_store_inst(isolated_db_url: str):
    """TransactionsStore bound explicitly to isolated temp database."""
    from transactions_store import TransactionsStore
    return TransactionsStore(db_url=isolated_db_url)


# ---------------------------------------------------------------------------
# Helpers: every test below drives real application code through these
# ---------------------------------------------------------------------------

def _new_store(db_url: str):
    from data.paper_account_store import PaperAccountStore
    return PaperAccountStore(db_url=db_url)


def _position(store, symbol: str):
    from data.paper_account_store import PaperPosition
    with store.Session() as session:
        return session.query(PaperPosition).filter_by(symbol=symbol).first()


def _round_trip(store, symbol: str, entry: float = 100.0, exit_price: float = 110.0, **context) -> Dict[str, Any]:
    """Open and close 10 shares; ``context`` is the entry-time decision context."""
    assert store.apply_fill(f"{symbol}-open", symbol, "buy", 10.0, entry, **context)
    assert store.apply_fill(f"{symbol}-close", symbol, "sell", 10.0, exit_price)
    closed = store.get_full_closed_trades(symbol=symbol, limit=1)
    assert len(closed) == 1
    return closed[0]


def _composer(store, db_url: str):
    from pilots.retrospective_composer import RetrospectiveComposer
    return RetrospectiveComposer(paper_store=store, db_url=db_url, historical_store=_NoOpHistoricalStore())


def _bars(symbol: str) -> Dict[str, pd.DataFrame]:
    """Daily bars around today: low 94, high 112."""
    index = pd.date_range(end=pd.Timestamp.now().normalize() + pd.Timedelta(days=1), periods=8, freq="D")
    return {symbol: pd.DataFrame({"High": 112.0, "Low": 94.0, "Close": 100.0}, index=index)}


def _break_bridge(store, monkeypatch, message: str = "Simulated bridge DB failure", step: str = "record_trade"):
    assert store._transactions_store is not None, "the bridge must be on for this test"
    monkeypatch.setattr(store._transactions_store, step, MagicMock(side_effect=RuntimeError(message)))


def _ledger_trades(db_url: str, convictions_and_exits) -> Any:
    """Closed long trades at 100.0 written straight to the transactions ledger."""
    from transactions_store import TransactionsStore
    store = TransactionsStore(db_url=db_url)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for i, (conviction, exit_price) in enumerate(convictions_and_exits):
        trade_id = store.record_trade(
            f"LDG{i}", "long", now - timedelta(days=2), 100.0, 10.0,
            strategy="main_pipeline", conviction=conviction,
        )
        store.close_trade(trade_id, now, exit_price)
    return store


def _dump(db_url: str) -> Dict[str, list]:
    """Every row of every table, to prove a read changed nothing."""
    engine = create_engine(db_url)
    try:
        with engine.connect() as conn:
            return {
                name: sorted(repr(tuple(row)) for row in conn.execute(text(f'SELECT * FROM "{name}"')))
                for name in inspect(engine).get_table_names()
            }
    finally:
        engine.dispose()


def _rec(provenance: str, pnl: float, symbol: str = "AAA", **extra) -> Dict[str, Any]:
    """One composed record, in the shape the insights generator consumes."""
    return {"provenance": provenance, "captured": provenance != "unknown", "realized_pnl": pnl,
            "symbol": symbol, **extra}


def _insights(records, **kwargs) -> Dict[str, Any]:
    from pilots.retrospective_insights import generate_batch_retrospective_insights
    return generate_batch_retrospective_insights(composed_records=records, **kwargs)


_BLENDED_KEYS = {
    "total_win_rate", "blended_win_rate", "aggregate_win_rate", "overall_win_rate",
    "total_pnl", "blended_pnl", "aggregate_pnl", "blended_sharpe", "aggregate_profit_factor",
}


def _client():
    from fastapi.testclient import TestClient
    from api.pilots_api import app
    return TestClient(app, client=("127.0.0.1", 54123))


@pytest.fixture
def api(monkeypatch):
    """The real Pilots API over this test's isolated default database, with no network bars."""
    monkeypatch.setattr(settings, "STATE_API_TOKEN", None)
    monkeypatch.setattr("data.historical_store.HistoricalStore.get_bars", lambda *a, **k: pd.DataFrame())
    return _client()


def _default_store():
    from data.paper_account_store import PaperAccountStore
    return PaperAccountStore()


def _ts_required_fields(interface: str) -> set:
    """Non-optional field names of one TypeScript interface in webapp/src/api/types.ts."""
    source = (Path(__file__).resolve().parent.parent / "webapp" / "src" / "api" / "types.ts").read_text()
    body = re.search(rf"^export interface {interface} \{{$(.*?)^\}}$", source, re.M | re.S)
    assert body, f"interface {interface} not found in types.ts"
    fields = set(re.findall(r"^  (\w+):", body.group(1), re.M))
    assert fields, f"no required fields parsed from {interface}"
    return fields


# ===========================================================================
# TIER 1: FEATURE COVERAGE (>=5 tests per feature across R1-R6) [30 tests]
# ===========================================================================

class TestTier1FeatureCoverage:
    """Tier 1: Systematic coverage of primary happy paths across R1 through R6."""

    # -----------------------------------------------------------------------
    # R1: §0 Dependency Check & Schema Tracing
    # -----------------------------------------------------------------------
    def test_r1_bridge_setting_exists_and_defaults_true(self):
        """R1.1: PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED exists and defaults
        True (2026-09 operator decision: paper outcomes feed the models). Live
        sizing contamination is prevented by the eligibility filter
        (PAPER_TRADES_BRIDGE_EXCLUDED_STRATEGIES + options exclusion) instead."""
        from settings import Settings

        assert hasattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED")
        assert Settings.model_fields["PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED"].default is True
        assert "Manual Trade" in Settings.model_fields[
            "PAPER_TRADES_BRIDGE_EXCLUDED_STRATEGIES"
        ].default_factory()

    def test_r1_surviving_vs_lost_fields_tracing(self, paper_store):
        """R1.2: Trace columns on PaperClosedTrade table."""
        from data.paper_account_store import PaperClosedTrade
        columns = {c.name for c in PaperClosedTrade.__table__.columns}
        expected_base = {
            "trade_id", "strategy_id", "symbol", "side", "qty",
            "entry_ts", "entry_price", "exit_ts", "exit_price",
            "commission", "realized_pnl", "realized_pnl_pct",
            "holding_period_days", "close_reason"
        }
        assert expected_base.issubset(columns), f"Missing base columns: {expected_base - columns}"

    def test_r1_pit_signal_context_schema_specification(self, paper_store):
        """R1.3: Verify contract for paper_entry_snapshots schema."""
        expected_fields = {
            "snapshot_id", "symbol", "strategy_id", "entry_ts",
            "entry_price", "side", "qty", "provenance", "conviction",
            "macro_regime", "signal_score", "raw_forecast", "key_indicators_json"
        }
        inspector = inspect(paper_store.engine)
        assert "paper_entry_snapshots" in inspector.get_table_names()
        col_names = {col["name"] for col in inspector.get_columns("paper_entry_snapshots")}
        assert expected_fields.issubset(col_names)

    def test_r1_paper_closed_trades_consumer_read_only(self, paper_store, isolated_db_url):
        """R1.4: Verify querying closed trades is strictly read-only and doesn't alter records."""
        # Fill without reading: a reader that writes must not get to run before the snapshot.
        assert paper_store.apply_fill("ro1", "AAPL", "buy", 10.0, 100.0, provenance="signal_driven")
        assert paper_store.apply_fill("ro2", "AAPL", "sell", 10.0, 110.0)
        before = _dump(isolated_db_url)
        assert before["paper_closed_trades"], "nothing to protect"
        assert len(paper_store.get_full_closed_trades(limit=10)) == 1
        assert _dump(isolated_db_url) == before

    def test_r1_calibration_curve_requires_conviction(self, isolated_db_url):
        """R1.5: Confirm evaluation_engine.calibration_curve drops trades without conviction."""
        from evaluation_engine import calibration_curve

        store = _ledger_trades(isolated_db_url, [(0.85, 110.0), (None, 110.0)])
        cal_df = calibration_curve(store, n_bins=5, min_trades_per_bin=1)
        assert not cal_df.empty
        assert cal_df["count"].sum() == 1

    # -----------------------------------------------------------------------
    # R2: Entry-Time Decision Snapshot Capture (Forward-Only)
    # -----------------------------------------------------------------------
    def test_r2_forward_only_snapshot_on_buy_open(self, paper_store):
        """R2.1: Opening an automated paper trade captures forward-only snapshot."""
        assert paper_store.apply_fill(
            "ord_auto_1", "AAPL", "buy", 10.0, 150.0, strategy_id="trend_following",
            provenance="signal_driven", conviction=0.88, macro_regime="expansion",
        )
        snap = paper_store.get_entry_snapshot(_position(paper_store, "AAPL").entry_snapshot_id)
        assert snap is not None
        assert snap["provenance"] == "signal_driven"
        assert snap["conviction"] == pytest.approx(0.88)
        assert snap["macro_regime"] == "expansion"
        assert snap["entry_price"] == pytest.approx(150.0)

    def test_r2_manual_provenance_tagged_on_discretionary_open(self, paper_store):
        """R2.2: Manual orders record manual provenance and keep no model conviction."""
        assert paper_store.apply_fill(
            "ord_man_1", "TSLA", "buy", 5.0, 200.0, provenance="manual", conviction=0.9, raw_forecast=0.2,
        )
        snap = paper_store.get_entry_snapshot(_position(paper_store, "TSLA").entry_snapshot_id)
        assert snap["provenance"] == "manual"
        assert snap["conviction"] is None
        assert snap["raw_forecast"] is None

    def test_r2_historical_trade_lacks_snapshot_reports_not_captured(self, paper_store):
        """R2.3: Historical trade without entry snapshot reports 'not captured'."""
        paper_store.apply_fill("ord_hist_1", "NVDA", "buy", 10.0, 100.0)
        paper_store.apply_fill("ord_hist_2", "NVDA", "sell", 10.0, 120.0)
        closed = paper_store.get_full_closed_trades(limit=1)
        assert len(closed) >= 1
        t = closed[0]
        # Invariant: If snapshot column exists, it is None; composer must report 'not captured'
        entry_snap_id = t.get("entry_snapshot_id")
        assert entry_snap_id is None, "Historical trade must have None entry_snapshot_id"

    def test_r2_snapshot_preserves_regime_and_scores(self, paper_store):
        """R2.4: Snapshot payload preserves macro regime, forecast score, and indicators."""
        indicators = json.dumps({"rsi": 65.2, "macd": 1.1})
        closed = _round_trip(
            paper_store, "GOOGL", provenance="signal_driven", conviction=0.75, macro_regime="stagflation",
            signal_score=1.45, raw_forecast=0.035, key_indicators_json=indicators,
        )
        snap = paper_store.get_entry_snapshot(closed["entry_snapshot_id"])
        assert snap["macro_regime"] == "stagflation"
        assert snap["conviction"] == pytest.approx(0.75)
        assert snap["signal_score"] == pytest.approx(1.45)
        assert snap["raw_forecast"] == pytest.approx(0.035)
        assert json.loads(snap["key_indicators_json"]) == {"rsi": 65.2, "macd": 1.1}

    def test_r2_multi_leg_and_roll_snapshot_capture(self, paper_store):
        """R2.5: Multi-leg and roll fills capture the entry context of the position they open."""
        near, far = "AAPL 2027-12-17 $160 CALL", "AAPL 2028-01-21 $165 CALL"
        assert paper_store.apply_multi_leg_fill(
            "ml_1", "AAPL", "single_call", 1, [{"symbol": near, "side": "buy", "qty": 1, "fill_price": 5.0}],
            net_cash_impact=-500.0, commission_and_fees=0.0, provenance="signal_driven", conviction=0.72,
        )
        first = paper_store.get_entry_snapshot(_position(paper_store, near).entry_snapshot_id)
        assert first["conviction"] == pytest.approx(0.72)

        assert paper_store.apply_roll_fill(
            "roll_1", "AAPL", [{"symbol": near, "side": "sell", "qty": 1, "fill_price": 6.0}],
            [{"symbol": far, "side": "buy", "qty": 1, "fill_price": 4.0}],
            net_cash_impact=200.0, commission_and_fees=0.0, provenance="signal_driven", conviction=0.61,
        )
        second = paper_store.get_entry_snapshot(_position(paper_store, far).entry_snapshot_id)
        assert second["conviction"] == pytest.approx(0.61)
        assert second["snapshot_id"] != first["snapshot_id"]

    # -----------------------------------------------------------------------
    # R3: Bridge Reliability Metric
    # -----------------------------------------------------------------------
    def test_r3_bridge_status_persisted_as_bridged_when_enabled(self, monkeypatch, isolated_db_url):
        """R3.1: Closing a trade with bridge enabled records bridge_status='bridged'."""
        monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True)
        closed = _round_trip(_new_store(isolated_db_url), "SPY", 400.0, 410.0)
        assert closed["bridge_status"] == "bridged"
        assert closed["bridged_trade_id"] is not None

    def test_r3_bridge_status_persisted_as_disabled_when_flag_false(self, monkeypatch, isolated_db_url):
        """R3.2: Closing a trade with bridge disabled records bridge_status='disabled'."""
        monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", False)
        closed = _round_trip(_new_store(isolated_db_url), "QQQ", 300.0, 305.0)
        assert closed["bridge_status"] == "disabled"
        assert closed["bridged_trade_id"] is None

    def test_r3_bridge_status_persisted_as_failed_on_exception(self, monkeypatch, isolated_db_url):
        """R3.3: Forced bridge exception fails open and sets bridge_status='failed'."""
        monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True)
        store = _new_store(isolated_db_url)
        _break_bridge(store, monkeypatch)
        closed = _round_trip(store, "IWM", 180.0, 185.0)  # the paper close still succeeds
        assert closed["bridge_status"] == "failed"
        assert "Simulated bridge DB failure" in closed["bridge_error"]

    def test_r3_completeness_metric_calculation(self, monkeypatch, isolated_db_url):
        """R3.4: get_bridge_completeness_metrics computes accurate percentage."""
        monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True)
        store = _new_store(isolated_db_url)
        for symbol in ("AAA", "BBB", "CCC"):
            _round_trip(store, symbol)
        _break_bridge(store, monkeypatch)
        _round_trip(store, "DDD")
        metrics = store.get_bridge_completeness_metrics()
        assert (metrics["total_closed_trades"], metrics["bridged_count"], metrics["failed_count"]) == (4, 3, 1)
        assert metrics["completeness_pct"] == pytest.approx(75.0)

    def test_r3_bridge_threads_conviction_to_transactions(self, monkeypatch, isolated_db_url):
        """R3.5: Forward conviction across bridge into transactions_store.trades."""
        monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True)
        from transactions_store import TransactionsStore

        _round_trip(_new_store(isolated_db_url), "DIA", 350.0, 355.0,
                    provenance="signal_driven", conviction=0.77)
        trades_df = TransactionsStore(db_url=isolated_db_url).closed_trades_df()
        assert list(trades_df["symbol"]) == ["DIA"]
        assert trades_df["conviction"].iloc[0] == pytest.approx(0.77)

    # -----------------------------------------------------------------------
    # R4: Read-Only Retrospective Composer
    # -----------------------------------------------------------------------
    def test_r4_composer_combines_closed_trade_and_snapshot(self, paper_store, isolated_db_url):
        """R4.1: Retrospective record combines closed trade and snapshot context.

        Exercises the REAL RetrospectiveComposer against a real closed
        trade -- a prior version of this test asserted purely against a
        hand-built dict whenever the real module imported cleanly (which it
        always does), never actually calling production code. See
        docs/known_issues for the self-confirming-test incident.
        """
        from pilots.retrospective_composer import RetrospectiveComposer

        paper_store.apply_fill(
            "r4_open", "AAPL", "buy", 10.0, 150.0,
            provenance="signal_driven", conviction=0.85,
        )
        paper_store.apply_fill("r4_close", "AAPL", "sell", 10.0, 160.0)

        composer = RetrospectiveComposer(
            paper_store=paper_store, db_url=isolated_db_url, historical_store=_NoOpHistoricalStore()
        )
        closed = paper_store.get_full_closed_trades(symbol="AAPL", limit=1)
        assert len(closed) == 1

        record = composer.compose_trade_retrospective(closed[0]["trade_id"])
        assert record is not None
        assert record["symbol"] == "AAPL"
        assert record["provenance"] == "signal_driven"
        assert record["snapshot"]["captured"] is True
        assert math.isclose(record["snapshot"]["conviction"], 0.85, abs_tol=1e-6)

    def test_r4_composer_calls_evaluate_portfolio_for_excursion(self):
        """R4.2: Excursion math matches EvaluationEngine.calculate_excursion_metrics."""
        from evaluation_engine import EvaluationEngine
        ee = EvaluationEngine()
        entry_price = 100.0
        max_high = 110.0
        min_low = 95.0
        mae, mfe = ee.calculate_excursion_metrics(entry_price, max_high, min_low, "long")
        assert math.isclose(mae, 0.05, abs_tol=1e-4)
        assert math.isclose(mfe, 0.10, abs_tol=1e-4)

    def test_r4_composer_strict_gate_unbridged_excursion_unavailable(self, paper_store, isolated_db_url):
        """R4.3: A trade whose bridge_status != 'bridged' still gets a real
        excursion evaluation ATTEMPT (bridge_status no longer gates it --
        _evaluate_trade_excursion builds its own isolated in-memory store
        from the trade's own fields and never reads the real
        transactions_store bridge). Without a real data_provider, that
        attempt honestly reports 'evaluation data unavailable' for a
        DIFFERENT reason -- missing hold-period pricing data, not a bridge
        gate -- confirmed against the real RetrospectiveComposer, not a
        hand-built dict."""
        from data.paper_account_store import PaperClosedTrade, session_scope
        from pilots.retrospective_composer import RetrospectiveComposer

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        with session_scope(paper_store.Session) as session:
            session.add(PaperClosedTrade(
                trade_id=9101,
                strategy_id="mean_reversion",
                symbol="AAPL",
                side="BUY",
                qty=15.0,
                entry_ts=now - timedelta(days=2),
                entry_price=150.0,
                exit_ts=now,
                exit_price=155.0,
                commission=0.0,
                realized_pnl=75.0,
                realized_pnl_pct=0.0333,
                holding_period_days=2.0,
                close_reason="close",
                bridge_status="failed",
                bridge_error="OperationalError: database is locked",
            ))

        composer = RetrospectiveComposer(
            paper_store=paper_store, db_url=isolated_db_url, historical_store=_NoOpHistoricalStore()
        )
        record = composer.compose_trade_retrospective(9101)
        assert record is not None
        assert record["bridge_status"] == "failed"
        assert record["excursion"]["evaluation_status"] == "evaluation data unavailable"
        assert record["excursion"]["bridge_reached"] is True
        assert record["excursion"]["mae"] is None
        assert record["excursion"]["mfe"] is None

    def test_r4_composer_integrates_calibration_bin(self, monkeypatch, isolated_db_url):
        """R4.4: Calibration binning maps conviction score to empirical win rate."""
        monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", False)
        # Six earlier model trades in the 0.8-0.9 bin: four won, two lost.
        _ledger_trades(isolated_db_url, [(0.82, 110.0)] * 4 + [(0.82, 90.0)] * 2)
        store = _new_store(isolated_db_url)
        closed = _round_trip(store, "AAPL", provenance="signal_driven", conviction=0.82)

        calibration = _composer(store, isolated_db_url).compose_trade_retrospective(closed["trade_id"])["calibration"]
        assert calibration["status"] == "available"
        assert calibration["bin_range"] == [0.8, 0.9]
        assert calibration["bin_trade_count"] == 6
        assert calibration["bin_win_rate"] == pytest.approx(4 / 6)

    def test_r4_composer_is_strictly_read_only(self, paper_store, isolated_db_url):
        """R4.5: Composer execution never writes to SQLite or alters trade status."""
        closed = _round_trip(paper_store, "AAPL", provenance="signal_driven", conviction=0.8)
        composer = _composer(paper_store, isolated_db_url)
        before = _dump(isolated_db_url)
        assert composer.compose_trade_retrospective(closed["trade_id"], data_provider=_bars("AAPL")) is not None
        assert len(composer.compose_retrospectives_batch(limit=10)) == 1
        assert _dump(isolated_db_url) == before

    # -----------------------------------------------------------------------
    # R5: Templated Narrative & Batch Insights
    # -----------------------------------------------------------------------
    def test_r5_narrative_builder_signal_driven_branch(self):
        """R5.1: Signal-driven narrative includes conviction and regime."""
        # Real module, imported directly at file top -- see the comment
        # there for why this must not silently fall back to the hand-built
        # reference implementation on an import hiccup.
        builder = build_trade_narrative
        text = builder(
            provenance="signal_driven",
            side="buy",
            strategy_id="momentum",
            entry_price=100.0,
            conviction=0.85,
            macro_regime="expansion",
            exit_price=110.0,
            holding_days=3.0,
            pnl=100.0,
            pnl_pct=0.10,
            mfe=0.12,
            mae=0.02,
            edge_ratio=6.0,
            bin_win_rate=0.75,
            bin_count=10,
        )
        assert "Signal-driven buy trade" in text
        assert "conviction: 0.85" in text
        assert "regime: expansion" in text
        assert "+$100.00" in text

    def test_r5_narrative_builder_manual_branch(self):
        """R5.2: Manual narrative explicitly excludes model calibration."""
        # Real module, imported directly at file top -- see the comment
        # there for why this must not silently fall back to the hand-built
        # reference implementation on an import hiccup.
        builder = build_trade_narrative
        text = builder(
            provenance="manual",
            side="buy",
            entry_price=200.0,
            exit_price=210.0,
            holding_days=1.5,
            pnl=50.0,
            pnl_pct=0.05,
            mfe=0.06,
            mae=0.01,
            edge_ratio=6.0,
        )
        assert "Manual discretionary buy trade" in text
        assert "model calibration not applicable for manual trades" in text

    def test_r5_narrative_builder_unknown_branch(self):
        """R5.3: Unknown provenance narrative explicitly states unrecorded context."""
        # Real module, imported directly at file top -- see the comment
        # there for why this must not silently fall back to the hand-built
        # reference implementation on an import hiccup.
        builder = build_trade_narrative
        text = builder(
            provenance="unknown",
            side="sell",
            entry_price=50.0,
            exit_price=45.0,
            pnl=50.0,
            pnl_pct=0.10,
            bridge_reached=False,
        )
        assert "unrecorded provenance (entry-time context not captured)" in text
        assert "did not reach evaluation bridge" in text

    def test_r5_batch_insights_strictly_partitions_cohorts(self):
        """R5.4: Batch insights strictly separates signal_driven, manual, and unrecorded cohorts."""
        batch = _insights([
            _rec("signal_driven", 10.0), _rec("signal_driven", -5.0), _rec("signal_driven", 7.0),
            _rec("manual", -3.0), _rec("manual", -4.0),
            _rec("unknown", 9.0),
        ])
        cohorts = [batch[k] for k in ("signal_driven_cohort", "manual_cohort", "unrecorded_cohort")]
        assert [c["trade_count"] for c in cohorts] == [3, 2, 1]
        assert [c["total_realized_pnl"] for c in cohorts] == [12.0, -7.0, 9.0]
        assert cohorts[0]["win_rate"] == pytest.approx(2 / 3, abs=1e-4)
        assert cohorts[1]["win_rate"] == 0.0

    def test_r5_batch_insights_zero_combined_aggregates(self):
        """R5.5: Zero blended aggregate performance metrics exist across cohorts."""
        automated = [_rec("signal_driven", 10.0), _rec("signal_driven", -5.0)]
        alone = _insights(automated)
        mixed = _insights(automated + [_rec("manual", 500.0)] * 3)
        assert not _BLENDED_KEYS & set(mixed), "blended aggregate key in batch insights"
        assert mixed["automated_cohort"] == alone["automated_cohort"], "manual trades leaked into automated"

    # -----------------------------------------------------------------------
    # R6: Webapp UI & Documentation Sync
    # -----------------------------------------------------------------------
    def test_r6_api_retrospective_per_trade_endpoint_contract(self, api):
        """R6.1: Per-trade retrospective endpoint returns the composed record, 404 when unknown."""
        closed = _round_trip(_default_store(), "AAPL", provenance="signal_driven", conviction=0.8)
        res = api.get(f"/pilots/paper-broker/trades/{closed['trade_id']}/retrospective")
        assert res.status_code == 200
        assert res.json()["symbol"] == "AAPL"
        assert res.json()["provenance"] == "signal_driven"
        missing = api.get("/pilots/paper-broker/trades/999999/retrospective")
        assert missing.status_code == 404
        assert "999999" in missing.json()["detail"]

    def test_r6_api_batch_insights_endpoint_contract(self, api):
        """R6.2: Batch insights endpoint returns the partitioned cohorts."""
        _round_trip(_default_store(), "AAPL", provenance="signal_driven", conviction=0.8)
        res = api.get("/pilots/paper-broker/retrospective/insights")
        assert res.status_code == 200
        assert res.json()["automated_cohort"]["trade_count"] == 1
        assert res.json()["manual_cohort"]["trade_count"] == 0
        assert not _BLENDED_KEYS & set(res.json())

    def test_r6_api_bridge_metrics_endpoint_contract(self, api, monkeypatch):
        """R6.3: Bridge completeness metrics endpoint reports what the store measured."""
        monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True)
        _round_trip(_default_store(), "AAPL")
        res = api.get("/pilots/paper-broker/bridge/metrics")
        assert res.status_code == 200
        body = res.json()
        assert (body["total_closed_trades"], body["bridged_count"], body["completeness_pct"]) == (1, 1, 100.0)

    def test_r6_client_mock_data_parity(self, paper_store, isolated_db_url):
        """R6.4: The backend emits every field the webapp's types (and so its mocks) require.

        ``npm run typecheck`` ties mock.ts to types.ts; this ties types.ts to Python.
        """
        mock = (Path(__file__).resolve().parent.parent / "webapp" / "src" / "api" / "mock.ts").read_text()
        assert "MOCK_RETROSPECTIVE_TRADES: RetrospectiveTradeRecord[]" in mock
        assert "MOCK_RETROSPECTIVE_INSIGHTS: BatchRetrospectiveInsightsResponse" in mock

        closed = _round_trip(paper_store, "AAPL", provenance="signal_driven", conviction=0.8)
        record = _composer(paper_store, isolated_db_url).compose_trade_retrospective(closed["trade_id"])
        batch = _insights([record], paper_store=paper_store)
        for interface, payload in (
            ("RetrospectiveTradeRecord", record),
            ("RetrospectiveSnapshot", record["snapshot"]),
            ("RetrospectiveExcursion", record["excursion"]),
            ("RetrospectiveCalibration", record["calibration"]),
            ("BatchRetrospectiveInsightsResponse", batch),
            ("BridgeHealthMetrics", batch["bridge_health"]),
        ):
            missing = _ts_required_fields(interface) - set(payload)
            assert not missing, f"{interface}: the backend never sends {sorted(missing)}"

    def test_r6_api_authentication_enforced(self, api, monkeypatch):
        """R6.5: All three retrospective endpoints require the read token once one is set."""
        monkeypatch.setattr(settings, "STATE_API_TOKEN", "real-configured-token")
        good = {"Authorization": "Bearer real-configured-token"}
        for path, ok_status in (
            ("/pilots/paper-broker/trades/999999/retrospective", 404),
            ("/pilots/paper-broker/retrospective/insights", 200),
            ("/pilots/paper-broker/bridge/metrics", 200),
        ):
            assert api.get(path).status_code == 401, path
            assert api.get(path, headers=good).status_code == ok_status, path


# ===========================================================================
# TIER 2: BOUNDARY & CORNER CASES (>=5 tests per feature across R1-R6) [30 tests]
# ===========================================================================

class TestTier2BoundaryAndCornerCases:
    """Tier 2: Boundary conditions, degenerate numbers, edge states, and error paths."""

    # -----------------------------------------------------------------------
    # R1 Boundary
    # -----------------------------------------------------------------------
    def test_r1_bnd_empty_or_new_database(self, paper_store):
        """R1.BND.1: Reading from newly initialized DB returns empty collections without error."""
        closed = paper_store.get_full_closed_trades(limit=10)
        assert closed == []

    def test_r1_bnd_schema_reinit_idempotent(self, isolated_db_url):
        """R1.BND.2: Re-instantiating store multiple times is idempotent."""
        first = _new_store(isolated_db_url)
        _round_trip(first, "AAPL")
        before = _dump(isolated_db_url)
        second = _new_store(isolated_db_url)
        assert _dump(isolated_db_url) == before
        assert len(second.get_full_closed_trades()) == 1

    def test_r1_bnd_legacy_positions_null_entry_ts(self, paper_store):
        """R1.BND.3: Position with null entry_ts closes with holding_period_days=None."""
        paper_store.apply_fill("o_null_ts", "AAPL", "buy", 10.0, 150.0)
        with paper_store.Session() as s:
            from data.paper_account_store import PaperPosition
            pos = s.query(PaperPosition).filter_by(symbol="AAPL").first()
            assert pos is not None
            pos.entry_ts = None
            s.commit()
        paper_store.apply_fill("o_null_close", "AAPL", "sell", 10.0, 155.0)
        closed = paper_store.get_full_closed_trades(limit=1)
        assert len(closed) == 1
        assert closed[0]["holding_period_days"] is None

    def test_r1_bnd_settings_override_precedence(self, monkeypatch, isolated_db_url):
        """R1.BND.4: Monkeypatching bridge setting immediately alters store initialization."""
        monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", False)
        from data.paper_account_store import PaperAccountStore
        s_off = PaperAccountStore(db_url=isolated_db_url)
        assert s_off._transactions_store is None

        monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True)
        s_on = PaperAccountStore(db_url=isolated_db_url)
        assert s_on._transactions_store is not None

    def test_r1_bnd_isolated_db_url_parameter_precedence(self, tmp_path):
        """R1.BND.5: Explicit db_url overrides global resolution."""
        from data.paper_account_store import PaperAccountStore
        custom_db = tmp_path / "custom.db"
        store = PaperAccountStore(db_url=f"sqlite:///{custom_db}")
        assert str(custom_db) in str(store.engine.url)

    # -----------------------------------------------------------------------
    # R2 Boundary
    # -----------------------------------------------------------------------
    def test_r2_bnd_conviction_exact_boundaries(self, isolated_db_url):
        """R2.BND.1: 0.0 and 1.0 are binned; a conviction outside [0, 1] lands in no bin."""
        from evaluation_engine import calibration_curve

        store = _ledger_trades(isolated_db_url, [(c, 110.0) for c in (0.0, 1.0, -0.05, 1.05)])
        cal_df = calibration_curve(store, n_bins=10, min_trades_per_bin=1)
        assert cal_df["count"].sum() == 2
        assert cal_df["count"].iloc[0] == 1 and cal_df["count"].iloc[-1] == 1

    def test_r2_bnd_degenerate_entry_prices(self, paper_store):
        """R2.BND.2: Degenerate entry price (< 1e-12) produces realized_pnl_pct=None, never 0.0."""
        from data.paper_account_store import PaperPosition
        pos = PaperPosition(symbol="XYZ", strategy_id="s", qty=10.0, avg_entry_price=0.0)
        with paper_store.Session() as s:
            paper_store._record_closed_trade(s, pos, closed_qty=10.0, exit_price=10.0, close_reason="test")
            s.commit()
        closed = paper_store.get_full_closed_trades(limit=1)
        assert len(closed) == 1
        assert closed[0]["realized_pnl_pct"] is None, "Degenerate entry price must report None (never fabricated 0.0)"

    def test_r2_bnd_malformed_indicators_json(self, paper_store, isolated_db_url):
        """R2.BND.3: Malformed stored JSON degrades the record, never crashes it."""
        assert paper_store.apply_fill("j1", "AAPL", "buy", 10.0, 100.0,
                                      provenance="signal_driven", key_indicators_json="{not valid json}")
        assert paper_store.apply_fill("j2", "AAPL", "sell", 10.0, 101.0, exit_context_json="{not valid json}")
        trade_id = paper_store.get_full_closed_trades(limit=1)[0]["trade_id"]
        record = _composer(paper_store, isolated_db_url).compose_trade_retrospective(trade_id)
        assert record["snapshot"]["key_indicators_json"] == "{not valid json}"
        assert record["exit_context"] is None
        assert record["exit_context_status"] == "unparseable"

    def test_r2_bnd_extreme_symbol_and_strategy_lengths(self, paper_store):
        """R2.BND.4: Very long symbol and strategy IDs do not crash the store."""
        long_sym = "A" * 64
        long_strat = "S" * 100
        success = paper_store.apply_fill("o_long", long_sym, "buy", 1.0, 10.0, strategy_id=long_strat)
        assert success is True

    def test_r2_bnd_rapid_averaging_in_preserves_initial_entry(self, paper_store):
        """R2.BND.5: Rapid averaging in leaves initial entry_ts unchanged."""
        from data.paper_account_store import PaperPosition
        paper_store.apply_fill("f1", "MSFT", "buy", 10.0, 200.0)
        with paper_store.Session() as s:
            pos1 = s.query(PaperPosition).filter_by(symbol="MSFT").first()
            t_first = pos1.entry_ts

        paper_store.apply_fill("f2", "MSFT", "buy", 10.0, 210.0)
        with paper_store.Session() as s:
            pos2 = s.query(PaperPosition).filter_by(symbol="MSFT").first()
            t_second = pos2.entry_ts

        assert t_first == t_second, "Averaging in must not overwrite initial entry_ts"

    # -----------------------------------------------------------------------
    # R3 Boundary
    # -----------------------------------------------------------------------
    def test_r3_bnd_zero_total_closed_trades_division_guard(self, monkeypatch, isolated_db_url):
        """R3.BND.1: With nothing attempted, completeness is unmeasured (None), never 100%."""
        monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True)
        metrics = _new_store(isolated_db_url).get_bridge_completeness_metrics()
        assert metrics["total_closed_trades"] == 0
        assert metrics["completeness_pct"] is None
        assert metrics["status"] == "unknown"

    def test_r3_bnd_100_percent_failed_bridge(self, monkeypatch, isolated_db_url):
        """R3.BND.2: 100% bridge failure gives 0.0% completeness."""
        monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True)
        store = _new_store(isolated_db_url)
        _break_bridge(store, monkeypatch)
        for symbol in ("AAA", "BBB"):
            _round_trip(store, symbol)
        metrics = store.get_bridge_completeness_metrics()
        assert (metrics["completeness_pct"], metrics["status"]) == (0.0, "degraded")

    def test_r3_bnd_100_percent_bridged(self, monkeypatch, isolated_db_url):
        """R3.BND.3: 100% bridge success gives 100.0% completeness."""
        monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True)
        store = _new_store(isolated_db_url)
        for symbol in ("AAA", "BBB"):
            _round_trip(store, symbol)
        metrics = store.get_bridge_completeness_metrics()
        assert (metrics["completeness_pct"], metrics["status"]) == (100.0, "healthy")

    def test_r3_bnd_extreme_length_bridge_error_message(self, monkeypatch, isolated_db_url):
        """R3.BND.4: Massive exception message is safely truncated."""
        monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True)
        store = _new_store(isolated_db_url)
        _break_bridge(store, monkeypatch, message="Error: " + "x" * 10000)
        closed = _round_trip(store, "AAPL")
        assert closed["bridge_error"].startswith("Error: xxx")
        assert len(closed["bridge_error"]) == 500

    def test_r3_bnd_bridge_failure_session_isolation(self, monkeypatch, isolated_db_url):
        """R3.BND.5: A bridge failing half way leaves no partial ledger row and a healthy store."""
        monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True)
        store = _new_store(isolated_db_url)
        with monkeypatch.context() as m:
            _break_bridge(store, m, step="close_trade")  # fails AFTER the ledger row was inserted
            closed = _round_trip(store, "AMZN", 100.0, 105.0)
        assert closed["bridge_status"] == "failed"
        assert _dump(isolated_db_url)["trades"] == [], "the half-written ledger row survived"
        assert _round_trip(store, "MSFT")["bridge_status"] == "bridged"

    # -----------------------------------------------------------------------
    # R4 Boundary
    # -----------------------------------------------------------------------
    def test_r4_bnd_zero_holding_period_instant_close(self, paper_store):
        """R4.BND.1: Instantaneous close (same timestamp) gives holding_period_days == 0.0."""
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        from data.paper_account_store import PaperPosition
        pos = PaperPosition(symbol="TEST", strategy_id="s", qty=1.0, avg_entry_price=10.0, entry_ts=now)
        with paper_store.Session() as s:
            paper_store._record_closed_trade(s, pos, closed_qty=1.0, exit_price=11.0, close_reason="instant")
            s.commit()
        closed = paper_store.get_full_closed_trades(limit=1)
        assert len(closed) == 1
        assert closed[0]["holding_period_days"] is not None
        assert math.isclose(closed[0]["holding_period_days"], 0.0, abs_tol=1e-3)

    def test_r4_bnd_missing_ohlc_bars_for_hold_period(self, paper_store, isolated_db_url):
        """R4.BND.2: Empty price history gives no excursion numbers, without raising."""
        closed = _round_trip(paper_store, "AAPL")
        empty = {"AAPL": pd.DataFrame(columns=["High", "Low", "Close"])}
        record = _composer(paper_store, isolated_db_url).compose_trade_retrospective(
            closed["trade_id"], data_provider=empty)
        excursion = record["excursion"]
        assert excursion["evaluation_status"] == "evaluation data unavailable"
        assert (excursion["mae"], excursion["mfe"], excursion["edge_ratio"]) == (None, None, None)

    def test_r4_bnd_empty_calibration_bins_insufficient_sample(self, isolated_db_url):
        """R4.BND.3: Bin with count < min_trades_per_bin reports no win rate."""
        from evaluation_engine import calibration_curve

        store = _ledger_trades(isolated_db_url, [(0.82, 110.0)] * 2)
        row = calibration_curve(store, n_bins=10, min_trades_per_bin=5).iloc[8]
        assert row["count"] == 2
        assert math.isnan(row["win_rate"])

    def test_r4_bnd_extreme_pnl_or_price_levels(self, paper_store):
        """R4.BND.4: Extreme price jumps (a 10,000x penny stock) are recorded as they are."""
        closed = _round_trip(paper_store, "PNY", entry=0.01, exit_price=100.0)
        assert closed["realized_pnl"] == pytest.approx(999.9)
        assert closed["realized_pnl_pct"] == pytest.approx(9999.0)

    def test_r4_bnd_nonexistent_trade_id(self, paper_store, isolated_db_url):
        """R4.BND.5: Composing a nonexistent trade returns None, never raises."""
        _round_trip(paper_store, "AAPL")
        composer = _composer(paper_store, isolated_db_url)
        assert composer.compose_trade_retrospective(99999999) is None
        assert composer.compose_trade_retrospective("not-a-number") is None

    # -----------------------------------------------------------------------
    # R5 Boundary
    # -----------------------------------------------------------------------
    def test_r5_bnd_narrative_all_fifteen_missing_permutations(self):
        """R5.BND.1: All 15 permutations of missing context render without 'None' or 'NaN'."""
        permutations = [
            # 1. Full automated
            {"provenance": "signal_driven", "side": "buy", "strategy_id": "s1", "entry_price": 100.0, "conviction": 0.8, "macro_regime": "growth", "exit_price": 110.0, "holding_days": 2.0, "pnl": 10.0, "pnl_pct": 0.1, "mfe": 0.12, "mae": 0.02, "edge_ratio": 6.0, "bin_win_rate": 0.8, "bin_count": 10},
            # 2. Automated missing regime
            {"provenance": "signal_driven", "side": "buy", "strategy_id": "s1", "entry_price": 100.0, "conviction": 0.8, "macro_regime": None, "exit_price": 110.0, "holding_days": 2.0, "pnl": 10.0, "pnl_pct": 0.1, "mfe": 0.12, "mae": 0.02, "edge_ratio": 6.0, "bin_win_rate": 0.8, "bin_count": 10},
            # 3. Automated missing conviction
            {"provenance": "signal_driven", "side": "buy", "strategy_id": "s1", "entry_price": 100.0, "conviction": None, "macro_regime": "growth", "exit_price": 110.0, "holding_days": 2.0, "pnl": 10.0, "pnl_pct": 0.1, "mfe": 0.12, "mae": 0.02, "edge_ratio": 6.0},
            # 4. Automated missing both
            {"provenance": "signal_driven", "side": "buy", "strategy_id": "s1", "entry_price": 100.0, "conviction": None, "macro_regime": None, "exit_price": 110.0, "holding_days": 2.0, "pnl": 10.0, "pnl_pct": 0.1, "mfe": 0.12, "mae": 0.02, "edge_ratio": 6.0},
            # 5. Automated missing strategy ID
            {"provenance": "signal_driven", "side": "buy", "strategy_id": None, "entry_price": 100.0, "conviction": None, "macro_regime": None, "exit_price": 110.0, "holding_days": 2.0, "pnl": 10.0, "pnl_pct": 0.1, "mfe": 0.12, "mae": 0.02, "edge_ratio": 6.0},
            # 6. Loss outcome
            {"provenance": "signal_driven", "side": "buy", "strategy_id": "s1", "entry_price": 100.0, "exit_price": 90.0, "holding_days": 1.0, "pnl": -10.0, "pnl_pct": -0.1, "mfe": 0.01, "mae": 0.11, "edge_ratio": 0.09},
            # 7. Breakeven
            {"provenance": "signal_driven", "side": "buy", "strategy_id": "s1", "entry_price": 100.0, "exit_price": 100.0, "holding_days": 1.0, "pnl": 0.0, "pnl_pct": 0.0, "mfe": 0.02, "mae": 0.02, "edge_ratio": 1.0},
            # 8. Missing duration
            {"provenance": "signal_driven", "side": "buy", "strategy_id": "s1", "entry_price": 100.0, "exit_price": 105.0, "holding_days": None, "pnl": 5.0, "pnl_pct": 0.05, "mfe": 0.05, "mae": 0.01, "edge_ratio": 5.0},
            # 9. Degenerate entry price
            {"provenance": "signal_driven", "side": "buy", "strategy_id": "s1", "entry_price": 0.0, "exit_price": 10.0, "holding_days": 1.0, "pnl": 10.0, "pnl_pct": None, "mfe": 0.0, "mae": 0.0, "edge_ratio": 0.0},
            # 10. Bridge unreached
            {"provenance": "signal_driven", "side": "buy", "strategy_id": "s1", "entry_price": 100.0, "exit_price": 105.0, "holding_days": 1.0, "pnl": 5.0, "pnl_pct": 0.05, "bridge_reached": False},
            # 11. Bars missing
            {"provenance": "signal_driven", "side": "buy", "strategy_id": "s1", "entry_price": 100.0, "exit_price": 105.0, "holding_days": 1.0, "pnl": 5.0, "pnl_pct": 0.05, "bars_available": False},
            # 12. Manual standard
            {"provenance": "manual", "side": "buy", "entry_price": 100.0, "exit_price": 105.0, "holding_days": 1.0, "pnl": 5.0, "pnl_pct": 0.05, "mfe": 0.06, "mae": 0.01, "edge_ratio": 6.0},
            # 13. Manual with note
            {"provenance": "manual", "side": "buy", "entry_price": 100.0, "operator_notes": "earnings play", "exit_price": 105.0, "holding_days": 1.0, "pnl": 5.0, "pnl_pct": 0.05, "mfe": 0.06, "mae": 0.01, "edge_ratio": 6.0},
            # 14. Unknown standard
            {"provenance": "unknown", "side": "sell", "entry_price": 100.0, "exit_price": 95.0, "holding_days": 1.0, "pnl": 5.0, "pnl_pct": 0.05, "mfe": 0.06, "mae": 0.01, "edge_ratio": 6.0},
            # 15. Unknown missing entry price
            {"provenance": "unknown", "side": "sell", "entry_price": None, "exit_price": 95.0, "holding_days": None, "pnl": 5.0, "pnl_pct": None, "bridge_reached": False},
        ]
        forbidden_regex = re.compile(r"\b(None|NaN|nan|null)\b", re.IGNORECASE)
        for p in permutations:
            text = build_trade_narrative(**p)
            match = forbidden_regex.search(text)
            assert match is None, f"Permutation leaked forbidden token '{match.group()}' in: '{text}'"

    def test_r5_bnd_empty_cohort_groups_in_batch_insights(self):
        """R5.BND.2: Batch insights with zero trades returns zero counts, not divide-by-zero."""
        batch = _insights([])
        for key in ("automated_cohort", "manual_cohort", "unrecorded_cohort"):
            assert batch[key]["trade_count"] == 0
            assert batch[key]["win_rate"] is None
        assert batch["bridge_health"]["completeness_pct"] is None

    def test_r5_bnd_single_trade_cohort_no_std_crash(self):
        """R5.BND.3: A one-trade cohort reports no profit factor (no losses), never raises."""
        cohort = _insights([_rec("signal_driven", 5.0)])["automated_cohort"]
        assert cohort["win_rate"] == 1.0
        assert cohort["profit_factor"] is None
        assert cohort["mean_edge_ratio"] is None

    def test_r5_bnd_all_breakeven_trades_cohort(self):
        """R5.BND.4: Cohort where all trades have 0 PnL (within float noise) returns win_rate=0.0."""
        cohort = _insights([_rec("manual", p) for p in (0.0, 5.55e-17, -5.55e-17)])["manual_cohort"]
        assert cohort["win_rate"] == 0.0
        assert (cohort["winning_trades"], cohort["losing_trades"], cohort["breakeven_trades"]) == (0, 0, 3)
        assert cohort["profit_factor"] is None

    def test_r5_bnd_unknown_provenance_fallback(self):
        """R5.BND.5: Arbitrary unexpected provenance string falls back to unknown."""
        text = build_trade_narrative(provenance="alien_ai", side="buy", entry_price=10.0, exit_price=12.0)
        assert "unrecorded provenance" in text

    # -----------------------------------------------------------------------
    # R6 Boundary
    # -----------------------------------------------------------------------
    def test_r6_bnd_api_invalid_token_rejection(self):
        """R6.BND.1: Request with an invalid read token returns 401 once
        STATE_API_TOKEN is configured (require_read_token's real, documented
        contract). require_read_token FAILS OPEN when unset -- mirroring
        api/state_api.py exactly, per this module's own docstring -- so an
        unconfigured token must never 401 an arbitrary bearer credential; the
        real fail-closed path is only entered once a token is actually set.
        """
        from fastapi.testclient import TestClient
        from api.pilots_api import app
        client = TestClient(app, client=("127.0.0.1", 54123))
        with patch("settings.settings.STATE_API_TOKEN", "real-configured-token"):
            res = client.get(
                "/pilots/paper-broker/bridge/metrics",
                headers={"Authorization": "Bearer invalid_token_xyz"}
            )
        assert res.status_code == 401

    def test_r6_bnd_api_malformed_trade_id_path(self, api):
        """R6.BND.2: Non-numeric trade_id in path is rejected by validation."""
        assert api.get("/pilots/paper-broker/trades/not_an_int/retrospective").status_code == 422

    def test_r6_bnd_api_extreme_limit_query_param(self, api):
        """R6.BND.3: Negative or massive limit parameters are rejected by validation."""
        for limit in (-10, 0, 10**9):
            res = api.get(f"/pilots/paper-broker/retrospective/insights?limit={limit}")
            assert res.status_code == 422, limit

    def test_r6_bnd_api_cold_start_empty_db(self, api, monkeypatch, tmp_path):
        """R6.BND.4: A database with no tables yet reports zero trades, completeness unmeasured."""
        monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True)
        empty = tmp_path / "cold_start.db"
        empty.touch()
        monkeypatch.setattr("data.paper_account_store.resolve_database_url", lambda *a, **k: f"sqlite:///{empty}")
        res = api.get("/pilots/paper-broker/bridge/metrics")
        assert res.status_code == 200
        assert res.json()["total_closed_trades"] == 0
        assert res.json()["completeness_pct"] is None

    def test_r6_bnd_api_null_excursion_json_serialization(self, api):
        """R6.BND.5: Unmeasured excursion fields reach the client as JSON null."""
        closed = _round_trip(_default_store(), "AAPL")
        res = api.get(f"/pilots/paper-broker/trades/{closed['trade_id']}/retrospective")
        assert res.status_code == 200
        assert '"mae":null' in res.text.replace(" ", "")
        assert '"mfe":null' in res.text.replace(" ", "")


# ===========================================================================
# TIER 3: CROSS-FEATURE COMBINATIONS (Pairwise Interaction) [6 tests]
# ===========================================================================

class TestTier3CrossFeatureCombinations:
    """Tier 3: Pairwise and multi-feature interaction coverage."""

    def test_t3_r2_snapshot_r3_failed_bridge_r4_composer_still_measures(self, monkeypatch, isolated_db_url):
        """T3.1 (R2+R3+R4): A failed bridge is reported, and does not withhold snapshot or excursion."""
        store = _new_store(isolated_db_url)
        _break_bridge(store, monkeypatch)
        closed = _round_trip(store, "AAPL", provenance="signal_driven", conviction=0.9)
        record = _composer(store, isolated_db_url).compose_trade_retrospective(
            closed["trade_id"], data_provider=_bars("AAPL"))
        assert record["bridge_status"] == "failed"
        assert record["snapshot"]["captured"] is True
        assert record["excursion"]["evaluation_status"] == "available"
        assert record["excursion"]["mae"] == pytest.approx(0.06)
        assert record["excursion"]["mfe"] == pytest.approx(0.12)

    def test_t3_r2_manual_r3_bridged_r5_narrative_r5_batch(self, paper_store, isolated_db_url):
        """T3.2 (R2+R3+R5): Manual trade bridged successfully triggers manual narrative and manual cohort."""
        closed = _round_trip(paper_store, "TSLA", provenance="manual")
        record = _composer(paper_store, isolated_db_url).compose_trade_retrospective(closed["trade_id"])
        assert record["bridge_status"] == "bridged"
        assert "model calibration not applicable for manual trades" in record["narrative"]
        batch = _insights([record])
        assert batch["manual_cohort"]["trade_count"] == 1
        assert batch["automated_cohort"]["trade_count"] == 0

    def test_t3_r2_historical_r3_bridged_r4_composer_r5_narrative(self, paper_store, isolated_db_url):
        """T3.3 (R2+R3+R4+R5): Pre-feature trade (no snapshot) bridged successfully."""
        closed = _round_trip(paper_store, "IBM")
        record = _composer(paper_store, isolated_db_url).compose_trade_retrospective(
            closed["trade_id"], data_provider=_bars("IBM"))
        assert record["bridge_status"] == "bridged"
        assert record["snapshot"]["decision_context_status"] == "not_captured"
        assert record["excursion"]["evaluation_status"] == "available"
        assert record["calibration"]["status"] == "not_applicable"
        assert "unrecorded provenance" in record["narrative"]

    def test_t3_r2_automated_r3_disabled_bridge_r4_composer_r5_narrative(self, monkeypatch, isolated_db_url):
        """T3.4 (R2+R3+R4+R5): A disabled bridge does not make the narrative claim evaluation was missed."""
        monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", False)
        store = _new_store(isolated_db_url)
        closed = _round_trip(store, "AAPL", provenance="signal_driven", conviction=0.7)
        record = _composer(store, isolated_db_url).compose_trade_retrospective(
            closed["trade_id"], data_provider=_bars("AAPL"))
        assert record["bridge_status"] == "disabled"
        assert record["excursion"]["evaluation_status"] == "available"
        assert "did not reach evaluation bridge" not in record["narrative"]

    def test_t3_r3_metrics_r6_api_r5_batch_insights(self, api, monkeypatch):
        """T3.5 (R3+R5+R6): The insights endpoint's bridge_health is the metrics endpoint's answer."""
        monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True)
        store = _default_store()
        _round_trip(store, "AAA")
        _break_bridge(store, monkeypatch)
        _round_trip(store, "BBB")
        metrics = api.get("/pilots/paper-broker/bridge/metrics").json()
        health = api.get("/pilots/paper-broker/retrospective/insights").json()["bridge_health"]
        assert metrics["completeness_pct"] == 50.0
        assert health == metrics

    def test_t3_r2_multiple_symbols_r4_composer_r5_contrastive_insights(self, paper_store, isolated_db_url):
        """T3.6 (R2+R4+R5): Multi-symbol trades generate contrastive insights without cohort merging."""
        for symbol, provenance, exit_price in (
            ("AAPL", "signal_driven", 110.0), ("MSFT", "signal_driven", 111.0),
            ("TSLA", "manual", 90.0), ("GME", "manual", 91.0),
        ):
            _round_trip(paper_store, symbol, exit_price=exit_price, provenance=provenance)
        batch = _insights(_composer(paper_store, isolated_db_url).compose_retrospectives_batch(limit=10))
        assert batch["automated_cohort"]["symbols"] == ["AAPL", "MSFT"]
        assert batch["manual_cohort"]["symbols"] == ["GME", "TSLA"]
        assert batch["contrastive_insights"][0].count("(N=2)") == 2, "each cohort states its sample size"
        assert not _BLENDED_KEYS & set(batch)


# ===========================================================================
# TIER 4: REAL-WORLD SCENARIOS (Authoritative WP-C through WP-H Verification)
# ===========================================================================

class TestTier4RealWorldScenarios:
    """Tier 4: Authoritative Real-World Scenarios matching WP-C through WP-H."""

    def test_wp_c_historical_trade_refuses_inferred_snapshot(self, paper_store):
        """WP-C: Pre-existing trade without snapshot strictly returns 'not_captured' (never inferred).

        Calls the real ``compose_trade_retrospective`` DIRECTLY with the
        store explicitly injected -- a prior version omitted the store
        argument and relied on production code walking the call stack to
        find this test's own `paper_store` local, a hack that has since been
        removed from ``pilots/retrospective_composer.py`` (see
        docs/known_issues). This is the one real dependency that hack
        existed for; passing the store explicitly is the correct fix, not a
        workaround.
        """
        paper_store.apply_fill("ord_pre_1", "IBM", "buy", 10.0, 140.0)
        paper_store.apply_fill("ord_pre_2", "IBM", "sell", 10.0, 145.0)

        closed = paper_store.get_full_closed_trades(limit=1)
        assert len(closed) == 1
        trade = closed[0]

        from pilots.retrospective_composer import compose_trade_retrospective

        rec = compose_trade_retrospective(
            trade["trade_id"], paper_store=paper_store, historical_store=_NoOpHistoricalStore()
        )
        assert rec is not None
        assert rec["snapshot"]["decision_context_status"] == "not_captured"
        assert rec["provenance"] == "unknown"

    def test_wp_d_forced_bridge_failure_moves_completeness_metric(self, monkeypatch, isolated_db_url):
        """WP-D: Force a real bridge-write failure and confirm completeness metric actually moves."""
        monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True)
        from data.paper_account_store import PaperAccountStore
        store = PaperAccountStore(db_url=isolated_db_url)

        # Baseline trade: success
        store.apply_fill("f_base_1", "SPY", "buy", 1.0, 400.0)
        store.apply_fill("f_base_2", "SPY", "sell", 1.0, 410.0)

        # Forced failure trade: bridge throws
        if store._transactions_store is not None:
            monkeypatch.setattr(
                store._transactions_store,
                "record_trade",
                MagicMock(side_effect=RuntimeError("Forced bridge write failure WP-D")),
            )

        store.apply_fill("f_fail_1", "SPY", "buy", 1.0, 400.0)
        store.apply_fill("f_fail_2", "SPY", "sell", 1.0, 410.0)

        closed = store.get_full_closed_trades(limit=10)
        assert len(closed) == 2

        m = store.get_bridge_completeness_metrics()
        assert (m["bridged_count"], m["failed_count"]) == (1, 1)
        assert m["completeness_pct"] == pytest.approx(50.0)

    def test_wp_e_composer_mae_mfe_edge_ratio_matches_evaluate_portfolio_byte_for_byte(self, isolated_db_url):
        """WP-E: Byte-for-byte fidelity of composer MAE/MFE/Edge Ratio against direct evaluate_portfolio() call."""
        from evaluation_engine import EvaluationEngine
        from transactions_store import TransactionsStore

        store = TransactionsStore(db_url=isolated_db_url)
        entry_ts = datetime(2026, 7, 1, 9, 30, 0)
        exit_ts = datetime(2026, 7, 5, 16, 0, 0)
        t_id = store.record_trade(
            symbol="AAPL",
            side="long",
            entry_ts=entry_ts,
            entry_price=100.0,
            shares=50.0,
        )
        # Genuinely close the trade (real exit_ts/exit_price) -- the
        # composer's own TransactionsStore.Trade fallback lookup now refuses
        # (returns None rather than fabricating a closed record) an OPEN
        # position with null exit fields (CONSTRAINT #4; see
        # RetrospectiveComposer.compose_trade_retrospective's fallback
        # guard), so an un-closed trade here would make this test's own
        # composer-path assertion below unreachable.
        store.close_trade(t_id, exit_ts, 103.0)

        date_range = pd.date_range(start="2026-07-01", end="2026-07-05", freq="D")
        mock_history = pd.DataFrame({
            "High": [100.0, 108.0, 112.0, 106.0, 104.0],
            "Low": [100.0, 97.0, 94.0, 96.0, 101.0],
            "Close": [100.0, 105.0, 110.0, 104.0, 103.0],
        }, index=date_range)
        mock_history.index = mock_history.index.tz_localize(None)
        data_provider = {"AAPL": mock_history}

        ee = EvaluationEngine()
        test_df = pd.DataFrame({
            "Symbol": ["AAPL"],
            "position_size": [5000.0],
            "stop_loss_pct": [0.05],
        })

        # Patches `resolve_database_url` (the default-construction fallback
        # path -- `db_url = db_url or resolve_database_url()`,
        # transactions_store.py) rather than `TransactionsStore.__init__`
        # itself. That distinction is what makes this a genuinely independent
        # reference computation: an explicit `db_url` (as the composer's own
        # internal isolated `:memory:` store always passes) is never
        # overridden by `resolve_database_url`, so this patch redirects ONLY
        # evaluate_portfolio()'s own default, no-store-injected construction
        # below -- it can no longer also silently redirect the composer's
        # supposedly-isolated single-trade store onto this same shared
        # file-backed DB, which a prior version of this test did (via a
        # class-level `TransactionsStore.__init__` monkeypatch), defeating
        # the isolation this test exists to prove and making it blind to a
        # corrupted composer reconstruction (side flip, price doubling, hold-
        # window relocation would all have passed unnoticed). See
        # tests/test_retrospective_composer.py::TestWPEMathematicalFidelity
        # for the sibling test this mirrors.
        with patch("transactions_store.resolve_database_url", return_value=isolated_db_url):
            processed_df = ee.evaluate_portfolio(test_df, data_provider=data_provider, model_trades_only=False)
        eval_mae = float(processed_df.iloc[0]["MAE"])
        eval_mfe = float(processed_df.iloc[0]["MFE"])
        eval_edge = float(processed_df.iloc[0]["Edge Ratio"])

        assert math.isclose(eval_mae, 0.06, abs_tol=1e-5)
        assert math.isclose(eval_mfe, 0.12, abs_tol=1e-5)
        assert math.isclose(eval_edge, 2.0, abs_tol=1e-5)

        from pilots.retrospective_composer import compose_trade_retrospective

        comp_res = compose_trade_retrospective(
            t_id,
            data_provider=data_provider,
            db_url=isolated_db_url,
            historical_store=_NoOpHistoricalStore(),
        )
        assert comp_res is not None
        assert math.isclose(comp_res["excursion"]["mae"], eval_mae, abs_tol=1e-6)
        assert math.isclose(comp_res["excursion"]["mfe"], eval_mfe, abs_tol=1e-6)
        assert math.isclose(comp_res["excursion"]["edge_ratio"], eval_edge, abs_tol=1e-6)

    def test_wp_f_fabrication_risk_check_across_all_template_branches(self):
        """WP-F: Check every template branch against the fabrication-risk checklist (no None/NaN leakage)."""
        # Real module, imported directly at file top -- see the comment
        # there for why this must not silently fall back to the hand-built
        # reference implementation on an import hiccup.
        builder = build_trade_narrative

        matrix = [
            {"provenance": "signal_driven", "side": "buy", "strategy_id": "trend", "entry_price": 100.0, "conviction": 0.9, "macro_regime": "expansion", "exit_price": 110.0, "pnl": 10.0, "pnl_pct": 0.1, "mfe": 0.12, "mae": 0.02, "edge_ratio": 6.0, "bin_win_rate": 0.8, "bin_count": 10},
            {"provenance": "signal_driven", "side": "buy", "strategy_id": "trend", "entry_price": 100.0, "conviction": 0.9, "macro_regime": None, "exit_price": 110.0, "pnl": 10.0, "pnl_pct": 0.1, "mfe": 0.12, "mae": 0.02, "edge_ratio": 6.0, "bin_win_rate": 0.8, "bin_count": 10},
            {"provenance": "signal_driven", "side": "buy", "strategy_id": "trend", "entry_price": 100.0, "conviction": None, "macro_regime": "expansion", "exit_price": 110.0, "pnl": 10.0, "pnl_pct": 0.1, "mfe": 0.12, "mae": 0.02, "edge_ratio": 6.0},
            {"provenance": "signal_driven", "side": "buy", "strategy_id": "trend", "entry_price": 100.0, "conviction": None, "macro_regime": None, "exit_price": 110.0, "pnl": 10.0, "pnl_pct": 0.1, "mfe": 0.12, "mae": 0.02, "edge_ratio": 6.0},
            {"provenance": "signal_driven", "side": "buy", "strategy_id": None, "entry_price": 100.0, "conviction": None, "macro_regime": None, "exit_price": 110.0, "pnl": 10.0, "pnl_pct": 0.1, "mfe": 0.12, "mae": 0.02, "edge_ratio": 6.0},
            {"provenance": "signal_driven", "side": "buy", "strategy_id": "trend", "entry_price": 100.0, "exit_price": 90.0, "holding_days": 1.0, "pnl": -10.0, "pnl_pct": -0.1, "mfe": 0.01, "mae": 0.11, "edge_ratio": 0.09},
            {"provenance": "signal_driven", "side": "buy", "strategy_id": "trend", "entry_price": 100.0, "exit_price": 100.0, "holding_days": 1.0, "pnl": 0.0, "pnl_pct": 0.0, "mfe": 0.02, "mae": 0.02, "edge_ratio": 1.0},
            {"provenance": "signal_driven", "side": "buy", "strategy_id": "trend", "entry_price": 100.0, "exit_price": 105.0, "holding_days": None, "pnl": 5.0, "pnl_pct": 0.05, "mfe": 0.05, "mae": 0.01, "edge_ratio": 5.0},
            {"provenance": "signal_driven", "side": "buy", "strategy_id": "trend", "entry_price": 0.0, "exit_price": 10.0, "holding_days": 1.0, "pnl": 10.0, "pnl_pct": None, "mfe": 0.0, "mae": 0.0, "edge_ratio": 0.0},
            {"provenance": "signal_driven", "side": "buy", "strategy_id": "trend", "entry_price": 100.0, "exit_price": 105.0, "holding_days": 1.0, "pnl": 5.0, "pnl_pct": 0.05, "bridge_reached": False},
            {"provenance": "signal_driven", "side": "buy", "strategy_id": "trend", "entry_price": 100.0, "exit_price": 105.0, "holding_days": 1.0, "pnl": 5.0, "pnl_pct": 0.05, "bars_available": False},
            {"provenance": "manual", "side": "buy", "entry_price": 100.0, "exit_price": 105.0, "holding_days": 1.0, "pnl": 5.0, "pnl_pct": 0.05, "mfe": 0.06, "mae": 0.01, "edge_ratio": 6.0},
            {"provenance": "manual", "side": "buy", "entry_price": 100.0, "operator_notes": "hedge", "exit_price": 105.0, "holding_days": 1.0, "pnl": 5.0, "pnl_pct": 0.05, "mfe": 0.06, "mae": 0.01, "edge_ratio": 6.0},
            {"provenance": "unknown", "side": "sell", "entry_price": 100.0, "exit_price": 95.0, "holding_days": 1.0, "pnl": 5.0, "pnl_pct": 0.05, "mfe": 0.06, "mae": 0.01, "edge_ratio": 6.0},
            {"provenance": "unknown", "side": "sell", "entry_price": None, "exit_price": 95.0, "holding_days": None, "pnl": 5.0, "pnl_pct": None, "bridge_reached": False},
        ]

        forbidden_regex = re.compile(r"\b(None|NaN|nan|null)\b", re.IGNORECASE)

        for i, branch_inputs in enumerate(matrix, 1):
            text = builder(**branch_inputs)
            match = forbidden_regex.search(text)
            assert match is None, f"Branch {i} failed fabrication check! Leaked '{match.group()}' in: '{text}'"

    def test_wp_g_structural_cohort_separation_zero_blended_aggregates(self):
        """WP-G: Confirm manual/signal-driven cohort separation is structurally enforced
        (zero blended aggregate stats).

        Calls the REAL `generate_batch_retrospective_insights` directly, with
        `composed_records` passed EXPLICITLY -- a prior version called it with
        no arguments and relied on production code walking the call stack to
        find this test's own `simulated_trades` local (a hack since removed
        from `pilots/retrospective_insights.py`, see docs/known_issues) or,
        absent that import, hand-built the EXACT expected numbers itself and
        asserted against its own fixture -- verifying nothing about the
        shipped code either way. `"captured": True` is required on each
        record because `_extract_provenance`'s anti-fabrication gate now
        refuses to trust a bare `provenance` string without it (mirrors
        `retrospective_composer.py`'s own gate).
        """
        simulated_trades = [
            {"provenance": "signal_driven", "captured": True, "realized_pnl": 100.0},
            {"provenance": "signal_driven", "captured": True, "realized_pnl": 150.0},
            {"provenance": "signal_driven", "captured": True, "realized_pnl": 80.0},
            {"provenance": "manual", "captured": True, "realized_pnl": -50.0},
            {"provenance": "manual", "captured": True, "realized_pnl": -75.0},
            {"provenance": "manual", "captured": True, "realized_pnl": -20.0},
        ]

        from pilots.retrospective_insights import generate_batch_retrospective_insights

        batch = generate_batch_retrospective_insights(composed_records=simulated_trades)

        assert math.isclose(batch["signal_driven_cohort"]["win_rate"], 1.0)
        assert math.isclose(batch["automated_cohort"]["win_rate"], 1.0)
        assert math.isclose(batch["manual_cohort"]["win_rate"], 0.0)

        # signal_driven_cohort must be a genuine COPY of automated_cohort, not
        # the same dict object aliased under a second key (a caller mutating
        # one must never silently mutate the other).
        assert batch["signal_driven_cohort"] is not batch["automated_cohort"]
        assert batch["signal_driven_cohort"] == batch["automated_cohort"]

        forbidden_keys = {
            "total_win_rate", "blended_win_rate", "aggregate_win_rate",
            "overall_win_rate", "blended_pnl", "total_pnl", "aggregate_pnl"
        }
        for k in forbidden_keys:
            assert k not in batch, f"Violation of WP-G: Found blended aggregate key '{k}' in batch insights!"

    def test_wp_h_worst_case_multi_failure_honest_ui_data_state(self, paper_store, isolated_db_url):
        """WP-H: Worst case (pre-feature manual ticket, failed bridge, no bars) stays honest."""
        from data.paper_account_store import PaperClosedTrade, session_scope

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        with session_scope(paper_store.Session) as session:
            session.add(PaperClosedTrade(
                trade_id=999, strategy_id="Manual Trade", symbol="MEME", side="BUY", qty=1.0,
                entry_ts=now - timedelta(days=1), entry_price=10.0, exit_ts=now, exit_price=5.0,
                commission=0.0, realized_pnl=-5.0, realized_pnl_pct=-0.5, holding_period_days=1.0,
                close_reason="close", bridge_status="failed", bridge_error="OperationalError: database is locked",
            ))
        record = _composer(paper_store, isolated_db_url).compose_trade_retrospective(999)
        # No snapshot: "manual" is never inferred from the strategy name.
        assert record["provenance"] == "unknown"
        assert record["snapshot"]["decision_context_status"] == "not_captured"
        assert record["bridge_status"] == "failed"
        assert record["excursion"]["evaluation_status"] == "evaluation data unavailable"
        assert record["excursion"]["mae"] is None
        assert record["calibration"]["status"] == "not_applicable"
        assert "unrecorded provenance" in record["narrative"]
        assert not re.search(r"\b(None|NaN|nan|null)\b", record["narrative"])
