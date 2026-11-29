"""Rule study S6 (Kelly lower-bound weight vs the flat probe weight) collection:
the sizing kind in the shadow ledger (study automation D2 S6 PR 1,
``.claude/study_automation_d2_s6_implementation_plan.md`` sections 2, 4 and 5).

S6 is not activatable in this PR (``KIND_SIZING`` is not in ``SUPPORTED_KINDS``
and ``STUDY_QUEUE[1].definition`` is None), so these tests build the plan's
definition themselves and patch ``SUPPORTED_KINDS``. Real stores on a temp
SQLite file; a real ``ExtendedQuoteBook`` over an injected fetch for the
extended cycles; the real NYSE calendar.
"""
from __future__ import annotations

import ast
import dataclasses
import inspect
import json
from datetime import date, datetime, timedelta, timezone
from types import MappingProxyType, SimpleNamespace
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
#: The real registry's value, read at import (before the autouse patch).
ORIGINAL_SUPPORTED_KINDS = rs.SUPPORTED_KINDS
START = date(2026, 11, 30)  # a Monday: the (test) activation start date
PROBE = "PAPER_PIPELINE_PROBE_WEIGHT"


def et(y, m, d, h, mi=0, s=0, us=0):
    return datetime(y, m, d, h, mi, s, us, tzinfo=ET).astimezone(timezone.utc)


def s6_definition(**kw):
    """The plan's S6 definition (section 2.1), resolved as active, with the
    probe weight in force at activation."""
    base = rs.RuleStudy(
        study_id="s6_sizing",
        title="S6: Kelly lower-bound weight against the flat probe weight",
        doc_path="docs/experiments/s6_sizing.md",
        start_date=None,
        status=rs.STATUS_QUEUED,
        kind=rs.KIND_SIZING,
        arms={"A": 2.5, "B": 2.5},
        control_arm="A",
        control_setting=PROBE,
        planned_entries=100,
        min_divergent=25,
        hard_stop_weeks=26,
        min_shadow_agreement=0.90,
        min_comparable_closes=10,
        one_sided_alpha=0.05,
        bootstrap_draws=10_000,
        bootstrap_seed=20261127,
        reference_equity=100_000.0,
        max_weight_ratio=1.25,
        extra=MappingProxyType({"record_settings": (
            "PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY", "ENTRY_DECISION_LOG_ENABLED",
            "PAPER_PIPELINE_ATR_STOP_MULTIPLE", "KELLY_SAMPLE_START_DATE")}),
    )
    return dataclasses.replace(base, **{"status": rs.STATUS_ACTIVE, "start_date": START,
                                        "activation_controls": {PROBE: 0.01}, **kw})


S6 = s6_definition()


@pytest.fixture(autouse=True)
def _sizing_supported(monkeypatch):
    # PR 1 ran these tests with the kind patched in; PR 2 supports it (a no-op).
    monkeypatch.setattr(rs, "SUPPORTED_KINDS", rs.SUPPORTED_KINDS | {rs.KIND_SIZING})


def _live(probe=0.01, mult=2.5, log=True, floor=True, ttl=900):
    return SimpleNamespace(PAPER_PIPELINE_PROBE_WEIGHT=probe, PAPER_PIPELINE_ATR_STOP_MULTIPLE=mult,
                           ENTRY_DECISION_LOG_ENABLED=log, PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY=floor,
                           MARKET_DATA_BARS_TTL_SECONDS=ttl, DUAL_MOMENTUM_SAFE_ASSET="BIL",
                           DUAL_MOMENTUM_RISKY_ASSETS=["SPY", "VEU"])


def row(sym, sig="BUY", px=100.0, regime=1.0, meta=1.0, vol=0.2, dm="", kelly=0.0, mcap=3e12):
    return {"Symbol": sym, "Action Signal": sig, "Action_Signal_Pre_Macro": sig, "Price": px, "ATR": 9.9,
            "Market Cap": mcap, "Regime_Multiplier": regime, "Meta_Label_Composite": meta, "GARCH_Vol": vol,
            "DualMomentum_Signal": dm, "Kelly Target": kelly}


def _df(*rows):
    return pd.DataFrame(list(rows)) if rows else pd.DataFrame(columns=["Symbol", "Action Signal", "Price"])


class Env:
    def __init__(self, tmp_path, live=None):
        url = f"sqlite:///{tmp_path / 's6.db'}"
        self.store = RuleShadowStore(url)
        self.eds = EntryDecisionStore(url)
        self.paper = FakePaperStore()
        self.live = live or _live()

    def hold(self, sym, entry_ts, price=100.0, qty=3.0, atr=2.0, snap=None):
        self.paper.positions = [p for p in self.paper.positions if p["symbol"] != sym]
        self.paper.positions.append({"symbol": sym, "qty": qty, "avg_entry_price": price})
        self.paper.entry_ts[sym] = entry_ts.astimezone(timezone.utc).replace(tzinfo=None)
        ind = {}
        if atr is not None:
            ind["atr_at_entry"] = atr
        if snap is not None:
            ind["effective_weight"] = snap
        self.paper.indicators[sym] = ind or None

    def sell(self, sym):
        self.paper.positions = [p for p in self.paper.positions if p["symbol"] != sym]
        self.paper.entry_ts.pop(sym, None)

    def decide(self, sym, decided_at, session, *, source="kelly", weight=0.03, kelly=None, regime=1.0,
               path="aggregate_kelly_5th_pct", cycle=None, outcome="taken"):
        rec = EntryDecisionRecorder(cycle or f"c-{decided_at.isoformat()}", decided_at)
        rec.record(EntryDecision(symbol=sym, outcome=outcome, reason="submitted", session=session,
                                 decision_price=100.0, price_source="dashboard_price",
                                 sizing_source=source, effective_weight=weight,
                                 kelly_target=(weight if kelly is None and source == "kelly" else kelly),
                                 regime_multiplier=regime, sizing_path=path))
        self.eds.write_cycle(rec)

    def entry(self, sym, at, session, price=100.0, snap="auto", **kw):
        """A taken decision at ``at`` and the paper fill half a second later."""
        hold_kw = {k: kw.pop(k) for k in ("qty", "atr") if k in kw}
        self.decide(sym, at, session, **kw)
        self.hold(sym, at + timedelta(milliseconds=500), price=price,
                  snap=(kw.get("weight", 0.03) if snap == "auto" else snap), **hold_kw)

    def cycle(self, now, session, rows=(), started="auto", studies=None, may=lambda: True):
        book = _book({}, now) if session in ("pre", "post") else None
        if started == "auto":
            started = now - timedelta(minutes=1)
        return rsh.run_rule_shadow(
            dashboard_df=_df(*rows), store=self.store, paper_store=self.paper, now=now,
            may_persist=may, market_open=session == "regular", studies=studies or [S6],
            settings_obj=self.live, paper_session=session, quote_book=book,
            cycle_started_at=started, entry_decision_store=self.eds,
        )

    def legs(self, study_id=S6.study_id):
        return self.store.read_frame(study_id=study_id).set_index("arm")

    def sizing(self):
        return self.store.read_sizing(S6.study_id)


