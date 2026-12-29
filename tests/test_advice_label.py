"""What a call is called on screen, and that nothing that decides ever reads it."""
from __future__ import annotations

import math
from types import SimpleNamespace

import pytest

from shared.advice_label import (
    EVIDENCE_NO_EDGE,
    EVIDENCE_PROVEN,
    EVIDENCE_UNMEASURED,
    HEADLINE_NO_SIZE,
    HEADLINE_NOT_PROVEN,
    advice_headline,
    classify_edge,
    evidence_note,
    is_watch_only,
)


@pytest.mark.parametrize("lower_bound, status", [
    (0.02, EVIDENCE_PROVEN),
    (0.0, EVIDENCE_NO_EDGE),
    (-0.01, EVIDENCE_NO_EDGE),
    (float("nan"), EVIDENCE_UNMEASURED),
    (float("inf"), EVIDENCE_UNMEASURED),
    (None, EVIDENCE_UNMEASURED),
    ("x", EVIDENCE_UNMEASURED),
])
def test_edge_is_proven_only_when_its_lower_bound_is_above_zero(lower_bound, status):
    assert classify_edge(lower_bound) == status


@pytest.mark.parametrize("action, evidence, size, headline", [
    ("BUY", EVIDENCE_PROVEN, 0.03, "BUY"),
    ("STRONG BUY", EVIDENCE_PROVEN, 0.03, "STRONG BUY"),
    ("BUY", EVIDENCE_NO_EDGE, 0.0, HEADLINE_NOT_PROVEN),
    ("STRONG BUY", EVIDENCE_NO_EDGE, None, HEADLINE_NOT_PROVEN),
    ("BUY", EVIDENCE_UNMEASURED, 0.01, HEADLINE_NOT_PROVEN),
    ("BUY", EVIDENCE_PROVEN, 0.0, HEADLINE_NO_SIZE),
    ("BUY", EVIDENCE_PROVEN, None, "BUY"),          # size not known here: not claimed to be 0
    ("BUY", EVIDENCE_PROVEN, float("nan"), "BUY"),
    ("BUY", None, 0.0, "BUY"),                      # a snapshot from before the evidence existed
    ("SELL", EVIDENCE_NO_EDGE, 0.0, "SELL"),        # never softened: it lowers risk
    ("HOLD", EVIDENCE_UNMEASURED, 0.0, "HOLD"),
    ("", EVIDENCE_NO_EDGE, 0.0, ""),
])
def test_headline(action, evidence, size, headline):
    assert advice_headline(action, evidence, size) == headline
    assert is_watch_only(headline) == headline.startswith("Watch only")


def test_note_says_which_kind_of_not_proven():
    assert evidence_note(EVIDENCE_UNMEASURED, 12, 30) == "Not enough finished paper trades to tell: 12 of the 30 needed."
    assert "41 paper trades don't show an edge" in evidence_note(EVIDENCE_NO_EDGE, 41, 30)
    assert "unknown" in evidence_note(EVIDENCE_UNMEASURED)
    assert evidence_note(None) == ""


# ── engine.advisory ──────────────────────────────────────────────────────────

class _Store:
    """Closed-trades stand-in; the edge itself is patched."""


@pytest.mark.parametrize("edge, status, words", [
    ((0.02, 40, 40, "aggregate"), EVIDENCE_PROVEN, "show an edge"),
    ((0.0, 40, 40, "aggregate"), EVIDENCE_NO_EDGE, "don't show an edge"),
    ((math.nan, 12, 12, "few"), EVIDENCE_UNMEASURED, "12 of the 30 needed"),
])
def test_evidence_comes_from_the_number_that_sizes_the_buy(monkeypatch, edge, status, words):
    from engine import advisory

    monkeypatch.setattr(advisory, "_aggregate_edge", lambda store: edge)
    got, note = advisory._advice_evidence(advisory._read_edge(_Store()))
    assert got == status
    assert words in note


def test_an_unreadable_ledger_is_not_proof(monkeypatch):
    from engine import advisory

    def boom(store):
        raise RuntimeError("ledger down")

    monkeypatch.setattr(advisory, "_aggregate_edge", boom)
    assert advisory._advice_evidence(advisory._read_edge(_Store()))[0] == EVIDENCE_UNMEASURED


@pytest.mark.repo_guard
def test_no_deciding_module_reads_the_headline():
    """Orders, sizing, the paper pipeline and the studies read ``action`` only."""
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    readers = [
        p for d in ("execution", "sizing", "signals", "pilots", "rating")
        for p in (root / d).rglob("*.py")
        if any(w in p.read_text(encoding="utf-8") for w in ("advisory_headline", "evidence_status"))
    ]
    assert {p.relative_to(root).as_posix() for p in readers} == {"pilots/symbols.py"}


