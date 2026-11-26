"""Tests for execution/model_trade_policy.py -- the one "is this trade model
evidence?" rule shared by Kelly, the scoring Edge Ratio, the ML paper
features and the paper -> trades bridge (2026-11-23 paper-feedback review)."""
from __future__ import annotations

import pandas as pd
import pytest

from execution import model_trade_policy as mtp


def _tx(rows):
    return pd.DataFrame(rows, columns=["symbol", "strategy", "entry_ts"])


class TestAllowlist:
    def test_default_allows_main_pipeline_only(self):
        assert mtp.is_model_strategy("main_pipeline")
        assert mtp.is_model_strategy("  MAIN_PIPELINE ")
        for sid in ("Manual Trade", "Delta Hedge", "untagged", "mcp-agent", "", None):
            assert not mtp.is_model_strategy(sid)

    def test_setting_extends_allowlist(self, monkeypatch):
        from settings import settings
        monkeypatch.setattr(settings, "MODEL_TRADE_STRATEGIES", ["main_pipeline", "pilot_x"])
        assert mtp.is_model_strategy("pilot_x")
        assert not mtp.is_model_strategy("mcp-agent")

    def test_unreadable_setting_falls_back_to_main_pipeline(self, monkeypatch):
        from settings import settings
        monkeypatch.setattr(settings, "MODEL_TRADE_STRATEGIES", [])
        assert mtp.model_strategies() == frozenset({"main_pipeline"})


class TestFilter:
    def test_drops_non_model_strategies_options_and_nan(self):
        df = _tx([
            ("AAPL", "main_pipeline", "2026-11-18T15:00:00"),
            ("MSFT", "Manual Trade", "2026-11-18T15:00:00"),
            ("AAPL 2026-12-18 $200 C", "main_pipeline", "2026-11-18T15:00:00"),
            ("NVDA", None, "2026-11-18T15:00:00"),
            ("AMD", "mcp-agent", "2026-11-18T15:00:00"),
        ])
        out = mtp.filter_model_trades(df)
        assert list(out["symbol"]) == ["AAPL"]

    def test_since_cut_keeps_on_or_after_and_drops_unparseable(self):
        df = _tx([
            ("A", "main_pipeline", "2026-11-16T20:00:00"),
            ("B", "main_pipeline", "2026-11-17T00:00:00"),
            ("C", "main_pipeline", pd.Timestamp("2026-11-19 10:00")),
            ("D", "main_pipeline", "not a date"),
        ])
        out = mtp.filter_model_trades(df, since="2026-11-17")
        assert list(out["symbol"]) == ["B", "C"]

    def test_excluded_trade_dropped_on_symbol_and_entry_for_transactions(self):
        df = _tx([
            ("SPY", "main_pipeline", "2026-09-30T14:34:25.398092"),  # naive = UTC
            ("SPY", "main_pipeline", "2026-10-01T14:34:25"),
        ])
        out = mtp.filter_model_trades(df)
        assert list(out["entry_ts"]) == ["2026-10-01T14:34:25"]

    def test_paper_ledger_requires_trade_id_match(self):
        df = pd.DataFrame({
            "symbol": ["SPY", "SPY"],
            "strategy_id": ["main_pipeline", "main_pipeline"],
            "entry_ts": ["2026-09-30T14:34:25.398092+00:00"] * 2,
            "trade_id": [2, 9],
        })
        out = mtp.filter_model_trades(df, strategy_col="strategy_id", ledger="paper")
        assert list(out["trade_id"]) == [9]

    @pytest.mark.parametrize("bad", [None, pd.DataFrame()])
    def test_empty_inputs(self, bad):
        out = mtp.filter_model_trades(bad)
        assert isinstance(out, pd.DataFrame) and out.empty

    def test_missing_strategy_column_is_no_evidence(self):
        df = pd.DataFrame({"symbol": ["A"], "entry_ts": ["2026-11-18"]})
        assert mtp.filter_model_trades(df).empty

    def test_invalid_since_is_no_evidence(self):
        df = _tx([("A", "main_pipeline", "2026-11-18")])
        assert mtp.filter_model_trades(df, since="garbage").empty


def test_freeze_status_uses_the_shared_table():
    import scripts.feature_freeze_status as ffs
    assert ffs.EXCLUDED_TRADES is mtp.EXCLUDED_TRADES