# Tue 2026-12-01 regular session: the cycle starts 09:59:30, decides 10:00,
# the fill lands 10:00:00.5, the shadow step runs 10:00:30.
STARTED = et(2026, 12, 1, 9, 59, 30)
DECIDED = et(2026, 12, 1, 10, 0)
SHADOW = et(2026, 12, 1, 10, 0, 30)
PRE_DECIDED = et(2026, 12, 1, 8, 0)
PRE_SHADOW = et(2026, 12, 1, 8, 0, 30)


def _kelly_entry(env, sym="AAPL", weight=0.03, regime=0.8, **kw):
    env.entry(sym, DECIDED, "regular", weight=weight, regime=regime, **kw)
    return env.cycle(SHADOW, "regular", rows=[row(sym, regime=regime)], started=STARTED)


# -- the registry half ---------------------------------------------------------

def test_s6_is_switched_on_with_the_plans_definition():
    """D2 S6 PR 2: the kind is supported and the queue entry's definition is
    the one these tests build (the plan's table)."""
    assert rs.KIND_SIZING == "sizing"
    assert rs.KIND_SIZING in ORIGINAL_SUPPORTED_KINDS
    q = rs.get_queued("s6_sizing")
    assert q.definition == dataclasses.replace(S6, status=rs.STATUS_QUEUED, start_date=None,
                                               activation_controls={})
    assert rs.resolve_queued(q)["reason"] is None


def test_s6_definition_validates():
    rs._validate_study(S6)


@pytest.mark.parametrize("change,msg", [
    ({"arms": {"A": 2.5, "B": 2.0}}, "equal multiples"),
    ({"arms": {"A": 2.5, "B": 2.5, "C": 2.5}}, "exactly arms A"),
    ({"control_setting": "PAPER_PIPELINE_ATR_STOP_MULTIPLE"}, "control setting"),
    ({"reference_equity": None}, "reference_equity"),
    ({"reference_equity": 0.0}, "reference_equity"),
    ({"reference_equity": float("nan")}, "reference_equity"),
    ({"reference_equity": True}, "reference_equity"),
    ({"max_weight_ratio": 0.99}, "max_weight_ratio"),
    ({"max_weight_ratio": None}, "max_weight_ratio"),
    ({"max_weight_ratio": float("inf")}, "max_weight_ratio"),
    ({"baseline_settings": {"MAX_POSITION_WEIGHT": 1.0}}, "baseline_settings"),
    ({"min_effect": 0.005}, "only applies to kind='deferral'"),
    ({"planned_days": 10}, "only applies to kind='entry'"),
])
def test_sizing_validation_rejects(change, msg):
    with pytest.raises(ValueError, match=msg):
        rs._validate_study(dataclasses.replace(S6, **change))


def test_sizing_fields_only_on_sizing_studies():
    for sid in ("s2_atr_stop", "s3_entry_rules"):
        with pytest.raises(ValueError, match="only applies to kind='sizing'"):
            rs._validate_study(dataclasses.replace(rs.get_study(sid), reference_equity=100_000.0))
    s4 = next(q.definition for q in rs.STUDY_QUEUE if q.study_id == "s4_extended_hours_entries")
    s4 = dataclasses.replace(s4, status=rs.STATUS_ACTIVE, start_date=START)
    with pytest.raises(ValueError, match="only applies to kind='sizing'"):
        rs._validate_study(dataclasses.replace(s4, max_weight_ratio=1.25))


def test_identity_has_sizing_keys_not_the_activation_controls_and_other_kinds_unchanged():
    ident = rs.definition_identity(S6)
    assert ident["reference_equity"] == 100_000.0 and ident["max_weight_ratio"] == 1.25
    assert ident["bootstrap_seed"] == 20261127 and ident["kind"] == "sizing"
    assert "activation_controls" not in ident
    assert rs.definition_identity(dataclasses.replace(S6, activation_controls={PROBE: 0.5})) == ident
    s4 = next(q.definition for q in rs.STUDY_QUEUE if q.study_id == "s4_extended_hours_entries")
    for st in (*rs.RULE_STUDIES, s4):
        assert "reference_equity" not in rs.definition_identity(st)
        assert "max_weight_ratio" not in rs.definition_identity(st)
        assert st.reference_equity is None and st.max_weight_ratio is None
        assert dict(st.activation_controls) == {}