# ── Alerts ───────────────────────────────────────────────────────────────────

def _rec(symbol="AAPL", action="BUY", headline="BUY", conviction=0.9, note="Because."):
    return SimpleNamespace(symbol=symbol, action=action, headline=headline, evidence_note=note,
                           conviction=conviction, suggested_position_pct=0.0, rationale="r")


def test_high_conviction_push_waits_for_a_real_buy():
    from watch_engine import WatchRule, evaluate_watch_rules

    rules = [WatchRule(symbol="AAPL", alert_on="conviction_above", threshold=0.8)]
    alerts, state = evaluate_watch_rules(rules, [_rec(headline=HEADLINE_NOT_PROVEN)], {})
    assert alerts == []
    alerts, state = evaluate_watch_rules(rules, [_rec(headline="BUY")], state)
    assert len(alerts) == 1  # the day it is proven, it fires, once
    alerts, _ = evaluate_watch_rules(rules, [_rec(headline="BUY")], state)
    assert alerts == []


def test_action_change_alert_says_not_proven_and_why_but_state_keeps_the_action():
    from watch_engine import WatchRule, evaluate_watch_rules

    rules = [WatchRule(symbol="AAPL", alert_on="action_change")]
    _, state = evaluate_watch_rules(rules, [_rec(action="HOLD", headline="HOLD")], {})
    alerts, state = evaluate_watch_rules(rules, [_rec(headline=HEADLINE_NOT_PROVEN)], state)
    assert len(alerts) == 1
    text = f"{alerts[0].title}\n{alerts[0].message}"
    assert HEADLINE_NOT_PROVEN in text and "Why: Because." in text and "→ BUY" not in text
    # Becoming proven is not an action change: the engine said BUY both times.
    alerts, _ = evaluate_watch_rules(rules, [_rec(headline="BUY")], state)
    assert alerts == []


def test_run_summary_counts_watch_only_buys_and_leaves_them_out_of_the_top_picks():
    import alerting

    run = SimpleNamespace(recommendations=[
        _rec("AAA", headline=HEADLINE_NOT_PROVEN, conviction=0.95),
        _rec("BBB", headline="BUY", conviction=0.4),
        _rec("CCC", action="SELL", headline="SELL", conviction=0.5),
    ], errors=[], started_at=None, duration_seconds=1.0)
    text = alerting.summarize_run(run)
    assert "BUY=2" in text and "1 of the BUYs" in text
    assert "AAA" not in text and "BBB" in text and "CCC" in text


# ── Web payloads ─────────────────────────────────────────────────────────────

def _snapshot(**signal):
    base = {"symbol": "AAPL", "action": "STRONG BUY", "advisory_action": "BUY", "advisory_conviction": 0.9,
            "advisory_headline": HEADLINE_NOT_PROVEN, "advisory_evidence_status": EVIDENCE_NO_EDGE,
            "advisory_evidence_note": "Because."}
    return {"timestamp": "2027-01-04T15:00:00+00:00", "signals": [{**base, **signal}]}


def test_payloads_carry_the_headline_beside_the_unchanged_action():
    from pilots.symbols import compare_symbols, list_recommendations, list_universe, symbol_detail

    snap = _snapshot()
    pick = list_recommendations(snap)[0]
    assert (pick["action"], pick["headline"], pick["evidence_note"]) == ("BUY", HEADLINE_NOT_PROVEN, "Because.")
    assert list_universe(snap) == [{"symbol": "AAPL", "action": "BUY", "headline": HEADLINE_NOT_PROVEN}]
    detail = symbol_detail(snap, "AAPL", pilots=[])
    assert detail["advisory"]["action"] == "BUY" and detail["advisory"]["headline"] == HEADLINE_NOT_PROVEN
    # The header badge shows the raw signal, so it gets the same rule.
    assert detail["identity"]["action"] == "STRONG BUY" and detail["identity"]["headline"] == HEADLINE_NOT_PROVEN
    row = compare_symbols(snap, ["AAPL"])["symbols"][0]
    assert row["action"] == "BUY" and row["headline"] == HEADLINE_NOT_PROVEN


def test_an_older_snapshot_has_no_headline_and_reads_as_before():
    from pilots.symbols import list_recommendations

    snap = _snapshot(advisory_headline=None, advisory_evidence_status=None, advisory_evidence_note=None)
    pick = list_recommendations(snap)[0]
    assert pick["action"] == "BUY" and pick["headline"] is None
