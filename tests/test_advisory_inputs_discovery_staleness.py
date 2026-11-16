"""Observability guard: build_universe_detailed warns on stale discovery candidates.

The warning must never change which symbols enter the universe.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import pytest

import pipeline.advisory_inputs as ai

_MSG = "discovery candidates"


def _result(generated_at):
    return {
        "generated_at": generated_at,
        "candidates": [{"symbol": "ZZTA"}, {"symbol": "zztb"}],
        "scan_configs": [],
        "reason": None,
    }


def _iso(days_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()


@pytest.fixture()
def _isolated(monkeypatch):
    monkeypatch.setattr(ai, "load_watchlist", lambda *a, **k: [])
    monkeypatch.setattr(ai, "recently_closed_universe_symbols", lambda held: set())
    monkeypatch.setattr(ai, "_open_pipeline_paper_symbols", lambda: set())
    monkeypatch.setattr(ai.settings, "DEFAULT_TICKERS", [])
    monkeypatch.setattr(ai.settings, "SYMBOL_RATING_AUTO_DROP_ENABLED", False)


def _run(monkeypatch, caplog, generated_at):
    monkeypatch.setattr(ai, "discovery", lambda limit=None, **k: _result(generated_at))
    with caplog.at_level(logging.WARNING, logger="InvestYo.main"):
        build = ai.build_universe_detailed(None)
    warns = [r for r in caplog.records if r.levelno == logging.WARNING and _MSG in r.getMessage()]
    return build, warns


def test_fresh_candidates_no_warning(_isolated, monkeypatch, caplog):
    build, warns = _run(monkeypatch, caplog, _iso(1))
    assert warns == []
    assert build.symbols == ["ZZTA", "ZZTB"]


def test_stale_candidates_warn_but_still_merge(_isolated, monkeypatch, caplog):
    build, warns = _run(monkeypatch, caplog, _iso(8))
    assert len(warns) == 1
    assert "days old" in warns[0].getMessage()
    assert "scan_candidates.json" in warns[0].getMessage()
    assert build.symbols == ["ZZTA", "ZZTB"]


@pytest.mark.parametrize("bad", [None, "", "not-a-date"])
def test_missing_or_unparseable_generated_at_warns(_isolated, monkeypatch, caplog, bad):
    build, warns = _run(monkeypatch, caplog, bad)
    assert len(warns) == 1
    assert "generated_at" in warns[0].getMessage()
    assert build.symbols == ["ZZTA", "ZZTB"]


def test_naive_and_z_timestamps_parse(_isolated, monkeypatch, caplog):
    naive_old = (datetime.now(timezone.utc) - timedelta(days=9)).replace(tzinfo=None).isoformat()
    _, warns = _run(monkeypatch, caplog, naive_old)
    assert len(warns) == 1
    caplog.clear()
    z_fresh = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _, warns = _run(monkeypatch, caplog, z_fresh)
    assert warns == []


def test_no_candidates_no_warning(_isolated, monkeypatch, caplog):
    monkeypatch.setattr(
        ai, "discovery",
        lambda limit=None, **k: {"generated_at": None, "candidates": [], "scan_configs": [], "reason": "x"},
    )
    with caplog.at_level(logging.WARNING, logger="InvestYo.main"):
        ai.build_universe_detailed(None)
    assert not [r for r in caplog.records if _MSG in r.getMessage()]


def test_helper_never_raises():
    ai._warn_if_discovery_stale(object())
    ai._warn_if_discovery_stale(12345)