def _write_activation(tmp_path, definition, controls):
    d = tmp_path / "rule_studies"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{definition.study_id}_activation.json").write_text(json.dumps({
        "study_id": definition.study_id, "start_date": "2026-11-30",
        "definition_identity": rs.definition_identity(definition), "controls_in_force": controls,
    }), encoding="utf-8")


def test_resolve_queued_carries_the_activation_controls_for_a_sizing_study_only(tmp_path):
    defn = dataclasses.replace(S6, status=rs.STATUS_QUEUED, start_date=None, activation_controls={})
    q = dataclasses.replace(rs.get_queued("s6_sizing"), definition=defn)
    _write_activation(tmp_path, defn, {PROBE: 0.01})
    r = rs.resolve_queued(q, output_dir=tmp_path)
    assert r["state"] == rs.QSTATE_ACTIVE
    assert dict(r["study"].activation_controls) == {PROBE: 0.01}
    assert r["study"].start_date == date(2026, 11, 30)
    s4q = rs.get_queued("s4_extended_hours_entries")
    _write_activation(tmp_path, s4q.definition, {})
    r4 = rs.resolve_queued(s4q, output_dir=tmp_path)
    assert r4["state"] == rs.QSTATE_ACTIVE and dict(r4["study"].activation_controls) == {}


def test_sizing_pause_reasons():
    assert rs.pause_reason(S6, _live()) is None
    assert rs.pause_reason(S6, _live(log=False)) == rs.PAUSE_ENTRY_DECISION_LOG_OFF
    for bad in (None, 0.0, -0.01, float("nan"), True, "0.01"):
        assert rs.pause_reason(S6, _live(probe=bad)) == rs.PAUSE_PROBE_WEIGHT_OFF, bad
    why = rs.pause_reason(S6, _live(probe=0.02))
    assert why.startswith(f"{rs.PAUSE_CONTROL_MISMATCH}:{PROBE}=0.02"), "operator answer 2"
    for ctl in ({}, {PROBE: None}, {PROBE: 0.0}, {PROBE: "x"}):
        assert rs.pause_reason(dataclasses.replace(S6, activation_controls=ctl), _live()) \
            == rs.PAUSE_CONTROL_UNAVAILABLE, ctl
    for bad in (None, float("nan"), 0.0):
        assert rs.pause_reason(S6, _live(mult=bad)) == rs.PAUSE_CONTROL_UNAVAILABLE


def test_sizing_never_pauses_on_the_atr_multiple_or_the_floor_flag():
    assert rs.pause_reason(S6, _live(mult=2.0)) is None, "D1 operator answer 2"
    assert rs.pause_reason(S6, _live(mult=3.5)) is None
    assert rs.pause_reason(S6, _live(floor=False)) is None
    assert rs.pause_reason(S6, _live(floor=None)) is None


def test_promotion_control_keys_are_the_probe_only():
    from execution.rule_study_promotion import control_keys

    # + S5's two adoption keys (D2 S5 PR 3): an S5 adoption defers while S6 is
    # unsettled; S6 never pauses on them (operator N1).
    assert control_keys(S6) == frozenset({PROBE, "PAPER_PIPELINE_TRAILING_STOP_ENABLED",
                                          "PAPER_PIPELINE_TIME_STOP_SESSIONS"})
    assert "PAPER_PIPELINE_ATR_STOP_MULTIPLE" not in control_keys(S6), "S6 never blocks S2"
    assert "PAPER_PIPELINE_ATR_STOP_MULTIPLE" in control_keys(rs.get_study("s2_atr_stop"))


def test_runner_skips_the_kind_while_unsupported(tmp_path, monkeypatch):
    monkeypatch.setattr(rs, "SUPPORTED_KINDS", ORIGINAL_SUPPORTED_KINDS - {rs.KIND_SIZING})
    env = Env(tmp_path)
    out = _kelly_entry(env)
    assert out["unsupported"] == {S6.study_id: rs.KIND_SIZING}
    assert env.store.read_frame().empty and env.sizing().empty


# -- the two legs and their weights --------------------------------------------

def test_kelly_entry_opens_two_legs_and_a_sizing_row(tmp_path):
    env = Env(tmp_path)
    out = _kelly_entry(env, weight=0.03, regime=0.8, price=101.25, qty=4.0, atr=2.0)
    assert out["error"] is None and out["opened"] == 2
    legs = env.legs()
    assert list(legs.index) == ["A", "B"]
    for arm in ("A", "B"):
        leg = legs.loc[arm]
        assert leg["source_entry_price"] == 101.25 and leg["qty"] == 4.0, "the real fill and the real qty"
        assert leg["entry_atr"] == 2.0 and leg["atr_source"] == rsh.ATR_SOURCE_ENTRY_SNAPSHOT
        assert leg["atr_multiple"] == 2.5 and leg["status"] == "open" and leg["market_cap"] == 3e12
    assert legs.loc["A"]["source_entry_ts"] == legs.loc["B"]["source_entry_ts"]
    assert legs.loc["A"]["weight"] == pytest.approx(0.03)
    assert legs.loc["B"]["weight"] == pytest.approx(0.008), "probe x min(regime, 1)"
    sz = env.sizing()
    assert len(sz) == 1
    r = sz.iloc[0]
    assert r["w_a"] == pytest.approx(0.03) and r["w_b"] == pytest.approx(0.01 * 0.8)
    assert r["sizing_source"] == "kelly" and r["kelly_target"] == pytest.approx(0.03)
    assert r["regime_multiplier"] == pytest.approx(0.8) and r["probe_setting"] == 0.01
    assert pd.isna(r["w_b_reason"]) and bool(r["floor_on"]) is True
    assert r["session"] == "regular" and r["decided_at"] == pd.Timestamp(DECIDED)
    assert r["snapshot_weight"] == pytest.approx(0.03) and r["atr_multiple_at_open"] == 2.5
    assert r["sizing_path"] == "aggregate_kelly_5th_pct"
    assert r["source_entry_ts"] == legs.loc["A"]["source_entry_ts"]
    assert int(r["decision_id"]) > 0 and r["decision_cycle_id"] == f"c-{DECIDED.isoformat()}"
    info = out["studies"][S6.study_id]["sizing"]
    assert info["entries_opened"] == 1 and info["divergent_opened"] == 1 and info["error"] is None
    # Idempotent: the next cycle opens nothing more.
    again = env.cycle(SHADOW + timedelta(minutes=5), "regular", rows=[row("AAPL")],
                      started=SHADOW + timedelta(minutes=4))
    assert again["opened"] == 0 and len(env.sizing()) == 1 and len(env.legs()) == 2