class TestUnverifiedCloses:
    """2026-11-26: unresolved unverified-close markers exclude a trade like
    EXCLUDED_TRADES (.claude/paper_split_fee_refund_oversell_exclusion_*)."""

    def test_filter_drops_rows_with_an_unverified_reason_and_their_round_trip(self):
        df = pd.DataFrame([
            {"symbol": "A", "strategy": "main_pipeline", "side": "long", "entry_ts": "2026-11-18T15:00:00",
             "notes": "Paper bridge (partial close), x", "unverified_reason": None},
            {"symbol": "A", "strategy": "main_pipeline", "side": "long", "entry_ts": "2026-11-18T15:00:00",
             "notes": "Paper bridge, x", "unverified_reason": "unverified close: test"},
            {"symbol": "B", "strategy": "main_pipeline", "side": "long", "entry_ts": "2026-11-18T15:00:00",
             "notes": "Paper bridge, x", "unverified_reason": float("nan")},
            {"symbol": "C", "strategy": "main_pipeline", "side": "long", "entry_ts": "2026-11-18T15:00:00",
             "notes": "Paper bridge, x", "unverified_reason": "  "},
        ])
        assert list(mtp.filter_model_trades(df)["symbol"]) == ["B", "C"]

    def test_round_trip_flags_and_row_reason(self):
        rows = [
            {"trade_id": 1, "symbol": "A", "strategy_id": "main_pipeline", "side": "buy",
             "entry_ts": "2026-11-18T15:00:00", "partial_close": True},
            {"trade_id": 2, "symbol": "A", "strategy_id": "main_pipeline", "side": "buy",
             "entry_ts": "2026-11-18T15:00:00", "partial_close": False, "unverified_reason": "u"},
            {"trade_id": 3, "symbol": "B", "strategy_id": "main_pipeline", "side": "buy",
             "entry_ts": "2026-11-18T15:00:00"},
        ]
        assert mtp.excluded_round_trip_flags(rows) == [True, True, False]
        assert mtp.row_exclusion_reason(rows[1]) == "u"
        assert mtp.row_exclusion_reason(rows[2]) is None

    def test_read_markers_missing_table_bad_table_and_bridged_key(self, tmp_path):
        from sqlalchemy import create_engine, text

        engine = create_engine(f"sqlite:///{tmp_path / 'm.db'}")
        assert mtp.read_unverified_closes(engine) == {}
        with engine.begin() as c:
            c.execute(text("CREATE TABLE paper_trade_exclusions (x INTEGER)"))
        with pytest.raises(mtp.UnverifiedMarkersUnreadable):
            mtp.read_unverified_closes(engine)
        with engine.begin() as c:
            c.execute(text("DROP TABLE paper_trade_exclusions"))
            c.execute(text("CREATE TABLE paper_trade_exclusions (trade_id INTEGER, reason TEXT, "
                           "resolved_at TEXT)"))
            c.execute(text("CREATE TABLE paper_closed_trades (trade_id INTEGER, bridged_trade_id INTEGER)"))
            c.execute(text("INSERT INTO paper_trade_exclusions VALUES (7, 'open', NULL), (8, 'done', '2026')"))
            c.execute(text("INSERT INTO paper_closed_trades VALUES (7, 70), (8, 80)"))
        assert mtp.read_unverified_closes(engine) == {7: "open"}
        assert mtp.read_unverified_closes(engine, key="bridged") == {70: "open"}
        with pytest.raises(ValueError):
            mtp.read_unverified_closes(engine, key="nope")
        engine.dispose()


class TestKellySampleStartDateValidator:
    """2026-11-23 review: an unparseable date used to empty the Kelly sample
    silently; it is now refused at load/assignment."""

    @pytest.mark.parametrize("value,expect", [("2026-11-17", "2026-11-17"), ("", ""), (" 2026-11-17 ", "2026-11-17")])
    def test_accepts_iso_or_empty(self, value, expect):
        from settings import Settings, settings
        out = Settings.__pydantic_validator__.validate_assignment(settings.model_copy(), "KELLY_SAMPLE_START_DATE", value)
        assert out.KELLY_SAMPLE_START_DATE == expect

    @pytest.mark.parametrize("value", ["11/17/2026", "2026-13-01", "garbage"])
    def test_refuses_anything_else(self, value):
        from settings import Settings, settings
        with pytest.raises(Exception):
            Settings.__pydantic_validator__.validate_assignment(settings.model_copy(), "KELLY_SAMPLE_START_DATE", value)

    def test_evidence_policy_keys_are_not_gui_writable(self):
        from shared import env_io
        for key in ("MODEL_TRADE_STRATEGIES", "KELLY_SAMPLE_START_DATE"):
            assert key in env_io.EXCLUDED_FROM_GUI
            assert key not in env_io.ALLOWED_KEYS
