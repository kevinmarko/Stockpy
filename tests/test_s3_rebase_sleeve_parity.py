"""tests/test_s3_rebase_sleeve_parity.py

S3 amendment 8 (the no-caps re-base): the rule-arm sleeves
(``execution/rule_arm_sleeves.py``) against the REAL re-based registry, with
candidates, so the sleeves are held to the shadow's planner
(``execution/entry_rule_arms.py``):

* a capped sleeve (B sector cap 2, G daily cap 3) enters the same names in
  the same (live Kelly) order as its shadow arm: the one-arm re-plan carries
  the real control's (uncapped) profile;
* state from before the study's start instant is no arm's state, as in the
  shadow's ``arm_states_from_legs`` / ``_pre_study_open_symbols``: old voided
  positions (sold, or held for no row) do not use B's sector cap, today's
  pre-cutoff BUYs (the sleeve's and main_pipeline's) do not use G's daily
  cap, an earlier arm's stop-out does not cool a name; an earlier arm's P&L
  is not the arm's equity; a still-held old position is never averaged into;
* the capacity log is read off the event loop and only from the sessions the
  open control legs come from;
* a voided position's void reason is computed once;
* a filled BUY records its sizing cash (``key_indicators_json["sleeve_cash"]``);
* the sleeves' stop cooldown window is the shadow's, on the live settings.
"""
from __future__ import annotations

import json
import threading
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import execution.entry_rule_arms as era
import execution.rule_arm_sleeves as ras
import execution.rule_studies as rs
from settings import settings
from tests.test_rule_arm_sleeves import (  # noqa: F401 -- fixtures
    CASH, _FakeBroker, _at, _closed, _freeze_store_clock, _held, _row, _run, _sleeve, paper_env, sid,
    wall,
)

REAL_S3 = rs.get_study("s3_entry_rules")
#: A fixed re-base instant (13:00 ET on the start date), independent of the
#: placeholder ``S3_REBASE_CUTOFF_UTC``.
RUN_CUT = datetime(2026, 11, 25, 18, 0, tzinfo=timezone.utc)
RUN_S3 = replace(REAL_S3, rebased_at=RUN_CUT)
NOW = RUN_CUT + timedelta(minutes=30)          # 13:30 ET, regular hours
DECIDED = NOW - timedelta(minutes=2)
PRE = RUN_CUT - timedelta(minutes=30)          # today, before the instant
POST = RUN_CUT + timedelta(minutes=5)          # today, after it


