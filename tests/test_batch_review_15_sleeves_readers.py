"""Batch review 15: readers that pool the main and paper-sleeves ledgers must
degrade per part when the sleeves ledger is unreadable after the switch.

An unreadable source is "unavailable", never a 0 count, and it must not blank
the parts that never touch the sleeves ledger (CONSTRAINT #4 / #6).
"""
from __future__ import annotations

import json
import sqlite3
from datetime import date
from unittest.mock import MagicMock, patch

import pytest

from execution import paper_sleeves_ledger as psl
from pilots import experiments as exp


def _unreadable(*a, **k):
    raise psl.SleevesLedgerUnreadable("paper-sleeves ledger unreadable after the switch: missing")


# ---------------------------------------------------------------------------
# br15-008: strategy report card keeps main's trades
# ---------------------------------------------------------------------------
@patch("pilots.strategy_report_card.ValidationHistoryStore")
@patch("pilots.strategy_report_card.PaperAccountStore")
def test_br15_008_report_card_keeps_main_trades_when_sleeves_unreadable(mock_paper, mock_val, monkeypatch):
    from pilots import strategy_report_card as rc

    mock_val.return_value.get_latest_per_strategy.return_value = {}
    main_trades = [
        {"strategy_id": "main_pipeline", "realized_pnl": 10.0, "realized_pnl_pct": 0.01, "exit_ts": f"2026-01-{d:02d}"}
        for d in range(1, 13)
    ] + [
        {"strategy_id": "module/graham_value", "realized_pnl": 5.0, "realized_pnl_pct": 0.01, "exit_ts": "2026-01-01"}
        for _ in range(3)
    ] + [
        {"strategy_id": "trend-following/TSMOM_ROC_12M_vol10pct", "realized_pnl": 5.0, "realized_pnl_pct": 0.01,
         "exit_ts": "2026-01-01"}
        for _ in range(3)
    ]
    mock_paper.return_value.get_full_closed_trades.return_value = main_trades
    monkeypatch.setattr(psl, "sleeves_reader_store", _unreadable)

    rows = {r["pilot_id"]: r for r in rc.strategy_report_card_rows()}

    mp = rows["main_pipeline"]["actual"]
    assert mp["trade_count"] == 12 and mp["reason"] is None  # main's trades survive
    mod = rows["module/graham_value"]["actual"]
    assert mod["trade_count"] is None and "sleeves ledger unreadable" in mod["reason"]
    pilot = rows["trend-following"]["actual"]  # forward-test sleeves fold into the Pilot
    assert pilot["trade_count"] is None and "sleeves ledger unreadable" in pilot["reason"]


# ---------------------------------------------------------------------------
# br15-009: experiments sleeves block honest after the switch
# ---------------------------------------------------------------------------
def _status(**kw):
    base = {"available": True, "reason": None, "switch_date": "2026-12-07", "switch_date_reached": True,
            "switch_marker": None, "entries_moved": True, "sleeves_ledger": {"created": True, "cash": 1.0},
            "errors": []}
    base.update(kw)
    return base


def test_br15_009_missing_sleeves_db_after_the_switch_is_unavailable():
    blk = exp._sleeves_block(_status(sleeves_ledger={"created": False}), None)
    assert blk["available"] is False and blk["reason"]


def test_br15_009_marker_present_and_errors_is_unavailable():
    blk = exp._sleeves_block(_status(switch_date_reached=False, switch_marker={"switched_at_utc": "x"},
                                     errors=["sleeves database: OperationalError: locked"]), None)
    assert blk["available"] is False and "locked" in blk["reason"]


def test_br15_009_before_the_switch_a_missing_db_is_normal_and_healthy_after_is_available():
    pre = exp._sleeves_block(_status(switch_date_reached=False, entries_moved=False,
                                     sleeves_ledger={"created": False}), None)
    assert pre["available"] is True and pre["reason"] is None
    ok = exp._sleeves_block(_status(), None)
    assert ok["available"] is True and ok["reason"] is None


# ---------------------------------------------------------------------------
# br15-010: paper outcomes + rule-study report degrade per part
# ---------------------------------------------------------------------------
def test_br15_010_paper_outcomes_keeps_main_pipeline_when_sleeves_unreadable(tmp_path, monkeypatch):
    from pilots import paper_outcomes as po
    from tests.test_paper_outcomes import _make_db, _trade, _url

    path = tmp_path / "paper.db"
    con = _make_db(path)
    for i in range(6):
        _trade(con, "main_pipeline", 0.01 * (i + 1), day=i)
        _trade(con, "module/graham_value", 0.02, day=i)
    con.commit()
    con.close()
    monkeypatch.setattr(po, "_is_main_default", lambda u: True)
    monkeypatch.setattr(psl, "sleeves_reader_url", _unreadable)

    out = po.compute_paper_outcomes(db_url=_url(path), include_kelly_pace=False)

    assert "error" not in out
    by = {s["strategy_id"]: s for s in out["strategies"]}
    assert by["main_pipeline"]["n_closed"] == 6 and by["main_pipeline"]["win_rate"] == 1.0
    assert by["module/graham_value"]["n_closed"] is None
    assert "sleeves ledger unreadable" in by["module/graham_value"]["reason"]
    assert "sleeves ledger unreadable" in out["sleeves_unavailable"]
    json.dumps(out, allow_nan=False)


def test_br15_010_rule_study_report_blames_sleeves_not_main_pipeline(monkeypatch, capsys, tmp_path):
    from data import rule_shadow_store as rss
    from scripts import rule_study_report as rpt

    rss.RuleShadowStore()._ensure_table()

    def closed(ids):
        if any(i != "main_pipeline" for i in ids):
            raise psl.SleevesLedgerUnreadable("paper-sleeves ledger unreadable after the switch: missing")
        return []

    monkeypatch.setattr(rpt, "_load_closed_trades", closed)
    # main() reads the wall clock: past a hard stop it freezes a read under the run-wide
    # OUTPUT_DIR, and a frozen study opens no more shadow legs in later tests.
    monkeypatch.setattr(rpt, "_today_et", lambda: date(2026, 12, 30))
    monkeypatch.setattr("settings.settings.OUTPUT_DIR", str(tmp_path / "output"))
    rpt.main(["--json"])
    reports = json.loads(capsys.readouterr().out)
    assert reports
    for r in reports:
        assert r.get("data_unavailable") != "real main_pipeline closes unreadable", r.get("study_id")
    non_entry = [r for r in reports if r.get("kind") != "entry"]
    assert non_entry and all(not r.get("data_unavailable") or "main_pipeline" not in r["data_unavailable"]
                             for r in non_entry)
    entry = [r for r in reports if r.get("kind") == "entry"]
    assert entry and "sleeves" in json.dumps(entry[0]["sleeves"]).lower()
