"""Rule study S4 (extended-hours entries) collection: the deferral kind in
the shadow ledger (study automation D2 PR 1,
``.claude/study_automation_d2_s4_implementation_plan.md`` sections 2 and 5).

Since D2 PR 2 the registered definition is ``STUDY_QUEUE[0].definition`` and
the kind is in ``SUPPORTED_KINDS``; these tests resolve that definition with a
test start date. Real stores on a temp
SQLite file; a real ``ExtendedQuoteBook`` over an injected fetch for the
extended cycles; the real NYSE calendar.
"""
from __future__ import annotations

import dataclasses
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from data.entry_decision_store import EntryDecision, EntryDecisionRecorder, EntryDecisionStore
from data.rule_shadow_store import RuleShadowStore
from execution import rule_shadow as rsh
from execution import rule_studies as rs
from tests.test_paper_extended_sessions_sleeves import _book
from tests.test_rule_shadow import FakePaperStore

ET = ZoneInfo("America/New_York")
START = date(2026, 11, 30)  # a Monday: the (test) activation start date


def et(y, m, d, h, mi=0, s=0, us=0):
    return datetime(y, m, d, h, mi, s, us, tzinfo=ET).astimezone(timezone.utc)


def s4_definition(**kw):
    """The registered S4 definition (``STUDY_QUEUE[0].definition``, plan
    section 2.1), resolved as active from the test start date."""
    base = next(q.definition for q in rs.STUDY_QUEUE if q.study_id == "s4_extended_hours_entries")
    return dataclasses.replace(base, **{"status": rs.STATUS_ACTIVE, "start_date": START, **kw})


S4 = s4_definition()


def test_the_registered_definition_is_the_plan_table():
    d = next(q.definition for q in rs.STUDY_QUEUE if q.study_id == "s4_extended_hours_entries")
    assert d.kind == rs.KIND_DEFERRAL and d.status == rs.STATUS_QUEUED and d.start_date is None
    assert dict(d.arms) == {"A": 2.5, "B": 2.5} and d.control_arm == "A"
    assert d.control_setting == "PAPER_PIPELINE_ATR_STOP_MULTIPLE"
    assert (d.planned_entries, d.hard_stop_weeks, d.min_divergent) == (80, 40, 1)
    assert (d.min_shadow_agreement, d.min_comparable_closes, d.one_sided_alpha) == (0.90, 10, 0.05)
    assert (d.bootstrap_draws, d.bootstrap_seed) == (10_000, 20261127)
    assert (d.min_usable_pairs, d.min_effect) == (40, 0.005)
    assert dict(d.extra) == {"record_settings": ("ENTRY_DECISION_LOG_ENABLED",), "report_only": True}
    assert rs.KIND_DEFERRAL in rs.SUPPORTED_KINDS


def _live(mult=2.5, log=True, ttl=900):
    return SimpleNamespace(PAPER_PIPELINE_ATR_STOP_MULTIPLE=mult, ENTRY_DECISION_LOG_ENABLED=log,
                           MARKET_DATA_BARS_TTL_SECONDS=ttl)


class Env:
    def __init__(self, tmp_path, live=None):
        url = f"sqlite:///{tmp_path / 's4.db'}"
        self.store = RuleShadowStore(url)
        self.eds = EntryDecisionStore(url)
        self.paper = FakePaperStore()
        self.live = live or _live()

    def hold(self, sym, entry_ts, price=100.0, qty=3.0, atr=2.0):
        self.paper.positions = [p for p in self.paper.positions if p["symbol"] != sym]
        self.paper.positions.append({"symbol": sym, "qty": qty, "avg_entry_price": price})
        self.paper.entry_ts[sym] = entry_ts.astimezone(timezone.utc).replace(tzinfo=None)
        self.paper.indicators[sym] = {"atr_at_entry": atr} if atr is not None else None

    def sell(self, sym):
        self.paper.positions = [p for p in self.paper.positions if p["symbol"] != sym]
        self.paper.entry_ts.pop(sym, None)

    def decide(self, sym, decided_at, session, cycle=None, outcome="taken", price=100.0, spread=12.5):
        rec = EntryDecisionRecorder(cycle or f"c-{decided_at.isoformat()}", decided_at)
        rec.record(EntryDecision(symbol=sym, outcome=outcome, reason="submitted", session=session,
                                 decision_price=price, price_source="ext_ask", ext_spread_bps=spread))
        self.eds.write_cycle(rec)

    def entry(self, sym, at, session, price=100.0, **kw):
        """A taken decision at ``at`` and the paper fill half a second later."""
        self.decide(sym, at, session, price=price)
        self.hold(sym, at + timedelta(milliseconds=500), price=price, **kw)

    def cycle(self, now, session, rows=(), started="auto", studies=None, may=lambda: True):
        book = _book({}, now) if session in ("pre", "post") else None
        if started == "auto":
            started = now - timedelta(minutes=1)
        return rsh.run_rule_shadow(
            dashboard_df=_df(*rows), store=self.store, paper_store=self.paper, now=now,
            may_persist=may, market_open=session == "regular", studies=studies or [S4],
            settings_obj=self.live, paper_session=session, quote_book=book,
            cycle_started_at=started, entry_decision_store=self.eds,
        )

    def legs(self, study_id=S4.study_id):
        return self.store.read_frame(study_id=study_id).set_index("arm")

    def deferrals(self):
        return self.store.read_deferrals(S4.study_id)