def test_regime_above_one_caps_the_probe_at_its_base(tmp_path):
    env = Env(tmp_path)
    _kelly_entry(env, weight=0.004, regime=1.4)
    r = env.sizing().iloc[0]
    assert r["w_b"] == pytest.approx(0.01) and r["w_a"] == pytest.approx(0.004), \
        "reading 3: a positive Kelly Target below the probe still wins live"


@pytest.mark.parametrize("source", ["probe", "probe_floor"])
def test_probe_and_floor_entries_get_w_b_equal_to_w_a(tmp_path, source):
    env = Env(tmp_path)
    env.entry("AAPL", DECIDED, "regular", source=source, weight=0.008, kelly=0.0, regime=0.8)
    out = env.cycle(SHADOW, "regular", rows=[row("AAPL", regime=0.8)], started=STARTED)
    r = env.sizing().iloc[0]
    assert r["w_a"] == r["w_b"] == pytest.approx(0.008) and r["w_b_reason"] == rsh.SIZING_B_PROBE_ENTRY
    assert r["sizing_source"] == source and r["kelly_target"] == 0.0
    assert out["studies"][S6.study_id]["sizing"]["divergent_opened"] == 0
    legs = env.legs()
    assert legs.loc["A"]["weight"] == legs.loc["B"]["weight"]


@pytest.mark.parametrize("kw,reason", [
    ({"regime": 0.0}, "regime_multiplier_not_positive"),
    ({"regime": float("nan")}, "regime_multiplier_not_positive"),
    ({"meta": 0.0}, "meta_label_not_positive"),
    ({"vol": float("nan")}, "vol_unmeasured"),
    ({"vol": 0.0}, "vol_unmeasured"),
])
def test_probe_withheld_on_a_kelly_entry_gives_w_b_zero_with_its_reason(tmp_path, kw, reason):
    env = Env(tmp_path)
    env.entry("AAPL", DECIDED, "regular", weight=0.03)
    env.cycle(SHADOW, "regular", rows=[row("AAPL", **kw)], started=STARTED)
    r = env.sizing().iloc[0]
    assert r["w_b"] == 0.0 and r["w_b_reason"] == reason and r["w_a"] == pytest.approx(0.03)
    legs = env.legs()
    assert set(legs.index) == {"A", "B"} and pd.isna(legs.loc["B"]["weight"]), \
        "the leg's weight is NULL at 0; the sizing row keeps the 0"


def test_dual_momentum_safe_asset_withholds_the_probe(tmp_path):
    env = Env(tmp_path)
    env.entry("SPY", DECIDED, "regular", weight=0.02)
    env.cycle(SHADOW, "regular", rows=[row("SPY", dm="BIL")], started=STARTED)
    r = env.sizing().iloc[0]
    assert r["w_b"] == 0.0 and r["w_b_reason"] == "dual_momentum_safe_asset"


def test_snapshot_mismatch_is_counted_never_used(tmp_path):
    env = Env(tmp_path)
    out = _kelly_entry(env, weight=0.03, snap=0.05)
    r = env.sizing().iloc[0]
    assert r["w_a"] == pytest.approx(0.03) and r["snapshot_weight"] == pytest.approx(0.05)
    assert out["studies"][S6.study_id]["sizing"]["snapshot_mismatches"] == 1


def test_missing_snapshot_weight_is_null_and_not_a_mismatch(tmp_path):
    env = Env(tmp_path)
    out = _kelly_entry(env, snap=None)
    assert pd.isna(env.sizing().iloc[0]["snapshot_weight"])
    assert out["studies"][S6.study_id]["sizing"]["snapshot_mismatches"] == 0


# -- skips ---------------------------------------------------------------------------

def _skips(out):
    return out["studies"][S6.study_id]["skipped"]


def test_unmatched_ambiguous_and_weight_unavailable_are_skipped_and_counted(tmp_path):
    env = Env(tmp_path)
    env.hold("NODEC", DECIDED + timedelta(milliseconds=500))  # no decision row at all
    env.entry("LATE", DECIDED, "regular")
    # A decision AFTER the fill (+1 s slack) is never matched.
    env.decide("AFTER", DECIDED + timedelta(seconds=5), "regular")
    env.hold("AFTER", DECIDED + timedelta(milliseconds=500))
    env.entry("AMBIG", DECIDED, "regular", weight=0.03)
    env.decide("AMBIG", DECIDED, "regular", weight=0.04, cycle="other-cycle")
    env.entry("NOW", DECIDED, "regular", weight=None)
    env.entry("NEG", DECIDED, "regular", weight=-0.01)
    env.entry("SRC", DECIDED, "regular", source=None)
    env.paper.entry_ts.pop("LATE")
    env.hold("LATE", DECIDED - timedelta(days=1))  # entered yesterday: late_open
    rows = [row(s) for s in ("NODEC", "LATE", "AFTER", "AMBIG", "NOW", "NEG", "SRC")]
    out = env.cycle(SHADOW, "regular", rows=rows, started=STARTED)
    assert _skips(out) == {"NODEC": "decision_unmatched", "AFTER": "decision_unmatched",
                           "AMBIG": "decision_ambiguous", "NOW": "weight_unavailable",
                           "NEG": "weight_unavailable", "SRC": "sizing_source_unavailable",
                           "LATE": "late_open"}
    counts = out["studies"][S6.study_id]["sizing"]["skipped"]
    assert counts == {"decision_unmatched": 2, "decision_ambiguous": 1, "weight_unavailable": 2,
                      "sizing_source_unavailable": 1, "late_open": 1}
    assert env.store.read_frame().empty and env.sizing().empty


