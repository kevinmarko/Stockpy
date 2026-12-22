"""Tests for execution/start_of_day_equity.py (the daily loss limit's baseline).

The paper pipeline built its RiskContext without a start-of-day equity, so
``PreTradeRiskGate.daily_loss_limit_check`` always passed. This module saves
the first finite equity > 0 of each ET trading session (operator decision,
2026-11); the gate now fails closed for a BUY when it is missing.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from execution import start_of_day_equity as sod
from shared.market_hours import et_session_date

# 2026-11-18 14:45 UTC = 09:45 ET (EST, UTC-5) on Wednesday 2026-11-18.
MORNING = datetime(2026, 11, 18, 14, 45, tzinfo=timezone.utc)
AFTERNOON = datetime(2026, 11, 18, 20, 30, tzinfo=timezone.utc)  # 15:30 ET, same session
# 2026-11-19 03:30 UTC is still 2026-11-18 22:30 ET: the SAME ET date.
LATE_UTC_SAME_ET_DAY = datetime(2026, 11, 19, 3, 30, tzinfo=timezone.utc)
NEXT_DAY = datetime(2026, 11, 19, 14, 45, tzinfo=timezone.utc)


def test_et_session_date_uses_new_york_calendar_date():
    assert et_session_date(MORNING).isoformat() == "2026-11-18"
    assert et_session_date(LATE_UTC_SAME_ET_DAY).isoformat() == "2026-11-18"
    # A naive datetime is read as UTC.
    assert et_session_date(datetime(2026, 11, 19, 3, 30)).isoformat() == "2026-11-18"


def test_first_equity_of_session_is_kept(tmp_path):
    assert sod.get(MORNING, output_dir=tmp_path) is None
    assert sod.record_if_new_session(100_000.0, MORNING, output_dir=tmp_path) == 100_000.0
    # A later, lower reading in the same session does not replace it.
    assert sod.record_if_new_session(97_000.0, AFTERNOON, output_dir=tmp_path) == 100_000.0
    assert sod.get(LATE_UTC_SAME_ET_DAY, output_dir=tmp_path) == 100_000.0
    doc = json.loads((tmp_path / sod.FILENAME).read_text(encoding="utf-8"))
    assert doc["session_date"] == "2026-11-18" and doc["equity"] == 100_000.0


def test_new_session_starts_fresh(tmp_path):
    sod.record_if_new_session(100_000.0, MORNING, output_dir=tmp_path)
    assert sod.get(NEXT_DAY, output_dir=tmp_path) is None  # yesterday's value is not today's
    assert sod.record_if_new_session(98_500.0, NEXT_DAY, output_dir=tmp_path) == 98_500.0
    assert sod.get(NEXT_DAY, output_dir=tmp_path) == 98_500.0


@pytest.mark.parametrize("bad", [None, 0.0, -10.0, float("nan"), float("inf"), "abc"])
def test_unusable_equity_is_never_stored(tmp_path, bad):
    assert sod.record_if_new_session(bad, MORNING, output_dir=tmp_path) is None
    assert not (tmp_path / sod.FILENAME).exists()
    # The first USABLE reading of the session is then the one kept.
    assert sod.record_if_new_session(50_000.0, AFTERNOON, output_dir=tmp_path) == 50_000.0


def test_synthetic_cycle_writes_nothing(tmp_path):
    assert sod.record_if_new_session(100_000.0, MORNING, synthetic=True, output_dir=tmp_path) is None
    assert not (tmp_path / sod.FILENAME).exists()


def test_synthetic_cycle_still_reads_a_real_value(tmp_path):
    sod.record_if_new_session(100_000.0, MORNING, output_dir=tmp_path)
    assert sod.record_if_new_session(1.0, AFTERNOON, synthetic=True, output_dir=tmp_path) == 100_000.0


@pytest.mark.parametrize("content", ["not json", "[]", '{"session_date": "2026-11-18", "equity": -5}',
                                     '{"session_date": "2026-11-18", "equity": "NaN"}'])
def test_corrupt_or_unusable_file_reads_as_missing(tmp_path, content):
    (tmp_path / sod.FILENAME).write_text(content, encoding="utf-8")
    assert sod.get(MORNING, output_dir=tmp_path) is None


def test_write_failure_returns_none_never_raises(tmp_path, monkeypatch):
    import reporting.atomic_write as aw

    def _boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(aw, "atomic_write_json", _boom)
    assert sod.record_if_new_session(100_000.0, MORNING, output_dir=tmp_path) is None


def test_default_location_is_settings_output_dir(monkeypatch, tmp_path):
    from settings import settings

    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path, raising=False)
    sod.record_if_new_session(123_456.0, MORNING)
    assert (tmp_path / sod.FILENAME).exists()
    assert sod.get(MORNING) == 123_456.0


@pytest.mark.parametrize("ledger,shown", [("agent", False), ("main", True), ("lab", True)])
def test_the_agent_ledgers_amount_is_never_logged(tmp_path, caplog, ledger, shown):
    """Study A1 is blinded: an arm's equity must not be readable in the log."""
    caplog.set_level("INFO")
    now = datetime(2027, 1, 4, 15, 0, tzinfo=timezone.utc)
    assert sod.record_if_new_session(24_680.13, now, output_dir=tmp_path, ledger=ledger) == 24_680.13
    sod.record_if_new_session(-24_680.13, now, output_dir=tmp_path / "x", ledger=ledger)
    assert "recorded" in caplog.text and ("24680.13" in caplog.text) is shown