def _df(*rows):
    out = []
    for r in rows:
        sym, sig, px = r[0], r[1], r[2]
        pre = r[3] if len(r) > 3 else sig
        out.append({"Symbol": sym, "Action Signal": sig, "Action_Signal_Pre_Macro": pre, "Price": px,
                    "ATR": 9.9, "Market Cap": 3e12})
    return pd.DataFrame(out, columns=["Symbol", "Action Signal", "Action_Signal_Pre_Macro", "Price", "ATR",
                                      "Market Cap"])


# Tue 2026-12-01: pre entry at 08:00 ET; first eligible regular start 09:46 ET.
PRE_AT = et(2026, 12, 1, 8, 0)
PRE_CYCLE = et(2026, 12, 1, 8, 1)
OPEN_EARLY = et(2026, 12, 1, 9, 35)
ELIGIBLE = et(2026, 12, 1, 10, 0)


def _pre_entry(env, sym="AAPL", price=100.0, **kw):
    env.entry(sym, PRE_AT, "pre", price=price, **kw)
    return env.cycle(PRE_CYCLE, "pre")


# -- the registry half ---------------------------------------------------------

def test_s4_definition_validates_and_s4_is_activatable():
    rs._validate_study(S4)
    q = rs.get_queued("s4_extended_hours_entries")
    assert q.definition is not None and rs.collection_ready(q), "D2 PR 2 switched S4 on"
    assert rs.resolve_queued(q)["reason"] is None  # no longer collection_not_built


@pytest.mark.parametrize("change,msg", [
    ({"arms": {"A": 2.5, "B": 2.0}}, "equal multiples"),
    ({"arms": {"A": 2.5, "B": 2.5, "C": 2.5}}, "exactly arms A"),
    ({"min_usable_pairs": None}, "min_usable_pairs"),
    ({"min_usable_pairs": 81}, "cannot exceed"),
    ({"min_effect": 0.0}, "min_effect"),
    ({"min_effect": float("nan")}, "min_effect"),
    ({"baseline_settings": {"MAX_POSITION_WEIGHT": 1.0}}, "baseline_settings"),
    ({"control_setting": "PAPER_PIPELINE_MAX_RUNUP_20D"}, "control setting"),
])
def test_deferral_validation_rejects(change, msg):
    with pytest.raises(ValueError, match=msg):
        rs._validate_study(dataclasses.replace(S4, **change))


def test_deferral_fields_only_on_deferral_studies():
    s2 = rs.get_study("s2_atr_stop")
    with pytest.raises(ValueError, match="only applies to kind='deferral'"):
        rs._validate_study(dataclasses.replace(s2, min_effect=0.005))


def test_deferral_pause_reason_never_on_a_changed_multiple():
    assert rs.pause_reason(S4, _live(mult=2.0)) is None, "D1 operator answer 2"
    assert rs.pause_reason(S4, _live(mult=3.5)) is None
    assert rs.pause_reason(S4, _live(log=False)) == rs.PAUSE_ENTRY_DECISION_LOG_OFF
    for bad in (None, float("nan"), 0.0, -1.0, True, "2.5"):
        assert rs.pause_reason(S4, _live(mult=bad)) == rs.PAUSE_CONTROL_UNAVAILABLE


def test_identity_has_deferral_keys_and_other_kinds_unchanged():
    ident = rs.definition_identity(S4)
    assert ident["min_usable_pairs"] == 40 and ident["min_effect"] == 0.005
    assert ident["bootstrap_seed"] == 20261127
    for st in rs.RULE_STUDIES:
        assert "min_usable_pairs" not in rs.definition_identity(st)
        assert "min_effect" not in rs.definition_identity(st)


def test_promotion_control_keys_empty_for_deferral():
    from execution.rule_study_promotion import control_keys

    # Only S5's two adoption keys (D2 S5 PR 3): an S5 adoption defers while S4
    # is unsettled; S4 never pauses on them (operator N1) or on the ATR multiple.
    assert control_keys(S4) == frozenset({"PAPER_PIPELINE_TRAILING_STOP_ENABLED",
                                          "PAPER_PIPELINE_TIME_STOP_SESSIONS"})
    assert "PAPER_PIPELINE_ATR_STOP_MULTIPLE" not in control_keys(S4)
    assert "PAPER_PIPELINE_ATR_STOP_MULTIPLE" in control_keys(rs.get_study("s2_atr_stop"))


def test_runner_skips_the_kind_while_unsupported(tmp_path, monkeypatch):
    monkeypatch.setattr(rs, "SUPPORTED_KINDS", frozenset({rs.KIND_EXIT, rs.KIND_ENTRY}))
    env = Env(tmp_path)
    out = _pre_entry(env)
    assert out["unsupported"] == {S4.study_id: rs.KIND_DEFERRAL}
    assert env.store.read_frame().empty and env.deferrals().empty


# -- arm A: the extended entry ---------------------------------------------------

def test_pre_entry_opens_arm_a_and_a_pending_deferral(tmp_path):
    env = Env(tmp_path)
    out = _pre_entry(env, price=101.25, qty=4.0, atr=2.0)
    assert out["error"] is None and out["opened"] == 1
    legs = env.legs()
    assert list(legs.index) == ["A"]
    a = legs.loc["A"]
    assert a["source_entry_price"] == 101.25 and a["qty"] == 4.0
    assert a["entry_atr"] == 2.0 and a["atr_source"] == rsh.ATR_SOURCE_ENTRY_SNAPSHOT
    assert a["atr_multiple"] == 2.5 and a["status"] == "open"
    d = env.deferrals()
    assert len(d) == 1
    row = d.iloc[0]
    assert row["status"] == "pending" and row["decision_session"] == "pre"
    assert row["target_session_date"] == "2026-12-01", "pre -> the same ET date"
    assert row["decided_at"] == pd.Timestamp(PRE_AT)
    assert row["source_entry_ts"] == a["source_entry_ts"]
    assert row["decision_price"] == 101.25 and row["ext_spread_bps"] == 12.5
    # Idempotent: the next pre cycle opens nothing more.
    again = env.cycle(PRE_CYCLE + timedelta(minutes=30), "pre")
    assert again["opened"] == 0 and len(env.deferrals()) == 1 and len(env.legs()) == 1