def test_same_instant_rows_that_agree_are_not_ambiguous(tmp_path):
    env = Env(tmp_path)
    env.entry("AAPL", DECIDED, "regular", weight=0.03)
    env.decide("AAPL", DECIDED, "regular", weight=0.03, cycle="dup-cycle")
    env.cycle(SHADOW, "regular", rows=[row("AAPL")], started=STARTED)
    assert len(env.sizing()) == 1


def test_a_decision_from_an_earlier_cycle_is_late_open(tmp_path):
    """Arm B reads THIS cycle's row: an entry an earlier cycle made (the step
    missed it) is not a clean pair."""
    env = Env(tmp_path)
    env.entry("AAPL", DECIDED, "regular")
    out = env.cycle(SHADOW + timedelta(minutes=10), "regular", rows=[row("AAPL")],
                    started=SHADOW + timedelta(minutes=9))
    assert _skips(out) == {"AAPL": "late_open"} and env.sizing().empty


def test_unknown_cycle_start_skips(tmp_path):
    env = Env(tmp_path)
    env.entry("AAPL", DECIDED, "regular")
    out = env.cycle(SHADOW, "regular", rows=[row("AAPL")], started=None)
    assert _skips(out) == {"AAPL": "cycle_start_unknown"} and env.sizing().empty


def test_a_regular_entry_seen_first_in_the_post_session_is_late_open(tmp_path):
    env = Env(tmp_path)
    env.entry("AAPL", DECIDED, "regular")
    now = et(2026, 12, 1, 16, 5)
    out = env.cycle(now, "post", rows=[row("AAPL")], started=now - timedelta(minutes=1))
    assert _skips(out) == {"AAPL": "late_open"}


def test_a_decision_session_other_than_the_cycles_is_ambiguous(tmp_path):
    env = Env(tmp_path)
    env.decide("AAPL", DECIDED, "pre")
    env.hold("AAPL", DECIDED + timedelta(milliseconds=500))
    out = env.cycle(SHADOW, "regular", rows=[row("AAPL")], started=STARTED)
    assert _skips(out) == {"AAPL": "decision_ambiguous"}


def test_a_kelly_entry_without_a_row_is_skipped_never_a_guessed_withhold(tmp_path):
    env = Env(tmp_path)
    env.entry("AAPL", DECIDED, "regular")
    out = env.cycle(SHADOW, "regular", rows=[row("MSFT")], started=STARTED)
    assert _skips(out) == {"AAPL": "row_unavailable"} and env.sizing().empty


def test_a_probe_entry_without_a_row_still_pairs(tmp_path):
    env = Env(tmp_path)
    env.entry("AAPL", DECIDED, "regular", source="probe", weight=0.01, kelly=0.0)
    env.cycle(SHADOW, "regular", rows=[row("MSFT")], started=STARTED)
    r = env.sizing().iloc[0]
    assert r["w_b"] == r["w_a"] == 0.01 and pd.isna(env.legs().loc["A"]["market_cap"])


def test_entry_before_the_start_date_gets_nothing(tmp_path):
    env = Env(tmp_path)
    env.entry("AAPL", DECIDED, "regular")
    out = env.cycle(SHADOW, "regular", rows=[row("AAPL")], started=STARTED,
                    studies=[dataclasses.replace(S6, start_date=date(2026, 12, 2))])
    assert out["studies"][S6.study_id]["skipped"] == {} and env.sizing().empty


def test_decisions_are_read_only_when_there_is_a_candidate(tmp_path):
    env = Env(tmp_path)
    calls = []

    class Spy:
        def taken_decisions(self, *a, **k):
            calls.append(a)
            return env.eds.taken_decisions(*a, **k)

    rsh.run_rule_shadow(dashboard_df=_df(row("AAPL")), store=env.store, paper_store=env.paper, now=SHADOW,
                        may_persist=lambda: True, market_open=True, studies=[S6], settings_obj=env.live,
                        paper_session="regular", cycle_started_at=STARTED, entry_decision_store=Spy())
    assert calls == []
    env.entry("AAPL", DECIDED, "regular")
    env.entry("MSFT", DECIDED, "regular")
    rsh.run_rule_shadow(dashboard_df=_df(row("AAPL"), row("MSFT")), store=env.store, paper_store=env.paper,
                        now=SHADOW, may_persist=lambda: True, market_open=True, studies=[S6],
                        settings_obj=env.live, paper_session="regular", cycle_started_at=STARTED,
                        entry_decision_store=Spy())
    assert calls == [("2026-12-01", ["AAPL", "MSFT"])], "ONE query for every candidate"


# -- extended sessions --------------------------------------------------------------

@pytest.mark.parametrize("session,decided", [
    ("pre", et(2026, 12, 1, 8, 0)),
    ("post", et(2026, 12, 1, 17, 0)),
])
def test_extended_session_entries_pair_in_their_own_session(tmp_path, session, decided):
    env = Env(tmp_path)
    env.entry("AAPL", decided, session, weight=0.02)
    out = env.cycle(decided + timedelta(seconds=30), session, rows=[row("AAPL", regime=0.5)],
                    started=decided - timedelta(seconds=30))
    assert out["error"] is None
    r = env.sizing().iloc[0]
    assert r["session"] == session and r["w_a"] == pytest.approx(0.02) and r["w_b"] == pytest.approx(0.005)
    assert set(env.legs().index) == {"A", "B"}


