"""Batch review 16 minor fixes: sleeves-ledger readers.

A. ``is_main_database`` logs why it said "not main" when it could not tell.
B. Readers decide "main database" through the helper, not a string compare.
D. The experiments sleeves block names the real failure.
E. Withheld sleeve rows carry no partial counts.
"""
from __future__ import annotations

import logging
from datetime import datetime

from data.paper_account_store import PaperAccountStore
from execution import paper_sleeves_ledger as psl
from pilots import experiments as exp


def _variant_of_main_url() -> str:
    """The main ledger's URL spelled differently (same file via ``/./``)."""
    PaperAccountStore()  # create the schema
    main = psl.main_paper_database_url()
    head, tail = main.rsplit("/", 1)
    variant = f"{head}/./{tail}"
    assert variant != main
    return variant


def test_br16_a_is_main_database_warns_when_it_cannot_tell(monkeypatch, caplog):
    def boom():
        raise RuntimeError("resolver exploded")

    monkeypatch.setattr(psl, "main_paper_database_url", boom)
    with caplog.at_level(logging.WARNING, logger=psl.logger.name):
        assert psl.is_main_database("sqlite:////x/other.db") is False  # value unchanged (br017)
    assert any("resolver exploded" in r.getMessage() and "RuntimeError" in r.getMessage()
               for r in caplog.records if r.levelno >= logging.WARNING)


def test_br16_a_clear_other_database_does_not_warn(caplog):
    with caplog.at_level(logging.WARNING, logger=psl.logger.name):
        assert psl.is_main_database("sqlite:////nonexistent/other_paper.db") is False
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_br16_b_sleeve_ic_crosscheck_pools_for_an_equivalent_main_url(monkeypatch):
    from signals import sleeve_ic_crosscheck as ic

    variant = _variant_of_main_url()
    monkeypatch.setattr(ic, "_read_sleeve_trades", lambda *a, **k: [])
    asked = []
    monkeypatch.setattr(psl, "sleeves_reader_url", lambda **k: asked.append(1))
    ic._read_sleeve_trades_pooled(object(), datetime(2026, 1, 1), datetime(2026, 2, 1), variant)
    assert asked, "an equivalent spelling of the main URL must read the sleeves ledger too"
    asked.clear()
    ic._read_sleeve_trades_pooled(object(), datetime(2026, 1, 1), datetime(2026, 2, 1),
                                  "sqlite:////nonexistent/other_paper.db")
    assert not asked, "another database still never reads the production sleeves ledger"


def test_br16_b_experiment_detail_pools_for_an_equivalent_main_url(monkeypatch):
    variant = _variant_of_main_url()
    calls = []
    real = psl.sleeves_reader_store

    def spy(*a, **k):
        calls.append(1)
        return real(*a, **k)

    monkeypatch.setattr(psl, "sleeves_reader_store", spy)
    exp.compute_experiment_detail("module/graham_value", db_url=variant)
    assert calls, "an equivalent spelling of the main URL must pool the sleeves ledger"


def _status(**kw):
    base = {"available": True, "reason": None, "switch_date": "2026-12-07", "switch_date_reached": True,
            "switch_marker": None, "entries_moved": True, "sleeves_ledger": {"created": True, "cash": 1.0},
            "errors": []}
    base.update(kw)
    return base


def test_br16_d_failed_sleeves_read_shows_the_real_error_not_not_created():
    blk = exp._sleeves_block(_status(sleeves_ledger=None,
                                     errors=["sleeves database: OperationalError: disk I/O error"]), None)
    assert blk["available"] is False
    assert "unreadable" in blk["reason"] and "disk I/O error" in blk["reason"]
    assert "not created" not in blk["reason"]


def test_br16_d_main_database_error_is_not_called_a_sleeves_fault():
    blk = exp._sleeves_block(_status(errors=["main database: OperationalError: locked"]), None)
    assert blk["available"] is False
    assert "locked" in blk["reason"] and "sleeves ledger unreadable" not in blk["reason"]


def test_br16_e_withheld_sleeve_rows_carry_no_partial_counts():
    from pilots.paper_outcomes import _withhold_sleeve_rows

    out = {
        "strategies": [
            {"strategy_id": "main_pipeline", "family": "main_pipeline", "n_closed": 31, "ledgers": ["main"],
             "n_open_main": 2},
            {"strategy_id": "module/x", "family": "module_sleeve", "n_closed": 7, "n_open": 1, "ledgers": ["main"],
             "n_open_main": 1, "n_closed_total": 9, "n_withheld": 2, "basis": "seen_before_m1",
             "as_of_cutoff": "2026-11-27"},
        ],
        "modules": [{"module": "x", "sleeve": {"strategy_id": "module/x", "n_closed": 7, "win_rate": .5,
                                                "expectancy_pct": .1, "excess_vs_control_pct": .0,
                                                "n_closed_total": 9, "n_withheld": 2, "basis": "seen_before_m1",
                                                "as_of_cutoff": "2026-11-27", "control_n_withheld": 1}}],
        "forward_tests": [],
    }
    _withhold_sleeve_rows(out, "why")
    mp, mod = out["strategies"]
    assert mp["n_closed"] == 31 and mp["ledgers"] == ["main"] and mp["n_open_main"] == 2  # untouched
    for k in ("n_closed", "n_open", "n_closed_total", "n_withheld", "basis", "as_of_cutoff", "ledgers",
              "n_open_main"):
        assert mod[k] is None, k
    sl = out["modules"][0]["sleeve"]
    for k in ("n_closed", "n_closed_total", "n_withheld", "basis", "as_of_cutoff", "control_n_withheld"):
        assert sl[k] is None, k
    assert sl["reason"] == "why"