def test_a_leg_and_deferral_are_one_transaction(tmp_path, monkeypatch):
    env = Env(tmp_path)
    env.entry("AAPL", PRE_AT, "pre")
    real = RuleShadowStore._insert_ignore

    def boom(self, conn, table, values, key_cols):
        if table.name == "rule_shadow_deferrals":
            raise RuntimeError("disk full")
        return real(self, conn, table, values, key_cols)

    monkeypatch.setattr(RuleShadowStore, "_insert_ignore", boom)
    out = env.cycle(PRE_CYCLE, "pre")
    assert "disk full" in out["studies"][S4.study_id]["deferral"]["error"]
    assert env.store.read_frame().empty, "no A leg without its deferral"
    assert env.deferrals().empty


@pytest.mark.parametrize("session", ["regular", None])
def test_regular_or_untagged_decision_is_not_an_s4_entry(tmp_path, session):
    env = Env(tmp_path)
    env.decide("AAPL", PRE_AT, session)
    env.hold("AAPL", PRE_AT + timedelta(milliseconds=500))
    out = env.cycle(PRE_CYCLE, "pre")
    assert out["opened"] == 0 and out["studies"][S4.study_id]["skipped"] == {}
    assert env.deferrals().empty


def test_regular_session_entries_and_cycles_open_nothing(tmp_path):
    env = Env(tmp_path)
    at = et(2026, 12, 1, 10, 30)
    env.entry("AAPL", at, "regular")
    out = env.cycle(at + timedelta(minutes=1), "regular", rows=[("AAPL", "HOLD", 100.0)])
    assert out["opened"] == 0
    out = env.cycle(et(2026, 12, 1, 17, 0), "post", rows=[("AAPL", "HOLD", 100.0)])
    assert out["opened"] == 0 and out["studies"][S4.study_id]["skipped"] == {}, "regular entry: not late_open"
    assert env.deferrals().empty


def test_entry_before_the_start_date_gets_nothing(tmp_path):
    env = Env(tmp_path)
    at = et(2026, 11, 27, 14, 0)  # Black Friday half-day post window, before START
    env.decide("AAPL", at, "post")
    env.hold("AAPL", at + timedelta(milliseconds=500))
    out = env.cycle(at + timedelta(minutes=1), "post")
    assert out["opened"] == 0 and out["studies"][S4.study_id]["skipped"] == {}


def test_unmatched_and_ambiguous_decisions_are_skipped_and_counted(tmp_path):
    env = Env(tmp_path)
    # No decision row at all.
    env.hold("NODEC", PRE_AT)
    # Two taken rows at the same instant, different sessions.
    env.decide("TIE", PRE_AT, "pre", cycle="c1")
    env.decide("TIE", PRE_AT, "regular", cycle="c2")
    env.hold("TIE", PRE_AT + timedelta(milliseconds=500))
    # A decision made AFTER the fill does not match it.
    env.hold("LATE", PRE_AT)
    env.decide("LATE", PRE_AT + timedelta(seconds=5), "pre")
    out = env.cycle(PRE_CYCLE, "pre")
    sk = out["studies"][S4.study_id]["skipped"]
    assert sk == {"NODEC": "decision_unmatched", "TIE": "decision_ambiguous", "LATE": "decision_unmatched"}
    assert env.deferrals().empty and out["opened"] == 0


def test_post_entry_with_only_a_pre_decision_is_ambiguous(tmp_path):
    env = Env(tmp_path)
    env.decide("AAPL", PRE_AT, "pre")
    post_at = et(2026, 12, 1, 17, 0)
    env.hold("AAPL", post_at)  # the post-session decision row is missing
    out = env.cycle(post_at + timedelta(minutes=1), "post")
    assert out["studies"][S4.study_id]["skipped"] == {"AAPL": "decision_ambiguous"}


def test_late_open_when_the_entry_session_passed(tmp_path):
    env = Env(tmp_path)
    env.entry("AAPL", PRE_AT, "pre")
    # The shadow step missed the whole pre session; the next extended cycle is post.
    out = env.cycle(et(2026, 12, 1, 17, 0), "post", rows=[("AAPL", "HOLD", 100.0)])
    assert out["studies"][S4.study_id]["skipped"] == {"AAPL": "late_open"}
    assert env.deferrals().empty


def test_a_skips_when_the_live_multiple_is_unreadable_and_pauses(tmp_path):
    env = Env(tmp_path, live=_live(mult=None))
    env.entry("AAPL", PRE_AT, "pre")
    out = env.cycle(PRE_CYCLE, "pre")
    assert out["paused"][S4.study_id] == rs.PAUSE_CONTROL_UNAVAILABLE
    assert env.deferrals().empty


# -- arm B: the deferred open ------------------------------------------------------