def test_a_pre_entry_seen_first_in_the_regular_session_is_late_open(tmp_path):
    env = Env(tmp_path)
    env.entry("AAPL", PRE_DECIDED, "pre")
    out = env.cycle(SHADOW, "regular", rows=[row("AAPL")], started=STARTED)
    assert _skips(out) == {"AAPL": "late_open"}


# -- pauses ---------------------------------------------------------------------------

@pytest.mark.parametrize("live,why", [
    (_live(probe=0.02), rs.PAUSE_CONTROL_MISMATCH),
    (_live(probe=0.0), rs.PAUSE_PROBE_WEIGHT_OFF),
    (_live(log=False), rs.PAUSE_ENTRY_DECISION_LOG_OFF),
    (_live(mult=None), rs.PAUSE_CONTROL_UNAVAILABLE),
])
def test_a_paused_study_opens_nothing(tmp_path, live, why):
    env = Env(tmp_path, live=live)
    out = _kelly_entry(env)
    assert out["paused"][S6.study_id].startswith(why)
    assert env.store.read_frame().empty and env.sizing().empty


def test_flat_probe_sizing_on_by_hand_pauses_s6_instead_of_skipping_silently(tmp_path):
    """Batch review 11: with PAPER_PIPELINE_FLAT_PROBE_SIZING on, every new
    entry logs sizing_source="flat_probe" (no Kelly-sized arm A). S6 used to
    show active while skipping each one as sizing_source_unavailable; it now
    pauses with its own reason, after the existing checks."""
    live = _live()
    live.PAPER_PIPELINE_FLAT_PROBE_SIZING = True
    assert rs.PAUSE_FLAT_PROBE_SIZING_ON == "flat_probe_sizing_on"
    assert rs.pause_reason(S6, live) == rs.PAUSE_FLAT_PROBE_SIZING_ON
    assert rs.is_paused(S6, live)
    # The earlier checks still come first.
    live.ENTRY_DECISION_LOG_ENABLED = False
    assert rs.pause_reason(S6, live) == rs.PAUSE_ENTRY_DECISION_LOG_OFF
    for off in (False, None, "true", 1):
        other = _live()
        other.PAPER_PIPELINE_FLAT_PROBE_SIZING = off
        assert rs.pause_reason(S6, other) is None, off
    # Other kinds never read it.
    live = _live()
    live.PAPER_PIPELINE_FLAT_PROBE_SIZING = True
    s4 = dataclasses.replace(next(q.definition for q in rs.STUDY_QUEUE if q.study_id == "s4_extended_hours_entries"),
                             status=rs.STATUS_ACTIVE, start_date=S6.start_date)
    assert rs.pause_reason(s4, live) is None
    env = Env(tmp_path, live=live)
    env.entry("AAPL", DECIDED, "regular", source="flat_probe", weight=0.01)
    out = env.cycle(SHADOW, "regular", rows=[row("AAPL")], started=STARTED)
    assert out["paused"][S6.study_id] == rs.PAUSE_FLAT_PROBE_SIZING_ON
    assert env.store.read_frame().empty and env.sizing().empty


def test_no_new_s6_legs_after_the_hard_stop(tmp_path):
    """Batch review 11: from 00:00 ET on start + 26 weeks S6 opens nothing
    (its read's cohort ends there); before it, it collects as usual."""
    late = dataclasses.replace(S6, start_date=DECIDED.astimezone(ET).date() - timedelta(weeks=26))
    assert rs.hard_stop_date(late) == DECIDED.astimezone(ET).date()
    env = Env(tmp_path)
    env.entry("AAPL", DECIDED, "regular", weight=0.03)
    out = env.cycle(SHADOW, "regular", rows=[row("AAPL")], started=STARTED, studies=[late])
    assert out["hard_stopped"] == {S6.study_id: rsh.HARD_STOP_REACHED}
    assert env.store.read_frame().empty and env.sizing().empty
    before = dataclasses.replace(late, start_date=late.start_date + timedelta(days=1))
    out = env.cycle(SHADOW, "regular", rows=[row("AAPL")], started=STARTED, studies=[before])
    assert out["hard_stopped"] == {} and len(env.sizing()) == 1


def test_an_atr_change_does_not_pause_and_moves_s6_stops_but_not_s2s(tmp_path):
    s2 = rs.get_study("s2_atr_stop")
    env = Env(tmp_path)
    env.entry("AAPL", DECIDED, "regular", price=100.0, atr=2.0)
    env.cycle(SHADOW, "regular", rows=[row("AAPL")], started=STARTED, studies=[s2, S6])
    assert set(env.legs(s2.study_id).index) == {"A", "B", "C"}
    env.live.PAPER_PIPELINE_ATR_STOP_MULTIPLE = 2.0
    later = SHADOW + timedelta(hours=1)
    out = env.cycle(later, "regular", rows=[row("AAPL", sig="HOLD", px=95.5)],
                    started=later - timedelta(minutes=1), studies=[s2, S6])
    assert S6.study_id not in out["paused"] and s2.study_id in out["paused"]
    s6 = env.legs()
    for arm in ("A", "B"):
        assert s6.loc[arm]["status"] == "closed" and s6.loc[arm]["close_reason"] == "stop_atr"
        assert s6.loc[arm]["atr_multiple"] == 2.5, "the multiple at open stays recorded"
    assert s6.loc["A"]["net_ret"] == s6.loc["B"]["net_ret"], "the same qty: the same return"
    s2legs = env.legs(s2.study_id)
    assert s2legs.loc["A"]["status"] == "open" and s2legs.loc["B"]["status"] == "closed"