def _register(monkeypatch, study=RUN_S3, *, cooldown_days=0):
    monkeypatch.setattr(rs, "RULE_STUDIES", tuple(
        study if s.study_id == study.study_id else s for s in rs.RULE_STUDIES))
    monkeypatch.setattr(settings, "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR", 0, raising=False)
    monkeypatch.setattr(settings, "PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS", cooldown_days, raising=False)
    monkeypatch.setattr(settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", 2.5, raising=False)
    assert rs.pause_reason(study) is None


def _cand(sym, kelly, sector="Tech", price=10.0):
    return {"symbol": sym, "outcome": "taken", "reason": "submitted", "sector": None,
            "decision_price": price, "fill_price": price, "effective_weight": 0.02,
            "kelly_target": kelly, "regime_multiplier": 0.6, "hmm_risk_on_probability": 0.6,
            "roc_20": 0.01, "rule_runup": "off", "rule_earnings": "off", "rule_cooldown": "off",
            "rule_caps": "off", "rule_regime": "pass", "_sector": sector}


def _strip(cands):
    return [{k: v for k, v in c.items() if k != "_sector"} for c in cands]


def _rows(cands, extra=()):
    out = {c["symbol"]: _row(c["symbol"], c["decision_price"], sector=c["_sector"], signal="BUY")
           for c in cands}
    for sym, px, sec in extra:
        out[sym] = _row(sym, px, sector=sec, signal="HOLD")
    return out


def _payload(cands, *, open_at_start=()):
    return {"cycle_id": DECIDED.isoformat(), "decided_at": DECIDED, "candidates": _strip(cands),
            "kill_switch_active": False,
            "open_at_start": [{"symbol": s, "entry_ts": ts.isoformat()} for s, ts in open_at_start]}


def _buys(broker, arm):
    return [i.symbol for i in broker.submitted
            if i.strategy_id == sid(arm) and i.side.value == "buy"]


def _fill(monkeypatch, broker, when, strat, sym, px, side="buy", **kw):
    _freeze_store_clock(monkeypatch, when)
    assert broker.store.apply_fill(client_order_id=f"seed-{strat}-{sym}-{side}-{when:%H%M%S}", symbol=sym,
                                   side=side, qty=1.0, fill_price=px, strategy_id=strat, **kw)


def _go(monkeypatch, wall, broker, cands, rows, *, open_at_start=(), **kw):
    _freeze_store_clock(monkeypatch, NOW)
    _at(monkeypatch, wall, NOW)
    return _run(broker, rows=rows, now=NOW, payload=_payload(cands, open_at_start=open_at_start), **kw)


# The reviewer's case: four Tech candidates in dashboard order.
REVIEW = [_cand("LOW", 0.01), _cand("HIGH", 0.05), _cand("MID", 0.03), _cand("LOW2", 0.005)]


# ---------------------------------------------------------------------------
# 1. Kelly cap order in the sleeves
# ---------------------------------------------------------------------------

def _plan(study, cands, rows):
    states = {a: era.ArmState(frozenset(), 0) for a in study.arm_ids}
    return era.plan_entry_arm_legs(study, _strip(cands), states, decided_at=DECIDED, rows_by_symbol=rows,
                                   max_position_weight=0.10, kill_switch_active=False)


def test_one_arm_study_plans_exactly_as_the_full_study():
    rows = _rows(REVIEW)
    full = _plan(RUN_S3, REVIEW, rows)
    assert full.entered("B") == ["HIGH", "MID"]
    assert full.entered("G") == ["HIGH", "MID", "LOW"]
    for arm in RUN_S3.arm_ids:
        one = ras._one_arm_study(RUN_S3, arm)
        assert one.control_arm == "A" and one.entry_profiles["A"] == RUN_S3.entry_profiles["A"]
        assert _plan(one, REVIEW, rows).entered(arm) == full.entered(arm), arm


def test_sleeves_b_and_g_enter_the_shadows_names_in_its_order(paper_env, monkeypatch, wall):
    _register(monkeypatch)
    rows = _rows(REVIEW)
    shadow = _plan(RUN_S3, REVIEW, rows)
    broker = _FakeBroker({c["symbol"]: c["decision_price"] for c in REVIEW})
    report = _go(monkeypatch, wall, broker, REVIEW, rows)
    assert report.ran, report.reason
    for arm in ("A", "B", "G"):
        assert _buys(broker, arm) == shadow.entered(arm), arm
    assert _buys(broker, "B") == ["HIGH", "MID"]
    assert _buys(broker, "G") == ["HIGH", "MID", "LOW"]
    assert _buys(broker, "A") == ["LOW", "HIGH", "MID", "LOW2"]  # uncapped: live's own order


def test_cap_order_tiebreak_is_the_neutral_daily_hash():
    from execution.paper_entry_rules import neutral_tiebreak

    cands = _strip([_cand(s, 0.02) for s in ("ZZZ", "AAA", "MMM", "QQQ", "BBB")])
    got = [c["symbol"] for c in era._cap_order(cands, DECIDED)]
    assert got == sorted((c["symbol"] for c in cands), key=lambda s: (neutral_tiebreak(s, DECIDED), s))


def test_cap_order_is_not_computed_when_no_arm_has_a_budget(monkeypatch):
    def _boom(*a, **k):
        raise AssertionError("sorted without a capped arm")

    monkeypatch.setattr(era, "_cap_order", _boom)
    one = ras._one_arm_study(RUN_S3, "C")  # run-up cap only: no budget
    plan = _plan(one, REVIEW, _rows(REVIEW))
    assert plan.error is None and plan.entered("C") == ["LOW", "HIGH", "MID", "LOW2"]


# ---------------------------------------------------------------------------
# 2. State from before the study start is no arm's state
# ---------------------------------------------------------------------------

CANDS = [
    _cand("NEW1", 0.05), _cand("NEW2", 0.04), _cand("NEW3", 0.03),
    _cand("STOPPED", 0.02, sector="Utilities"),
    _cand("OLD2", 0.015, sector="Health"),
    _cand("POSTSTOP", 0.01, sector="Financials"),
]
MAIN_TS = PRE - timedelta(minutes=20)


def _seed_pre_cutoff_state(monkeypatch, broker):
    # Sleeve B (old arm): two Tech positions from before the instant. OLD1
    # has a row (void-sold this cycle); OLD2 has none (held, retried).
    _fill(monkeypatch, broker, PRE, sid("B"), "OLD1", 10.0)
    _fill(monkeypatch, broker, PRE, sid("B"), "OLD2", 10.0)
    # B: STOPPED entered and stopped out before the instant (an old arm's
    # stop); POSTSTOP entered and stopped after it (the new arm's own stop).
    _fill(monkeypatch, broker, PRE - timedelta(minutes=10), sid("B"), "STOPPED", 10.0)
    _fill(monkeypatch, broker, PRE, sid("B"), "STOPPED", 10.0, side="sell", close_reason="stop_atr")
    _fill(monkeypatch, broker, POST, sid("B"), "POSTSTOP", 10.0)
    _fill(monkeypatch, broker, POST + timedelta(minutes=5), sid("B"), "POSTSTOP", 10.0, side="sell",
          close_reason="stop_atr")
    # Sleeve G (old arm): three BUYs today before the instant, still held.
    for sym in ("G1", "G2", "G3"):
        _fill(monkeypatch, broker, PRE, sid("G"), sym, 10.0)
    # main_pipeline: two Energy BUYs today before the instant, still held.
    for sym in ("M1", "M2"):
        _fill(monkeypatch, broker, MAIN_TS, "main_pipeline", sym, 10.0)


def _old_rows(px, *, with_old2):
    extra = [("OLD1", px["OLD1"], "Tech"), ("G1", px["G1"], "Tech"), ("G2", px["G2"], "Tech"),
             ("G3", px["G3"], "Tech"), ("M1", 10.0, "Energy"), ("M2", 10.0, "Energy")]
    if with_old2:
        extra.append(("OLD2", px["OLD2"], "Tech"))
    rows = _rows([c for c in CANDS if c["symbol"] != "OLD2"], extra=extra)
    if with_old2:
        rows["OLD2"] = _row("OLD2", px["OLD2"], sector="Tech", signal="HOLD")
    return rows


def test_pre_cutoff_state_uses_no_cap_slot_and_no_cooldown(paper_env, monkeypatch, wall):
    _register(monkeypatch, cooldown_days=5)
    px = {c["symbol"]: 10.0 for c in CANDS}
    # The old arm's positions were bought at 10 and are marked at 8.
    px.update({"OLD1": 8.0, "OLD2": 8.0, "G1": 8.0, "G2": 8.0, "G3": 8.0, "M1": 10.0, "M2": 10.0})
    broker = _FakeBroker(px)
    _seed_pre_cutoff_state(monkeypatch, broker)
    rows = _old_rows(px, with_old2=False)
    report = _go(monkeypatch, wall, broker, CANDS, rows,
                 open_at_start=[("M1", MAIN_TS), ("M2", MAIN_TS)])
    assert report.ran, report.reason
    b, g = _sleeve(report, "B"), _sleeve(report, "G")

    # The old positions are voided (OLD2 has no row: held, retried).
    assert _closed(broker, sid("B"))["OLD1"]["close_reason"] == "voided_rebase"
    assert "OLD2" in _held(broker)[sid("B")]
    assert {e["symbol"] for e in g["exits"]} == {"G1", "G2", "G3"}

    # B (sector cap 2): the two old Tech positions do not use its Tech slots;
    # the old arm's stop does not cool STOPPED; the new arm's own stop still
    # cools POSTSTOP; OLD2 (still held from before the instant) is never
    # averaged into.
    assert _buys(broker, "B") == ["NEW1", "NEW2", "STOPPED"]
    assert b["skips"].get("sector_cap") == 1
    assert b["skips"].get("stop_reentry_cooldown") == 1
    assert b["skips"].get(ras.SKIP_PRE_START_HELD) == 1
    # G (daily cap 3): its own three pre-cutoff BUYs and main_pipeline's two
    # pre-cutoff BUYs use none of today's slots.
    assert _buys(broker, "G") == ["NEW1", "NEW2", "NEW3"]
    assert g["skips"].get("daily_entry_cap") == 3  # STOPPED, OLD2, POSTSTOP

    # The old arm's positions are not the arm's equity: G's equity is its
    # cash, not cash - 3 x 2; B's likewise (POSTSTOP closed flat, no fees).
    assert g["sleeve_equity"] == pytest.approx(CASH)
    assert b["sleeve_equity"] == pytest.approx(CASH)

    # Next session: the old arm's realized losses (the void sells at 8) are
    # not in G's equity either.
    later = datetime(2026, 11, 30, 15, 0, tzinfo=timezone.utc)
    _freeze_store_clock(monkeypatch, later)
    _at(monkeypatch, wall, later)
    rep2 = _run(broker, rows=_old_rows(px, with_old2=True), now=later,
                payload={"cycle_id": "c2", "decided_at": later - timedelta(minutes=1), "candidates": [],
                         "kill_switch_active": False, "open_at_start": []})
    assert rep2.ran, rep2.reason
    assert _closed(broker, sid("G"))["G1"]["realized_pnl"] < 0
    assert _sleeve(rep2, "G")["realized_pnl"] == pytest.approx(0.0)
    assert _sleeve(rep2, "G")["sleeve_equity"] == pytest.approx(CASH)


def test_without_a_rebase_the_same_state_still_counts(paper_env, monkeypatch, wall):
    """The control case: with no re-base instant (start = midnight ET of the
    start date) every one of those entries is the arm's own, so B's sector
    slots, the cooldown and G's daily slots are used as before."""
    _register(monkeypatch, replace(REAL_S3, rebased_at=None), cooldown_days=5)
    px = {c["symbol"]: 10.0 for c in CANDS}
    px.update({"OLD1": 10.0, "OLD2": 10.0, "G1": 10.0, "G2": 10.0, "G3": 10.0, "M1": 10.0, "M2": 10.0})
    broker = _FakeBroker(px)
    _seed_pre_cutoff_state(monkeypatch, broker)
    report = _go(monkeypatch, wall, broker, CANDS, _old_rows(px, with_old2=True),
                 open_at_start=[("M1", MAIN_TS), ("M2", MAIN_TS)])
    assert report.ran, report.reason
    b = _sleeve(report, "B")
    assert not ({"NEW1", "NEW2", "NEW3"} & set(_buys(broker, "B")))  # OLD1 + OLD2 fill B's Tech slots
    assert "STOPPED" not in _buys(broker, "B") and b["skips"].get("stop_reentry_cooldown") == 2
    assert _buys(broker, "G") == []  # 3 own + 2 live BUYs today >= 3


# ---------------------------------------------------------------------------
# 4. The capacity log read
# ---------------------------------------------------------------------------

def _cap_row(session, arm, decided, reason=ras.CYCLE_RAN_REASON):
    return {"session_date": session, "strategy_id": sid(arm), "reason": reason, "count": 0,
            "attempted": 1, "entry_reason": None, "decided_at": decided.isoformat(),
            "cycle_id": decided.isoformat(), "recorded_at": decided.isoformat()}


def test_evaluated_decisions_reads_only_the_needed_sessions_from_the_tail(tmp_path, monkeypatch):
    path = tmp_path / "capacity_skips.jsonl"
    rows = []
    for day in range(16, 26):
        d = datetime(2026, 11, day, 15, 0, tzinfo=timezone.utc)
        rows.append(_cap_row(f"2026-11-{day:02d}", "B", d))
        rows.append(_cap_row(f"2026-11-{day:02d}", "B", d, reason=ras.SKIP_SLEEVE_CASH))
    ras._append_jsonl(path, rows)
    wanted = {datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)}

    parsed = []
    real_loads = json.loads
    monkeypatch.setattr(ras, "json", SimpleNamespace(
        loads=lambda s: (parsed.append(s), real_loads(s))[1], dumps=json.dumps, dump=json.dump))
    got = ras._evaluated_decisions(path, since_session=date(2026, 11, 24), wanted=wanted)
    assert got == {sid("B"): wanted}
    # Only the cycle_ran rows of 11-24 and 11-25 were parsed.
    assert len(parsed) == 2
    # With no window it is the whole log (unchanged behaviour).
    parsed.clear()
    assert len(ras._evaluated_decisions(path)[sid("B")]) == 10
    assert len(parsed) == 10