def test_b_opens_on_the_first_eligible_regular_cycle_with_buy(tmp_path):
    env = Env(tmp_path)
    _pre_entry(env, price=100.0, qty=3.0, atr=2.0)
    # 09:35: regular, but started before 09:30 + TTL (900 s) + 60 s: waits.
    out = env.cycle(OPEN_EARLY, "regular", rows=[("AAPL", "BUY", 98.0)], started=OPEN_EARLY - timedelta(seconds=30))
    assert out["studies"][S4.study_id]["deferral"]["waiting"] == 1
    assert env.deferrals().iloc[0]["status"] == "pending"
    # Exactly at the eligibility instant: opens.
    start = et(2026, 12, 1, 9, 46)
    out = env.cycle(start + timedelta(minutes=2), "regular", rows=[("AAPL", "STRONG BUY", 101.5, "BUY")],
                    started=start)
    dinfo = out["studies"][S4.study_id]["deferral"]
    assert dinfo["resolved"] == {"opened": 1} and dinfo["opened_b"] == 1
    legs = env.legs()
    b = legs.loc["B"]
    assert b["source_entry_price"] == 101.5
    assert b["source_entry_ts"] == legs.loc["A"]["source_entry_ts"], "the pair key"
    assert b["opened_at"] == pd.Timestamp(start + timedelta(minutes=2))
    assert b["entry_atr"] == 2.0 and b["atr_source"] == legs.loc["A"]["atr_source"]
    assert b["qty"] == 3.0 and b["atr_multiple"] == 2.5 and b["market_cap"] == 3e12
    d = env.deferrals().iloc[0]
    assert d["status"] == "opened" and d["b_action_signal"] == "STRONG BUY"
    assert d["b_pre_macro_signal"] == "BUY" and d["b_price"] == 101.5
    assert d["b_cycle_started_at"] == pd.Timestamp(start)
    # Idempotent: nothing more on the next cycle.
    out = env.cycle(ELIGIBLE + timedelta(hours=1), "regular", rows=[("AAPL", "BUY", 103.0)])
    assert out["studies"][S4.study_id]["deferral"]["pending_at_start"] == 0
    assert len(env.legs()) == 2


def test_unknown_cycle_start_waits(tmp_path):
    env = Env(tmp_path)
    _pre_entry(env)
    out = env.cycle(ELIGIBLE, "regular", rows=[("AAPL", "BUY", 101.0)], started=None)
    assert out["studies"][S4.study_id]["deferral"]["waiting"] == 1
    assert env.deferrals().iloc[0]["status"] == "pending"


def test_a_longer_bars_ttl_moves_the_eligibility(tmp_path):
    env = Env(tmp_path, live=_live(ttl=3600))
    _pre_entry(env)
    out = env.cycle(ELIGIBLE, "regular", rows=[("AAPL", "BUY", 101.0)], started=ELIGIBLE)
    assert out["studies"][S4.study_id]["deferral"]["waiting"] == 1, "10:00 < 09:30 + 1 h + 60 s"
    later = et(2026, 12, 1, 10, 31)
    env.cycle(later, "regular", rows=[("AAPL", "BUY", 101.0)], started=later)
    assert env.deferrals().iloc[0]["status"] == "opened"


@pytest.mark.parametrize("sig,pre", [("HOLD", "BUY"), ("SELL", "SELL"), ("AVOID", "AVOID")])
def test_hold_or_exit_row_cancels(tmp_path, sig, pre):
    env = Env(tmp_path)
    _pre_entry(env)
    env.cycle(ELIGIBLE, "regular", rows=[("AAPL", sig, 99.0, pre)])
    d = env.deferrals().iloc[0]
    assert d["status"] == "deferred_cancelled" and d["b_action_signal"] == sig
    assert d["b_pre_macro_signal"] == pre, "a cancel where the pre-macro signal was BUY is disclosed"
    assert "B" not in env.legs().index


def test_exit_row_anywhere_cancels_even_behind_a_buy_row(tmp_path):
    env = Env(tmp_path)
    _pre_entry(env)
    env.cycle(ELIGIBLE, "regular", rows=[("AAPL", "BUY", 101.0), ("AAPL", "SELL", 99.0)])
    assert env.deferrals().iloc[0]["status"] == "deferred_cancelled"


def test_a_closed_in_an_earlier_cycle_is_a_exited_first(tmp_path):
    env = Env(tmp_path)
    _pre_entry(env)
    # 09:35 (not yet eligible): A exits on a SELL row in phase 1.
    env.cycle(OPEN_EARLY, "regular", rows=[("AAPL", "SELL", 99.0)], started=OPEN_EARLY)
    assert env.legs().loc["A"]["status"] == "closed"
    assert env.deferrals().iloc[0]["status"] == "pending"
    env.cycle(ELIGIBLE, "regular", rows=[("AAPL", "BUY", 101.0)])
    d = env.deferrals().iloc[0]
    assert d["status"] == "a_exited_first"
    assert "B" not in env.legs().index


def test_a_closed_in_the_same_cycle_still_opens_b(tmp_path):
    env = Env(tmp_path)
    _pre_entry(env, price=100.0, atr=2.0)
    # Stop level 100 - 2.5 * 2 = 95: a BUY row at 94 stops A in THIS cycle's
    # phase 1, which is not "before B would open".
    out = env.cycle(ELIGIBLE, "regular", rows=[("AAPL", "BUY", 94.0)])
    legs = env.legs()
    assert legs.loc["A"]["status"] == "closed" and legs.loc["A"]["close_reason"] == "stop_atr"
    assert legs.loc["B"]["source_entry_price"] == 94.0 and legs.loc["B"]["status"] == "open"
    assert out["studies"][S4.study_id]["deferral"]["resolved"] == {"opened": 1}


def test_a_row_lost_before_b_is_a_lost(tmp_path):
    env = Env(tmp_path)
    _pre_entry(env)
    leg_id = int(env.store.read_frame().iloc[0]["id"])
    env.store.mark_row_lost(leg_id, now=OPEN_EARLY)
    env.cycle(ELIGIBLE, "regular", rows=[("AAPL", "BUY", 101.0)])
    assert env.deferrals().iloc[0]["status"] == "a_lost"