def test_unreadable_live_multiple_skips_the_stop_but_not_signal_exits(tmp_path):
    env = Env(tmp_path)
    env.entry("AAPL", DECIDED, "regular")
    env.entry("MSFT", DECIDED, "regular")
    env.cycle(SHADOW, "regular", rows=[row("AAPL"), row("MSFT")], started=STARTED)
    env.live.PAPER_PIPELINE_ATR_STOP_MULTIPLE = None
    later = SHADOW + timedelta(hours=1)
    env.cycle(later, "regular", rows=[row("AAPL", sig="HOLD", px=50.0), row("MSFT", sig="SELL", px=99.0)],
              started=later - timedelta(minutes=1))
    legs = env.store.read_frame(study_id=S6.study_id)
    assert set(legs[legs["symbol"] == "AAPL"]["status"]) == {"open"}, "no stop at an unknown multiple"
    msft = legs[legs["symbol"] == "MSFT"]
    assert set(msft["status"]) == {"closed"} and set(msft["close_reason"]) == {"signal_sell"}


def test_holding_days_count_from_the_real_entry_on_both_legs(tmp_path):
    env = Env(tmp_path)
    _kelly_entry(env)
    close_at = SHADOW + timedelta(days=1)
    env.cycle(close_at, "regular", rows=[row("AAPL", sig="SELL", px=103.0)],
              started=close_at - timedelta(minutes=1))
    legs = env.legs()
    want = (close_at - (DECIDED + timedelta(milliseconds=500))).total_seconds() / 86400.0
    assert legs.loc["A"]["holding_days"] == pytest.approx(want) == legs.loc["B"]["holding_days"]
    assert legs.loc["A"]["net_ret"] == legs.loc["B"]["net_ret"]


# -- gates -----------------------------------------------------------------------------

def test_legs_and_sizing_row_are_one_transaction(tmp_path, monkeypatch):
    env = Env(tmp_path)
    env.entry("AAPL", DECIDED, "regular")
    real = RuleShadowStore._insert_ignore

    def boom(self, conn, table, values, key_cols):
        if table.name == "rule_shadow_sizing":
            raise RuntimeError("disk full")
        return real(self, conn, table, values, key_cols)

    monkeypatch.setattr(RuleShadowStore, "_insert_ignore", boom)
    out = env.cycle(SHADOW, "regular", rows=[row("AAPL")], started=STARTED)
    assert "disk full" in out["studies"][S6.study_id]["sizing"]["error"]
    assert env.store.read_frame().empty, "no leg without its weights"
    assert env.store.read_sizing(S6.study_id).empty


def test_persist_block_writes_nothing_half(tmp_path):
    env = Env(tmp_path)
    env.entry("AAPL", DECIDED, "regular")
    env.entry("MSFT", DECIDED, "regular")
    out = env.cycle(SHADOW, "regular", rows=[row("AAPL"), row("MSFT")], started=STARTED, may=lambda: False)
    assert out["persist_blocked"] and env.store.read_frame().empty and env.sizing().empty


def test_synthetic_cycle_writes_nothing(monkeypatch):
    import asyncio

    from pipeline import production_steps as ps
    from pipeline.synthetic_gate import SYNTHETIC_FLAG_KEY
    from settings import settings
    from tests.test_rule_shadow_step import _ctx

    called = []
    monkeypatch.setattr(rsh, "run_rule_shadow", lambda **kw: called.append(kw) or {})
    monkeypatch.setattr(settings, "RULE_STUDIES_ENABLED", True)
    ctx = _ctx(dashboard_df=_df(row("AAPL")))
    ctx.context_extras[SYNTHETIC_FLAG_KEY] = True
    asyncio.run(ps.RuleShadowStep().run(ctx))
    assert called == []


def test_settling_stops_new_legs_and_open_legs_still_exit(tmp_path, monkeypatch):
    env = Env(tmp_path)
    _kelly_entry(env)
    env.entry("MSFT", DECIDED + timedelta(minutes=10), "regular")
    monkeypatch.setattr(rsh, "_settling", lambda study: True)
    later = DECIDED + timedelta(minutes=10, seconds=30)
    out = env.cycle(later, "regular", rows=[row("AAPL", sig="SELL", px=101.0), row("MSFT")],
                    started=later - timedelta(minutes=1))
    assert out["settling"] == {S6.study_id: rsh.SETTLING_READ_FROZEN}
    assert set(env.sizing()["symbol"]) == {"AAPL"}
    assert set(env.legs()["status"]) == {"closed"}, "open legs still exit"


# -- interactions --------------------------------------------------------------------------

def test_mixed_s2_s3_s4_s6_cycle(tmp_path):
    s2, s3 = rs.get_study("s2_atr_stop"), rs.get_study("s3_entry_rules")
    s4 = dataclasses.replace(next(q.definition for q in rs.STUDY_QUEUE if q.study_id == "s4_extended_hours_entries"),
                             status=rs.STATUS_ACTIVE, start_date=START)
    studies = [s2, s3, s4, S6]
    env = Env(tmp_path)
    # A pre entry: S2 (3 legs), S4 (arm A + a pending deferral), S6 (A + B).
    env.entry("AAPL", PRE_DECIDED, "pre")
    out = env.cycle(PRE_SHADOW, "pre", rows=[row("AAPL")], started=PRE_DECIDED - timedelta(seconds=30),
                    studies=studies)
    assert out["error"] is None
    assert len(env.store.read_frame(study_id=s2.study_id)) == 3
    assert env.store.read_frame(study_id=s3.study_id).empty
    assert list(env.legs(s4.study_id).index) == ["A"] and len(env.store.read_deferrals(s4.study_id)) == 1
    assert list(env.legs().index) == ["A", "B"] and len(env.sizing()) == 1
    # A regular entry: S2 and S6 pair it, S4 does not.
    env.entry("MSFT", DECIDED, "regular", weight=0.02)
    out = env.cycle(SHADOW, "regular", rows=[row("AAPL"), row("MSFT", regime=0.5)], started=STARTED,
                    studies=studies)
    assert out["error"] is None
    assert len(env.store.read_frame(study_id=s2.study_id)) == 6
    assert set(env.store.read_frame(study_id=s4.study_id)["symbol"]) == {"AAPL"}
    sz = env.sizing().set_index("symbol")
    assert set(sz.index) == {"AAPL", "MSFT"} and sz.loc["MSFT", "w_b"] == pytest.approx(0.005)
    assert env.store.read_sizing(s2.study_id).empty and env.store.read_deferrals(S6.study_id).empty
    s2legs = env.store.read_frame(study_id=s2.study_id)
    assert s2legs["weight"].isna().all(), "S2's legs are unchanged (no weight)"


