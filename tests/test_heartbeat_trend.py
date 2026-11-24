"""Tests for the new observability helpers added in gui/observability_telemetry.py.

Covers:
- HeartbeatSample + HeartbeatTrendStore ring buffer semantics.
- extract_symbol_from_message() pattern matching + false-positive avoidance.
- classify_log_entry() systemic / symbol_specific / unknown classification.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone

import pytest

from shared.observability_telemetry import (
    HeartbeatSample,
    HeartbeatTrendStore,
    LogEntry,
    classify_log_entry,
    extract_symbol_from_message,
)


# ===========================================================================
# HeartbeatSample & HeartbeatTrendStore
# ===========================================================================

class TestHeartbeatSample:
    def test_frozen(self) -> None:
        s = HeartbeatSample(sampled_at=datetime.now(timezone.utc), age_seconds=42.0)
        with pytest.raises((AttributeError, TypeError)):
            s.age_seconds = 99.0  # type: ignore[misc]

    def test_nan_age_preserved(self) -> None:
        s = HeartbeatSample(sampled_at=datetime.now(timezone.utc), age_seconds=math.nan)
        assert math.isnan(s.age_seconds)


class TestHeartbeatTrendStore:
    def test_empty_on_construction(self) -> None:
        store = HeartbeatTrendStore(max_samples=10)
        assert len(store) == 0
        assert store.samples() == []

    def test_record_appends(self) -> None:
        store = HeartbeatTrendStore(max_samples=10)
        store.record(5.0)
        assert len(store) == 1
        assert store.samples()[0].age_seconds == 5.0

    def test_ring_buffer_roll_off(self) -> None:
        store = HeartbeatTrendStore(max_samples=3)
        for i in range(5):
            store.record(float(i))
        assert len(store) == 3
        ages = [s.age_seconds for s in store.samples()]
        assert ages == [2.0, 3.0, 4.0]  # oldest three dropped

    def test_clear_empties_buffer(self) -> None:
        store = HeartbeatTrendStore(max_samples=5)
        store.record(10.0)
        store.record(20.0)
        store.clear()
        assert len(store) == 0

    def test_invalid_capacity_raises(self) -> None:
        with pytest.raises(ValueError):
            HeartbeatTrendStore(max_samples=0)

    def test_nan_sample_preserved(self) -> None:
        store = HeartbeatTrendStore(max_samples=5)
        store.record(math.nan)
        assert math.isnan(store.samples()[0].age_seconds)

    def test_samples_returns_copy(self) -> None:
        store = HeartbeatTrendStore(max_samples=5)
        store.record(1.0)
        s1 = store.samples()
        s1.clear()
        assert len(store) == 1  # original unaffected

    def test_to_dataframe_empty(self) -> None:
        import pandas as pd
        store = HeartbeatTrendStore()
        df = store.to_dataframe()
        assert isinstance(df, pd.DataFrame)
        assert df.empty

    def test_to_dataframe_shape(self) -> None:
        import pandas as pd
        store = HeartbeatTrendStore()
        store.record(10.0)
        store.record(20.0)
        df = store.to_dataframe()
        assert isinstance(df, pd.DataFrame)
        assert "age_seconds" in df.columns
        assert len(df) == 2
        assert list(df["age_seconds"]) == [10.0, 20.0]

    def test_to_dataframe_index_is_datetime(self) -> None:
        import pandas as pd
        store = HeartbeatTrendStore()
        store.record(5.0)
        df = store.to_dataframe()
        assert pd.api.types.is_datetime64_any_dtype(df.index)


# ===========================================================================
# extract_symbol_from_message
# ===========================================================================

class TestExtractSymbol:
    """Each pattern is its own case with the same message and expected symbol it
    always had (previously 8 near-identical ``test_*_pattern`` functions plus 4
    ``is None`` ones): test_dead_lettered_pattern, test_for_ticker_pattern,
    test_for_symbol_pattern, test_prefix_colon_pattern, test_symbol_kwarg_pattern,
    test_ticker_kwarg_pattern, test_bracketed_pattern, test_five_char_ticker;
    test_no_match_returns_none, test_single_letter_excluded,
    test_common_false_positive_excluded, test_returns_none_on_empty_string."""

    @pytest.mark.parametrize(
        "message, expected",
        [
            pytest.param("Dead-lettered HKIT at stage=strategy", "HKIT", id="dead_lettered_pattern"),
            pytest.param("No expirations returned for AAPL", "AAPL", id="for_ticker_pattern"),
            pytest.param("Probe failed for symbol MSFT", "MSFT", id="for_symbol_pattern"),
            pytest.param("TSLA: ZeroDivisionError in strategy", "TSLA", id="prefix_colon_pattern"),
            pytest.param("calculate_edge_ratio failed symbol=NVDA", "NVDA", id="symbol_kwarg_pattern"),
            pytest.param("Error at ticker=GOOG stage=strategy", "GOOG", id="ticker_kwarg_pattern"),
            pytest.param("[AMZN] price fetch error", "AMZN", id="bracketed_pattern"),
            pytest.param("Dead-lettered GOOGL at stage=results", "GOOGL", id="five_char_ticker"),
        ],
    )
    def test_extracts_symbol(self, message: str, expected: str) -> None:
        assert extract_symbol_from_message(message) == expected

    @pytest.mark.parametrize(
        "message",
        [
            pytest.param("Platform execution pipeline crashed", id="no_match_returns_none"),
            # "A" alone should not match as a ticker (too likely to be a regular word)
            pytest.param("for A at stage=strategy", id="single_letter_excluded"),
            # "OR", "IN", etc. are on the exclusion list
            pytest.param("crashed in OR mode", id="common_false_positive_excluded"),
            pytest.param("", id="returns_none_on_empty_string"),
        ],
    )
    def test_extracts_no_symbol(self, message: str) -> None:
        assert extract_symbol_from_message(message) is None


# ===========================================================================
# classify_log_entry
# ===========================================================================

def _make_entry(level: str, name: str, msg: str) -> LogEntry:
    from datetime import datetime, timezone
    return LogEntry(
        timestamp=datetime.now(timezone.utc),
        level=level,
        logger_name=name,
        message=msg,
        raw=f"2026-06-26 10:00:00  {level:<8}  {name} — {msg}",
    )


def _unparsed(raw: str = "Traceback (most recent call last):") -> LogEntry:
    return LogEntry(timestamp=None, level="", logger_name="", message=raw, raw=raw)


class TestClassifyLogEntry:
    """Same-shape cases (a level/logger/message triple -> one class) are one
    parametrized test; the ids keep the old names greppable:
    test_systemic_pipeline_keyword, test_systemic_crash_keyword,
    test_systemic_fred_keyword, test_symbol_specific,
    test_symbol_specific_for_pattern, test_info_entry_classified,
    test_database_keyword_systemic."""

    @pytest.mark.parametrize(
        "level, logger_name, message, expected",
        [
            pytest.param("CRITICAL", "main_orchestrator",
                         "Platform execution pipeline crashed: float division by zero",
                         "systemic", id="systemic_pipeline_keyword"),
            pytest.param("ERROR", "main_orchestrator", "Platform crashed unexpectedly",
                         "systemic", id="systemic_crash_keyword"),
            pytest.param("ERROR", "macro_engine", "FRED API unavailable",
                         "systemic", id="systemic_fred_keyword"),
            pytest.param("ERROR", "main_orchestrator",
                         "Dead-lettered HKIT at stage=strategy: ZeroDivisionError",
                         "symbol_specific", id="symbol_specific"),
            pytest.param("WARNING", "data.market_data", "No expirations returned for AAPL",
                         "symbol_specific", id="symbol_specific_for_pattern"),
            # "schema" is a systemic keyword
            pytest.param("INFO", "data_engine", "Schema validation passed",
                         "systemic", id="info_entry_classified"),
            pytest.param("ERROR", "database_setup", "database schema migration failed",
                         "systemic", id="database_keyword_systemic"),
        ],
    )
    def test_classifies_parsed_entry(self, level: str, logger_name: str, message: str, expected: str) -> None:
        e = _make_entry(level, logger_name, message)
        assert classify_log_entry(e) == expected

    def test_unknown_for_generic_warning(self) -> None:
        e = _make_entry("WARNING", "some_module", "Retry limit reached")
        result = classify_log_entry(e)
        # Should not be systemic or symbol_specific — unknown or symbol_specific is ok
        assert result in ("unknown", "symbol_specific")

    def test_unparsed_entry_is_unknown(self) -> None:
        e = _unparsed("  File \"strategy_engine.py\", line 42, in evaluate_security")
        assert classify_log_entry(e) == "unknown"