def test_a_missing_row_waits_and_is_counted(tmp_path):
    env = Env(tmp_path)
    _pre_entry(env)
    out = env.cycle(ELIGIBLE, "regular", rows=[("MSFT", "BUY", 50.0)])
    assert out["studies"][S4.study_id]["deferral"]["unpriced_cycles"] == 1
    env.cycle(ELIGIBLE + timedelta(hours=1), "regular", rows=[("AAPL", "BUY", float("nan"))])
    d = env.deferrals().iloc[0]
    assert d["status"] == "pending" and d["b_unpriced_cycles"] == 2
    env.cycle(ELIGIBLE + timedelta(hours=2), "regular", rows=[("AAPL", "BUY", 102.0)])
    assert env.legs().loc["B"]["source_entry_price"] == 102.0


def test_target_session_passed_drops_the_pair(tmp_path):
    env = Env(tmp_path)
    _pre_entry(env)
    # No regular cycle on Tue; Wednesday's first one drops it.
    env.cycle(et(2026, 12, 2, 10, 0), "regular", rows=[("AAPL", "BUY", 101.0)])
    assert env.deferrals().iloc[0]["status"] == "b_missed_session"


def test_target_session_passed_after_unpriced_cycles_is_b_unpriced(tmp_path):
    env = Env(tmp_path)
    _pre_entry(env)
    env.cycle(ELIGIBLE, "regular", rows=[])
    env.cycle(et(2026, 12, 2, 10, 0), "regular", rows=[("AAPL", "BUY", 101.0)])
    assert env.deferrals().iloc[0]["status"] == "b_unpriced"


def test_unreadable_live_multiple_in_the_target_session_resolves_b_multiple_unavailable(tmp_path):
    """Batch review 11: a priced BUY cycle whose live multiple is unreadable
    counts on the row, so the pair is dropped as b_multiple_unavailable, not
    mislabelled b_missed_session. Still dropped (the verdict effect is the
    same), and the read counts it under its own name."""
    from execution import rule_study_read as rsr

    env = Env(tmp_path)
    _pre_entry(env)
    env.live.PAPER_PIPELINE_ATR_STOP_MULTIPLE = None
    out = env.cycle(ELIGIBLE, "regular", rows=[("AAPL", "BUY", 101.0)])
    assert out["studies"][S4.study_id]["deferral"]["multiple_unavailable"] == 1
    d = env.deferrals().iloc[0]
    assert d["status"] == "pending" and d["b_multiple_unavailable_cycles"] == 1 and d["b_unpriced_cycles"] == 0
    env.live.PAPER_PIPELINE_ATR_STOP_MULTIPLE = 2.5
    env.cycle(et(2026, 12, 2, 10, 0), "regular", rows=[("AAPL", "BUY", 101.0)])
    assert env.deferrals().iloc[0]["status"] == "b_multiple_unavailable"
    assert "B" not in env.legs().index
    assert "b_multiple_unavailable" in rsr.DEFERRAL_DROPPED_STATUSES


def test_multiple_readable_again_in_the_same_session_still_opens_b(tmp_path):
    env = Env(tmp_path)
    _pre_entry(env)
    env.live.PAPER_PIPELINE_ATR_STOP_MULTIPLE = None
    env.cycle(ELIGIBLE, "regular", rows=[("AAPL", "BUY", 101.0)])
    env.live.PAPER_PIPELINE_ATR_STOP_MULTIPLE = 2.5
    env.cycle(ELIGIBLE + timedelta(hours=1), "regular", rows=[("AAPL", "BUY", 102.0)])
    assert env.deferrals().iloc[0]["status"] == "opened"
    assert env.legs().loc["B"]["source_entry_price"] == 102.0


def test_unpriced_cycles_still_win_over_an_unreadable_multiple(tmp_path):
    env = Env(tmp_path)
    _pre_entry(env)
    env.cycle(ELIGIBLE, "regular", rows=[])  # no row: unpriced
    env.live.PAPER_PIPELINE_ATR_STOP_MULTIPLE = None
    env.cycle(ELIGIBLE + timedelta(hours=1), "regular", rows=[("AAPL", "BUY", 101.0)])
    env.live.PAPER_PIPELINE_ATR_STOP_MULTIPLE = 2.5
    env.cycle(et(2026, 12, 2, 10, 0), "regular", rows=[("AAPL", "BUY", 101.0)])
    assert env.deferrals().iloc[0]["status"] == "b_unpriced"


def test_an_unmigrated_deferrals_table_reads_and_migrates(tmp_path):
    """A table from before the counter column: a read-only read gives it as
    None; the first write adds it; the counter then works."""
    from sqlalchemy import create_engine, text

    env = Env(tmp_path)
    _pre_entry(env)
    url = f"sqlite:///{tmp_path / 's4.db'}"
    eng = create_engine(url)
    with eng.begin() as conn:
        conn.execute(text("ALTER TABLE rule_shadow_deferrals DROP COLUMN b_multiple_unavailable_cycles"))
    ro = RuleShadowStore(url)
    df = ro.read_deferrals(S4.study_id, strict=True)
    assert len(df) == 1 and df.iloc[0]["b_multiple_unavailable_cycles"] is None
    env2 = Env(tmp_path)
    env2.paper = env.paper
    env2.live.PAPER_PIPELINE_ATR_STOP_MULTIPLE = None
    env2.cycle(ELIGIBLE, "regular", rows=[("AAPL", "BUY", 101.0)])
    assert env2.deferrals().iloc[0]["b_multiple_unavailable_cycles"] == 1