def test_s4_matching_is_unchanged_by_the_shared_matcher(tmp_path):
    """The factored-out matcher keeps S4's rule: the latest taken row at or
    before entry + 1 s; a later one is never matched."""
    decisions = rsh._prepare_decisions(pd.DataFrame({
        "symbol": ["aapl", "AAPL", "AAPL"],
        "decided_at": [DECIDED - timedelta(minutes=5), DECIDED, DECIDED + timedelta(seconds=2)],
        "session": ["regular", "regular", "regular"],
    }))
    top = rsh._match_taken_decision(decisions, "AAPL", DECIDED + timedelta(milliseconds=500))
    assert list(top["_at"]) == [pd.Timestamp(DECIDED)]
    assert rsh._match_taken_decision(decisions, "AAPL", DECIDED - timedelta(minutes=10)) is None
    assert rsh._match_taken_decision(decisions, "MSFT", DECIDED) is None
    assert rsh._match_taken_decision(rsh._prepare_decisions(None), "AAPL", DECIDED) is None


def test_no_paper_account_or_transactions_write(tmp_path):
    from transactions_store import TransactionsStore

    env = Env(tmp_path)
    _kelly_entry(env)
    close_at = SHADOW + timedelta(days=1)
    env.cycle(close_at, "regular", rows=[row("AAPL", sig="SELL", px=103.0)],
              started=close_at - timedelta(minutes=1))
    assert env.paper.writes == 0
    ts = TransactionsStore()
    assert ts.closed_trades_df().empty and ts.open_trades_df().empty, "never a Kelly-sample trade"


def test_the_s6_path_never_imports_kelly_or_the_transactions_store():
    """No lookahead by construction: S6 copies the weight live sizing logged
    that cycle and never computes a Kelly weight itself."""
    import execution.paper_probe as pp

    for mod in (rsh, pp):
        tree = ast.parse(inspect.getsource(mod))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
                imported.update(f"{node.module}.{a.name}" for a in node.names)
            elif isinstance(node, ast.Import):
                imported.update(a.name for a in node.names)
        for banned in ("sizing.kelly", "sizing", "transactions_store", "main_orchestrator",
                       "strategy_engine"):
            assert not any(i == banned or i.startswith(banned + ".") for i in imported), (mod.__name__, banned)


# -- no lookahead (perturbation) --------------------------------------------------------

_STORED = ("w_a", "w_b", "kelly_target", "probe_setting", "regime_multiplier", "sizing_source", "w_b_reason")


def _stored(env):
    r = env.sizing().set_index("symbol").loc["AAPL"]
    legs = env.legs()
    vals = [r[c] for c in _STORED] + [legs.loc["A"]["weight"], legs.loc["B"]["weight"]]
    return [float(v).hex() if isinstance(v, float) else v for v in vals]


def _scenario(path, *, extra_trades=False, later_decisions=False, perturb_later=False):
    from transactions_store import TransactionsStore

    env = Env(path)
    env.entry("AAPL", DECIDED, "regular", weight=0.03, regime=0.8)
    if later_decisions:
        # Decision rows dated after entry_ts + 1 s (another cycle, other weights).
        env.decide("AAPL", DECIDED + timedelta(seconds=2), "regular", weight=0.09, regime=0.1, cycle="later-1")
        env.decide("AAPL", DECIDED + timedelta(minutes=5), "regular", source="probe", weight=0.01,
                   cycle="later-2")
    if extra_trades:
        ts = TransactionsStore()
        for i in range(40):
            tid = ts.record_trade("ZZZ", "buy", datetime(2026, 11, 1, tzinfo=timezone.utc), 10.0, 1.0,
                                  strategy="main_pipeline")
            ts.close_trade(tid, datetime(2026, 11, 2, tzinfo=timezone.utc), 12.0 if i % 2 else 9.0)
    env.cycle(SHADOW, "regular", rows=[row("AAPL", regime=0.8, kelly=0.03)], started=STARTED)
    if perturb_later:
        env.live.PAPER_PIPELINE_PROBE_WEIGHT = 0.05
    for k in range(1, 4):
        t = SHADOW + timedelta(hours=k)
        r = row("AAPL", sig="HOLD", regime=0.3 if perturb_later else 0.8, kelly=0.2 if perturb_later else 0.03)
        env.cycle(t, "regular", rows=[r], started=t - timedelta(minutes=1))
    return _stored(env)


def test_no_lookahead_closed_trades_added(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    assert _scenario(tmp_path / "a") == _scenario(tmp_path / "b", extra_trades=True)


def test_no_lookahead_later_decision_rows(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    assert _scenario(tmp_path / "a") == _scenario(tmp_path / "b", later_decisions=True)


def test_no_lookahead_later_cycles_kelly_regime_and_probe(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    base = _scenario(tmp_path / "a")
    assert base == _scenario(tmp_path / "b", perturb_later=True)
    assert base[:2] == [(0.03).hex(), (0.01 * 0.8).hex()]