def test_tail_reader_returns_every_line_for_any_block_size(tmp_path):
    path = tmp_path / "x.jsonl"
    lines = [json.dumps({"i": i, "pad": "x" * (i % 7)}) for i in range(50)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    for block in (1, 7, 64, 10_000):
        assert [ln for ln in ras._lines_from_tail(path, block=block) if ln] == list(reversed(lines))


def test_capacity_log_is_read_off_the_event_loop_for_the_open_legs_only(paper_env, monkeypatch, wall):
    _register(monkeypatch)
    broker = _FakeBroker({c["symbol"]: c["decision_price"] for c in REVIEW})
    broker.shadow.open_legs([{"study_id": RUN_S3.study_id, "arm": "A", "symbol": "ZZZ",
                              "source_entry_ts": POST, "source_entry_price": 10.0,
                              "atr_multiple": 2.5}], opened_at=POST)
    ras._append_jsonl(paper_env / ras.STATE_DIRNAME / ras.CAPACITY_FILENAME,
                      [_cap_row("2026-11-25", "B", POST)])
    calls = []
    real = ras._evaluated_decisions

    def _spy(path, **kw):
        calls.append((threading.current_thread() is threading.main_thread(), kw))
        return real(path, **kw)

    monkeypatch.setattr(ras, "_evaluated_decisions", _spy)
    report = _go(monkeypatch, wall, broker, REVIEW, _rows(REVIEW))
    assert report.ran, report.reason
    assert calls and all(not on_main for on_main, _ in calls)
    _, kw = calls[0]
    assert kw["since_session"] == date(2026, 11, 25)
    assert {ras._utc(t) for t in kw["wanted"]} == {POST}
    rep = report.studies[RUN_S3.study_id]["represented_by_arm"]
    assert rep["B"] == ["ZZZ"] and rep["G"] == []


# ---------------------------------------------------------------------------
# 5. The void reason is computed once per position
# ---------------------------------------------------------------------------

def test_void_reason_is_computed_once_per_position(paper_env, monkeypatch, wall):
    _register(monkeypatch)
    broker = _FakeBroker({"OLD1": 10.0})
    _fill(monkeypatch, broker, PRE, sid("B"), "OLD1", 10.0)
    calls = []
    real = ras._void_reason
    monkeypatch.setattr(ras, "_void_reason", lambda *a, **k: (calls.append(a[1]), real(*a, **k))[1])
    report = _go(monkeypatch, wall, broker, [], {"OLD1": _row("OLD1", 10.0, signal="HOLD")})
    assert report.ran, report.reason
    assert _closed(broker, sid("B"))["OLD1"]["close_reason"] == "voided_rebase"
    assert calls == ["OLD1"]


# ---------------------------------------------------------------------------
# 6. The sizing cash in the entry snapshot
# ---------------------------------------------------------------------------

def test_a_filled_buy_records_its_sleeve_cash(paper_env, monkeypatch, wall):
    _register(monkeypatch)
    broker = _FakeBroker({c["symbol"]: c["decision_price"] for c in REVIEW})
    report = _go(monkeypatch, wall, broker, REVIEW, _rows(REVIEW))
    assert report.ran, report.reason
    inds = broker.store.open_position_entry_indicators(sid("B"))
    assert set(inds) == {"HIGH", "MID"}
    for sym, ind in inds.items():
        assert isinstance(ind["sleeve_cash"], float) and ind["sleeve_cash"] == pytest.approx(CASH), sym


# ---------------------------------------------------------------------------
# The stop cooldown follows the setting as the shadow's does
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("days,atr", [(0, 2.5), (5, 2.5), (5, 0.0), (3, 2.5)])
def test_sleeve_cooldown_window_is_the_shadows(monkeypatch, days, atr):
    from execution.rule_shadow import _stop_cooldown_since

    monkeypatch.setattr(settings, "PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS", days, raising=False)
    monkeypatch.setattr(settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", atr, raising=False)
    got = ras._cooldown_since(NOW)
    assert got == _stop_cooldown_since(NOW, settings)
    assert (got is None) == (days == 0 or atr == 0)