def test_no_new_a_legs_after_the_hard_stop_but_b_still_resolves(tmp_path):
    """Batch review 11: from the hard-stop instant (00:00 ET on start + 40
    weeks) S4 opens no new A legs (its read's cohort ends there), while a
    pending pre-stop deferral still resolves."""
    stop_day = rs.hard_stop_date(S4)
    assert stop_day == START + timedelta(weeks=40) == date(2027, 9, 6)
    env = Env(tmp_path)
    # Fri 2027-09-03 post entry (before the stop): A opens, B pending.
    fri_post = et(2027, 9, 3, 16, 30)
    env.entry("AAPL", fri_post, "post")
    out = env.cycle(fri_post + timedelta(minutes=1), "post")
    assert "hard_stopped" not in out["studies"][S4.study_id] and len(env.deferrals()) == 1
    # Tue 2027-09-07 pre entry (after the stop; Mon is Labor Day): nothing opens.
    tue_pre = et(2027, 9, 7, 8, 0)
    env.entry("MSFT", tue_pre, "pre")
    out = env.cycle(tue_pre + timedelta(minutes=1), "pre")
    assert out["hard_stopped"] == {S4.study_id: rsh.HARD_STOP_REACHED}
    assert out["studies"][S4.study_id]["hard_stopped"] == rsh.HARD_STOP_REACHED
    assert list(env.deferrals()["symbol"]) == ["AAPL"]
    # The pre-stop B still resolves in Tuesday's regular session.
    env.cycle(et(2027, 9, 7, 10, 0), "regular", rows=[("AAPL", "BUY", 101.0), ("MSFT", "BUY", 50.0)])
    assert env.deferrals().iloc[0]["status"] == "opened"
    assert set(env.store.read_frame(study_id=S4.study_id)["symbol"]) == {"AAPL"}


def test_hard_stop_date_matches_the_reads_weeks_elapsed():
    from execution import rule_study_read as rsr

    stop_day = rs.hard_stop_date(S4)
    assert rsr.weeks_elapsed(S4, stop_day) >= S4.hard_stop_weeks
    assert rsr.weeks_elapsed(S4, stop_day - timedelta(days=1)) < S4.hard_stop_weeks
    assert rs.hard_stop_instant(S4) == et(2027, 9, 6, 0, 0)
    assert rs.hard_stop_date(dataclasses.replace(S4, start_date=None)) is None
    assert rs.hard_stop_instant(dataclasses.replace(S4, start_date=None)) is None


def test_one_decision_store_is_opened_per_cycle_for_s4_and_s6(tmp_path, monkeypatch):
    """Batch review 11: S4 and S6 share one lazily opened read-only
    EntryDecisionStore per cycle (it was built once per study)."""
    import data.entry_decision_store as eds_mod

    url = f"sqlite:///{tmp_path / 's4.db'}"
    built = []

    class Counting(EntryDecisionStore):
        def __init__(self, *a, **kw):
            built.append(kw)
            super().__init__(url)

    monkeypatch.setattr(eds_mod, "EntryDecisionStore", Counting)
    s6 = dataclasses.replace(next(q.definition for q in rs.STUDY_QUEUE if q.study_id == "s6_sizing"),
                             status=rs.STATUS_ACTIVE, start_date=START,
                             activation_controls={"PAPER_PIPELINE_PROBE_WEIGHT": 0.02})
    env = Env(tmp_path)
    env.live.PAPER_PIPELINE_PROBE_WEIGHT = 0.02
    env.entry("AAPL", PRE_AT, "pre")
    rsh.run_rule_shadow(
        dashboard_df=_df(("AAPL", "BUY", 100.0)), store=env.store, paper_store=env.paper, now=PRE_CYCLE,
        may_persist=lambda: True, market_open=False, studies=[S4, s6], settings_obj=env.live,
        paper_session="pre", quote_book=_book({}, PRE_CYCLE), cycle_started_at=PRE_CYCLE - timedelta(minutes=1),
    )
    assert built == [{"readonly": True}]
    assert len(env.deferrals()) == 1


def test_b_resolves_while_paused(tmp_path):
    env = Env(tmp_path)
    _pre_entry(env)
    env.live.ENTRY_DECISION_LOG_ENABLED = False
    out = env.cycle(ELIGIBLE, "regular", rows=[("AAPL", "BUY", 101.0)])
    assert out["paused"][S4.study_id] == rs.PAUSE_ENTRY_DECISION_LOG_OFF
    assert env.deferrals().iloc[0]["status"] == "opened", "completes an existing pair"


# -- post entries and the calendar ---------------------------------------------------

@pytest.mark.parametrize("entry,session,target", [
    (et(2026, 12, 1, 8, 0), "pre", date(2026, 12, 1)),
    (et(2026, 12, 4, 17, 0), "post", date(2026, 12, 7)),     # Friday -> Monday
    (et(2027, 1, 15, 17, 0), "post", date(2027, 1, 19)),     # Monday is MLK day -> Tuesday
    (et(2026, 12, 24, 14, 0), "post", date(2026, 12, 28)),   # half day (13:00 close) -> next session
])
def test_target_session(entry, session, target):
    assert rsh.deferral_target_session(entry, session) == target


def test_post_friday_entry_opens_monday_never_the_same_evening_or_pre_market(tmp_path):
    env = Env(tmp_path)
    fri = et(2026, 12, 4, 17, 0)
    env.entry("AAPL", fri, "post")
    env.cycle(fri + timedelta(minutes=1), "post")
    d = env.deferrals().iloc[0]
    assert d["decision_session"] == "post" and d["target_session_date"] == "2026-12-07"
    rows = [("AAPL", "BUY", 105.0)]
    env.cycle(fri + timedelta(hours=1), "post", rows=rows)       # same evening
    env.cycle(et(2026, 12, 7, 8, 0), "pre", rows=rows)           # next pre-market
    env.cycle(et(2026, 12, 7, 9, 40), "regular", rows=rows)      # regular, too early
    assert env.deferrals().iloc[0]["status"] == "pending"
    env.cycle(et(2026, 12, 7, 10, 0), "regular", rows=[("AAPL", "BUY", 106.0)])
    assert env.deferrals().iloc[0]["status"] == "opened"
    assert env.legs().loc["B"]["source_entry_price"] == 106.0


def test_half_day_post_entry_targets_the_next_session(tmp_path):
    env = Env(tmp_path)
    at = et(2026, 12, 24, 14, 0)  # early close at 13:00: post window 13:00-17:00
    env.entry("AAPL", at, "post")
    out = env.cycle(at + timedelta(minutes=1), "post")
    assert out["opened"] == 1
    assert env.deferrals().iloc[0]["target_session_date"] == "2026-12-28"


def test_unknown_calendar_stores_null_and_stays_pending_until_known(tmp_path, monkeypatch):
    env = Env(tmp_path)
    fri = et(2026, 12, 4, 17, 0)
    env.entry("AAPL", fri, "post")
    # The calendar answers for the session window but not the days after it.
    import shared.market_hours as mh

    real = mh.is_nyse_trading_day
    monkeypatch.setattr(mh, "is_nyse_trading_day", lambda d: real(d) if d <= date(2026, 12, 4) else None)
    env.cycle(fri + timedelta(minutes=1), "post")
    assert env.deferrals().iloc[0]["target_session_date"] is None
    out = env.cycle(et(2026, 12, 7, 10, 0), "regular", rows=[("AAPL", "BUY", 106.0)])
    assert out["studies"][S4.study_id]["deferral"]["calendar_unavailable"] == 1
    assert env.deferrals().iloc[0]["status"] == "pending"
    monkeypatch.setattr(mh, "is_nyse_trading_day", real)
    env.cycle(et(2026, 12, 7, 11, 0), "regular", rows=[("AAPL", "BUY", 107.0)])
    d = env.deferrals().iloc[0]
    assert d["target_session_date"] == "2026-12-07" and d["status"] == "opened"


# -- gates ---------------------------------------------------------------------------

def test_persist_block_writes_nothing_half(tmp_path):
    env = Env(tmp_path)
    env.entry("AAPL", PRE_AT, "pre")
    out = env.cycle(PRE_CYCLE, "pre", may=lambda: False)
    assert out["persist_blocked"] and env.store.read_frame().empty and env.deferrals().empty
    env.cycle(PRE_CYCLE, "pre")
    out = env.cycle(ELIGIBLE, "regular", rows=[("AAPL", "BUY", 101.0)], may=lambda: False)
    assert out["persist_blocked"]
    assert env.deferrals().iloc[0]["status"] == "pending" and "B" not in env.legs().index


def test_persist_block_between_resolutions_keeps_each_whole(tmp_path):
    env = Env(tmp_path)
    env.entry("AAPL", PRE_AT, "pre")
    env.entry("MSFT", PRE_AT, "pre")
    env.cycle(PRE_CYCLE, "pre")
    calls = {"n": 0}

    def may():
        # Two phase-1 writes (mark_seen per symbol), then AAPL's resolution;
        # MSFT's resolution is blocked.
        calls["n"] += 1
        return calls["n"] <= 3

    out = env.cycle(ELIGIBLE, "regular", rows=[("AAPL", "BUY", 101.0), ("MSFT", "BUY", 51.0)], may=may)
    assert out["persist_blocked"]
    d = env.deferrals().set_index("symbol")
    b = env.store.read_frame(study_id=S4.study_id)
    b = b[b["arm"] == "B"]
    assert d.loc["AAPL", "status"] == "opened" and set(b["symbol"]) == {"AAPL"}
    assert d.loc["MSFT", "status"] == "pending", "never a B leg without its row, nor the reverse"


def test_synthetic_cycle_writes_nothing(tmp_path, monkeypatch):
    import asyncio

    from pipeline import production_steps as ps
    from pipeline.synthetic_gate import SYNTHETIC_FLAG_KEY
    from settings import settings
    from tests.test_rule_shadow_step import _ctx

    called = []
    monkeypatch.setattr(rsh, "run_rule_shadow", lambda **kw: called.append(kw) or {})
    monkeypatch.setattr(settings, "RULE_STUDIES_ENABLED", True)
    ctx = _ctx(dashboard_df=_df(("AAPL", "BUY", 100.0)))
    ctx.context_extras[SYNTHETIC_FLAG_KEY] = True
    asyncio.run(ps.RuleShadowStep().run(ctx))
    assert called == []


def test_settling_stops_new_a_legs_and_b_opens(tmp_path, monkeypatch):
    env = Env(tmp_path)
    _pre_entry(env)
    env.entry("MSFT", PRE_AT + timedelta(minutes=5), "pre")
    monkeypatch.setattr(rsh, "_settling", lambda study: True)
    out = env.cycle(PRE_CYCLE + timedelta(minutes=10), "pre")
    assert out["settling"] == {S4.study_id: rsh.SETTLING_READ_FROZEN}
    out = env.cycle(ELIGIBLE, "regular", rows=[("AAPL", "SELL", 101.0), ("MSFT", "BUY", 50.0)])
    assert set(env.deferrals()["symbol"]) == {"AAPL"} and env.deferrals().iloc[0]["status"] == "pending"
    assert env.legs().loc["A"]["status"] == "closed", "open legs still exit"


# -- the live multiple --------------------------------------------------------------------

def test_live_multiple_change_moves_s4_stops_but_not_s2s(tmp_path):
    s2 = rs.get_study("s2_atr_stop")
    env = Env(tmp_path)
    env.entry("AAPL", PRE_AT, "pre", price=100.0, atr=2.0)
    env.cycle(PRE_CYCLE, "pre", studies=[s2, S4])
    assert set(env.store.read_frame(study_id=s2.study_id)["arm"]) == {"A", "B", "C"}
    # Live 2.5 -> 2.0: S4's stop is now 96, S2 arm A's stays at 95 (its stored 2.5).
    env.live.PAPER_PIPELINE_ATR_STOP_MULTIPLE = 2.0
    out = env.cycle(OPEN_EARLY, "regular", rows=[("AAPL", "HOLD", 95.5)], studies=[s2, S4])
    assert S4.study_id not in out["paused"] and s2.study_id in out["paused"]
    s4a = env.legs().loc["A"]
    assert s4a["status"] == "closed" and s4a["close_reason"] == "stop_atr"
    assert s4a["atr_multiple"] == 2.5, "the multiple at open stays recorded"
    s2legs = env.legs(s2.study_id)
    assert s2legs.loc["A"]["status"] == "open" and s2legs.loc["C"]["status"] == "open"
    assert s2legs.loc["B"]["status"] == "closed", "S2's own 2.0 arm, unchanged behaviour"


def test_unreadable_live_multiple_skips_the_stop_but_not_signal_exits(tmp_path):
    env = Env(tmp_path)
    env.entry("AAPL", PRE_AT, "pre")
    env.entry("MSFT", PRE_AT, "pre")
    env.cycle(PRE_CYCLE, "pre")
    env.live.PAPER_PIPELINE_ATR_STOP_MULTIPLE = None
    env.cycle(OPEN_EARLY, "regular", rows=[("AAPL", "HOLD", 50.0), ("MSFT", "SELL", 99.0)])
    legs = env.store.read_frame(study_id=S4.study_id).set_index("symbol")
    assert legs.loc["AAPL", "status"] == "open", "no stop check at an unknown multiple"
    assert legs.loc["MSFT", "status"] == "closed" and legs.loc["MSFT", "close_reason"] == "signal_sell"


def test_b_leg_holding_days_count_from_its_own_open(tmp_path):
    env = Env(tmp_path)
    _pre_entry(env)
    env.cycle(ELIGIBLE, "regular", rows=[("AAPL", "BUY", 101.0)])
    close_at = ELIGIBLE + timedelta(days=1)
    env.cycle(close_at, "regular", rows=[("AAPL", "SELL", 103.0)])
    legs = env.legs()
    assert legs.loc["B"]["holding_days"] == pytest.approx(1.0)
    assert legs.loc["A"]["holding_days"] == pytest.approx((close_at - (PRE_AT + timedelta(milliseconds=500)))
                                                          .total_seconds() / 86400.0)


# -- interactions --------------------------------------------------------------------------

def test_mixed_s2_s3_s4_cycle(tmp_path):
    s2, s3 = rs.get_study("s2_atr_stop"), rs.get_study("s3_entry_rules")
    env = Env(tmp_path)
    env.entry("AAPL", PRE_AT, "pre")
    out = env.cycle(PRE_CYCLE, "pre", studies=[s2, s3, S4])
    assert out["error"] is None
    assert len(env.store.read_frame(study_id=s2.study_id)) == 3, "S2 still opens its own legs"
    assert env.store.read_frame(study_id=s3.study_id).empty
    assert len(env.legs()) == 1
    out = env.cycle(ELIGIBLE, "regular", rows=[("AAPL", "BUY", 101.0)], studies=[s2, s3, S4])
    assert out["error"] is None
    assert list(env.legs().index) == ["A", "B"]
    s2legs = env.store.read_frame(study_id=s2.study_id)
    assert set(s2legs["status"]) == {"open"} and set(s2legs["source_entry_price"]) == {100.0}
    assert env.store.read_deferrals(s2.study_id).empty


def test_no_paper_account_write(tmp_path):
    env = Env(tmp_path)
    _pre_entry(env)
    env.cycle(ELIGIBLE, "regular", rows=[("AAPL", "BUY", 101.0)])
    assert env.paper.writes == 0


def test_no_lookahead_b_entry_price(tmp_path):
    """Perturb every dashboard price of every cycle BEFORE B's open cycle:
    B's source_entry_price is byte-identical."""

    def run(path, factor):
        env = Env(path)
        env.entry("AAPL", PRE_AT, "pre")
        env.cycle(PRE_CYCLE, "pre", rows=[("AAPL", "BUY", 100.0 * factor)])
        env.cycle(PRE_CYCLE + timedelta(minutes=45), "pre", rows=[("AAPL", "BUY", 100.2 * factor)])
        env.cycle(OPEN_EARLY, "regular", rows=[("AAPL", "BUY", 100.4 * factor)], started=OPEN_EARLY)
        env.cycle(ELIGIBLE, "regular", rows=[("AAPL", "BUY", 101.37)])
        return env.legs().loc["B"]["source_entry_price"]

    (tmp_path / "a").mkdir()
    base = run(tmp_path / "a", 1.0)
    for i, factor in enumerate((0.991, 1.013, 1.0 + 1e-9)):
        p = tmp_path / f"p{i}"
        p.mkdir()
        assert float(run(p, factor)).hex() == float(base).hex() == (101.37).hex()
