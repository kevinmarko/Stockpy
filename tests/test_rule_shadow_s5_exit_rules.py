"""Rule study S5 (trailing stop and time stop) collection: the exit-rules kind
in the shadow ledger (study automation D2 S5 PR 1,
``.claude/study_automation_d2_s5_implementation_plan.md`` sections 2, 3 and 8).

PR 1 kept S5 unactivatable, so these tests build the plan's definition
themselves (``s5_definition``, the plan's section 2.2 table); D2 S5 PR 2 moved
it into ``STUDY_QUEUE[2].definition`` unchanged (pinned equal) and added the
kind to ``SUPPORTED_KINDS``. Real stores on a temp SQLite file; a
real ``ExtendedQuoteBook`` over an injected fetch for the extended cycles; the
real NYSE calendar.

Prices: entry 100, entry-snapshot ATR 2 (the dashboard row's ATR is 9.9, so a
test that used it would see a different level), k_act 2.5 -> A's fixed level
95, B's trailing level = mark - 5.
"""
from __future__ import annotations

import dataclasses
import random
from datetime import date, datetime, timedelta, timezone
from types import MappingProxyType, SimpleNamespace
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from data.entry_decision_store import EntryDecision, EntryDecisionRecorder, EntryDecisionStore
from data.rule_shadow_store import RuleShadowStore
from execution import rule_shadow as rsh
from execution import rule_studies as rs
from execution.extended_quotes import ExtendedQuoteBook
from execution.paper_entry_rules import time_stop_due
from tests.test_rule_shadow import FakePaperStore

ET = ZoneInfo("America/New_York")
#: The real registry's value, read at import (before the autouse patch).
ORIGINAL_SUPPORTED_KINDS = rs.SUPPORTED_KINDS
START = date(2026, 11, 23)  # a Monday: the (test) activation start date
ATR_KEY = "PAPER_PIPELINE_ATR_STOP_MULTIPLE"
STATE = ("high_water_price", "high_water_at", "high_water_guard_skips", "time_stop_due_date",
         "time_stop_wait_cycles", "exit_session")


def et(y, m, d, h, mi=0, s=0):
    return datetime(y, m, d, h, mi, s, tzinfo=ET).astimezone(timezone.utc)


def s5_definition(**kw):
    """The plan's S5 definition (section 2.2), as queued (unresolved)."""
    return rs.RuleStudy(
        study_id="s5_exit_rules",
        title="S5: trailing stop and time stop against the 2.5x ATR stop",
        doc_path="docs/experiments/s5_exit_rules.md",
        start_date=None,
        status=rs.STATUS_QUEUED,
        kind=rs.KIND_EXIT_RULES,
        arms={"A": 2.5, "B": 2.5, "C": 2.5},
        multiple_at_activation=True,
        exit_profiles={"A": rs.ExitArmProfile(), "B": rs.ExitArmProfile(trailing=True),
                       "C": rs.ExitArmProfile(time_stop_sessions=20)},
        control_arm="A",
        control_setting=ATR_KEY,
        planned_entries=120,
        min_divergent=25,
        hard_stop_weeks=30,
        min_shadow_agreement=0.90,
        min_comparable_closes=10,
        one_sided_alpha=0.025,
        bootstrap_draws=10_000,
        bootstrap_seed=20261127,
        extra=MappingProxyType({"record_settings": (
            "PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED", "RULE_STUDY_MAX_UNIVERSE_SYMBOLS",
            "PAPER_PIPELINE_TRAILING_STOP_ENABLED", "PAPER_PIPELINE_TIME_STOP_SESSIONS")}),
        **kw,
    )


def resolved(k_act=2.5, **kw):
    """The definition as ``resolve_queued`` returns it at activation with k_act."""
    d = s5_definition()
    return dataclasses.replace(d, status=rs.STATUS_ACTIVE, start_date=START,
                               arms={a: k_act for a in d.arms}, activation_controls={ATR_KEY: k_act}, **kw)


S5 = resolved()


@pytest.fixture(autouse=True)
def _exit_rules_supported(monkeypatch):
    # PR 1 ran these tests with the kind patched in; since PR 2 it is supported (a no-op).
    monkeypatch.setattr(rs, "SUPPORTED_KINDS", rs.SUPPORTED_KINDS | {rs.KIND_EXIT_RULES})


def _live(mult=2.5, old_quote=True):
    return SimpleNamespace(PAPER_PIPELINE_ATR_STOP_MULTIPLE=mult, PAPER_PIPELINE_PROBE_WEIGHT=0.01,
                           ENTRY_DECISION_LOG_ENABLED=True, PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY=True,
                           MARKET_DATA_BARS_TTL_SECONDS=900, DUAL_MOMENTUM_SAFE_ASSET="BIL",
                           DUAL_MOMENTUM_RISKY_ASSETS=["SPY", "VEU"], PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS=5,
                           PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED=old_quote)


def row(sym="AAPL", sig="HOLD", px=100.0, atr=9.9, mcap=3e12, regime=1.0):
    return {"Symbol": sym, "Action Signal": sig, "Action_Signal_Pre_Macro": sig, "Price": px, "ATR": atr,
            "Market Cap": mcap, "Regime_Multiplier": regime, "Meta_Label_Composite": 1.0, "GARCH_Vol": 0.2,
            "DualMomentum_Signal": "", "Kelly Target": 0.0}


def _df(*rows):
    return pd.DataFrame(list(rows)) if rows else pd.DataFrame(columns=["Symbol", "Action Signal", "Price"])


def _quote(bid, now, *, age_s=20.0, spread=0.05):
    ts = now - timedelta(seconds=age_s)
    return [{"symbol": "X", "bidPrice": bid, "askPrice": bid + spread, "bidSize": 100, "askSize": 100,
             "timestamp": int(ts.timestamp() * 1000)}]


def _book(quotes, now):
    def fetch(sym):
        q = quotes.get(sym)
        return q(now) if callable(q) else (q if q is not None else [])

    return ExtendedQuoteBook(fetch=fetch, clock=lambda: now, max_age_seconds=300, max_spread_bps=75,
                             max_exit_spread_bps=300, stop_check_max_age_seconds=7200,
                             stop_check_max_spread_bps=500)


class Env:
    def __init__(self, tmp_path, live=None, name="s5.db"):
        url = f"sqlite:///{tmp_path / name}"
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

    def decide(self, sym, decided_at, session, weight=0.03):
        rec = EntryDecisionRecorder(f"c-{decided_at.isoformat()}", decided_at)
        rec.record(EntryDecision(symbol=sym, outcome="taken", reason="submitted", session=session,
                                 decision_price=100.0, price_source="dashboard_price", sizing_source="kelly",
                                 effective_weight=weight, kelly_target=weight, regime_multiplier=1.0,
                                 sizing_path="aggregate_kelly_5th_pct"))
        self.eds.write_cycle(rec)

    def entry(self, sym, at, session="regular", price=100.0, atr=2.0, log=False):
        """The paper fill at ``at`` (and, with ``log``, its taken decision 0.5 s before)."""
        if log:
            self.decide(sym, at - timedelta(milliseconds=500), session)
        self.hold(sym, at, price=price, atr=atr)

    def cycle(self, now, session="regular", rows=(), studies=None, may=lambda: True, quotes=None,
              main_ext=None, cycle_id=None, started=None, entry_candidates=None, allow_error=False):
        book = _book(quotes or {}, now) if session in ("pre", "post") else None
        kw = {} if main_ext is None else {"main_ext_quotes": main_ext}
        if entry_candidates is not None:
            kw["entry_candidates"] = entry_candidates
        out = rsh.run_rule_shadow(
            dashboard_df=_df(*rows), store=self.store, paper_store=self.paper, now=now, may_persist=may,
            market_open=session == "regular", studies=studies or [S5], settings_obj=self.live,
            paper_session=session, quote_book=book, entry_decision_store=self.eds, cycle_id=cycle_id,
            cycle_started_at=started or (now - timedelta(minutes=1)), **kw,
        )
        # The runner never raises: a failure would hide in "error" and make a
        # "nothing changed" assertion pass for the wrong reason.
        assert allow_error or out["error"] is None, out["error"]
        for sid, info in out["studies"].items():
            assert allow_error or not (info.get("exit_rules") or {}).get("error"), (sid, info)
        return out

    def legs(self, sid=S5.study_id, sym=None):
        df = self.store.read_frame(study_id=sid)
        if sym is not None:
            df = df[df["symbol"] == sym]
        return df.set_index("arm")


# Tue 2026-12-01: entry 10:00 ET, the shadow step 10:00:30. Its 20th session is
# 2026-12-30 (Christmas skipped, the 12-24 half day counted).
ENTRY = et(2026, 12, 1, 10, 0)
SHADOW = et(2026, 12, 1, 10, 0, 30)
DUE = date(2026, 12, 30)


def day(d, h=11, mi=0):
    return et(d.year, d.month, d.day, h, mi)


def _open(env, sym="AAPL", px=100.0, atr=2.0, at=ENTRY, shadow=SHADOW, studies=None):
    env.entry(sym, at, price=px, atr=atr)
    return env.cycle(shadow, rows=[row(sym, px=px)], studies=studies)


# -- the registry half ---------------------------------------------------------

def test_s5_is_switched_on_in_pr2_with_this_files_definition():
    # PR 1 kept S5 collection_not_built; D2 S5 PR 2 adds the kind and moves
    # this file's definition into the registry unchanged.
    assert rs.KIND_EXIT_RULES == "exit_rules"
    assert rs.KIND_EXIT_RULES in ORIGINAL_SUPPORTED_KINDS
    q = rs.get_queued("s5_exit_rules")
    assert q.definition == s5_definition() and q.waits_for == ()  # no waits_for since 2026-11-30


def test_s5_definition_validates_and_its_resolved_form_too():
    rs._validate_study(dataclasses.replace(s5_definition(), status=rs.STATUS_ACTIVE, start_date=START))
    rs._validate_study(S5)
    rs._validate_study(resolved(2.0))


@pytest.mark.parametrize("change,msg", [
    ({"arms": {"A": 2.5, "B": 2.5}}, "exactly arms A"),
    ({"arms": {"A": 2.5, "B": 2.0, "C": 2.5}}, "equal multiples"),
    ({"control_setting": "PAPER_PIPELINE_PROBE_WEIGHT"}, "control setting"),
    ({"exit_profiles": {"A": rs.ExitArmProfile(), "B": rs.ExitArmProfile(trailing=True)}}, "cover exactly"),
    ({"exit_profiles": {"A": rs.ExitArmProfile(trailing=True), "B": rs.ExitArmProfile(trailing=True),
                        "C": rs.ExitArmProfile(time_stop_sessions=20)}}, "control arm's exit profile"),
    ({"exit_profiles": {"A": rs.ExitArmProfile(), "B": rs.ExitArmProfile(trailing=True, time_stop_sessions=20),
                        "C": rs.ExitArmProfile(time_stop_sessions=20)}}, "exactly one exit rule"),
    ({"exit_profiles": {"A": rs.ExitArmProfile(), "B": rs.ExitArmProfile(),
                        "C": rs.ExitArmProfile(time_stop_sessions=20)}}, "exactly one exit rule"),
    ({"exit_profiles": {"A": rs.ExitArmProfile(), "B": rs.ExitArmProfile(trailing=True),
                        "C": rs.ExitArmProfile(time_stop_sessions=0)}}, "time_stop_sessions"),
    ({"exit_profiles": {"A": rs.ExitArmProfile(), "B": rs.ExitArmProfile(trailing=True),
                        "C": rs.ExitArmProfile(time_stop_sessions=True)}}, "time_stop_sessions"),
    ({"exit_profiles": {"A": rs.ExitArmProfile(), "B": rs.ExitArmProfile(trailing=1),
                        "C": rs.ExitArmProfile(time_stop_sessions=20)}}, "trailing must be a bool"),
    ({"multiple_at_activation": 1}, "multiple_at_activation must be a bool"),
    ({"baseline_settings": {"MAX_POSITION_WEIGHT": 1.0}}, "baseline_settings"),
    ({"min_effect": 0.005}, "only applies to kind='deferral'"),
    ({"reference_equity": 1.0}, "only applies to kind='sizing'"),
    ({"planned_days": 60}, "only applies to kind='entry'"),
])
def test_s5_validation_refuses(change, msg):
    with pytest.raises(ValueError, match=msg):
        rs._validate_study(dataclasses.replace(S5, **change))


@pytest.mark.parametrize("change", [{"exit_profiles": {"A": rs.ExitArmProfile()}},
                                    {"multiple_at_activation": True}])
def test_exit_rules_fields_are_refused_on_every_other_kind(change):
    s2 = rs.get_study("s2_atr_stop")
    with pytest.raises(ValueError, match="only appl"):
        rs._validate_study(dataclasses.replace(s2, **change))


def test_identity_adds_the_exit_rules_keys_for_this_kind_only():
    ident = rs.definition_identity(s5_definition())
    assert ident["exit_profiles"] == {"A": {"trailing": False, "time_stop_sessions": None},
                                      "B": {"trailing": True, "time_stop_sessions": None},
                                      "C": {"trailing": False, "time_stop_sessions": 20}}
    assert ident["multiple_at_activation"] is True and ident["kind"] == "exit_rules"
    assert ident["arms"] == {"A": 2.5, "B": 2.5, "C": 2.5}, "nominal arms, not k_act"
    for st in (*rs.RULE_STUDIES, rs.STUDY_QUEUE[0].definition, rs.STUDY_QUEUE[1].definition):
        other = rs.definition_identity(st)
        assert "exit_profiles" not in other and "multiple_at_activation" not in other


#: sha256 of json.dumps(definition_identity(st), sort_keys=True) on origin/main
#: 489eaa98 (computed from that commit's execution/rule_studies.py).
ORIGIN_MAIN_IDENTITY_SHA = {
    "s2_atr_stop": "d1683c2fb097d4632feecb4a3016ffd4c3caad974714db98e2acb61b43df7910",
    "s3_entry_rules": "6c2e3656ec18e1925f7688e669d34352a3f30946e00cea07f4a36d4fd8ae278d",
    "s4_extended_hours_entries": "819149667f9a7d4a7851c4cf414acd8b5c95edc760c834a89c2893158161ade8",
    "s6_sizing": "cea13509efabf4e7b62711c61fc9fb8c97514bf69d0bf2672945cb11ebfac1a3",
}


def test_s2_s3_s4_s6_identities_are_byte_identical_to_origin_main():
    import hashlib
    import json

    for st in (*rs.RULE_STUDIES, rs.STUDY_QUEUE[0].definition, rs.STUDY_QUEUE[1].definition):
        got = hashlib.sha256(json.dumps(rs.definition_identity(st), sort_keys=True).encode()).hexdigest()
        assert got == ORIGIN_MAIN_IDENTITY_SHA[st.study_id], st.study_id


# -- resolve_queued: the multiple in force at activation (operator answer 1) -----

def _record(tmp_path, defn, controls):
    path = rs.activation_path(defn.study_id, tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    rec = {"study_id": defn.study_id, "start_date": START.isoformat(),
           "definition_identity": rs.definition_identity(defn)}
    if controls is not ...:
        rec["controls_in_force"] = controls
    import json

    path.write_text(json.dumps(rec), encoding="utf-8")
    return rs.QueuedStudy(study_id=defn.study_id, title=defn.title, doc_path=defn.doc_path, position=3,
                          registered_on=date(2026, 11, 27), waits_for=("s2_atr_stop",), definition=defn)


@pytest.mark.parametrize("k_act", [2.0, 2.5, 3.5])
def test_resolve_takes_k_act_for_every_arm(tmp_path, k_act):
    q = _record(tmp_path, s5_definition(), {ATR_KEY: k_act})
    r = rs.resolve_queued(q, tmp_path)
    assert r["state"] == rs.QSTATE_ACTIVE, r["reason"]
    st = r["study"]
    assert dict(st.arms) == {"A": k_act, "B": k_act, "C": k_act}
    assert st.control_value == k_act and dict(st.activation_controls) == {ATR_KEY: k_act}
    assert st.start_date == START and st.status == rs.STATUS_ACTIVE
    assert st.exit_profiles == s5_definition().exit_profiles
    # The identity check used the unresolved definition, so it is the same for any k_act.
    assert rs.definition_identity(q.definition) == rs.definition_identity(s5_definition())


@pytest.mark.parametrize("controls", [{}, {ATR_KEY: None}, {ATR_KEY: 0}, {ATR_KEY: -1.0}, {ATR_KEY: "2.5"},
                                      {ATR_KEY: float("nan")}, {ATR_KEY: float("inf")}, {ATR_KEY: True},
                                      "2.5", ...])
def test_an_unusable_k_act_resolves_activation_unreadable(tmp_path, controls):
    q = _record(tmp_path, s5_definition(), controls)
    r = rs.resolve_queued(q, tmp_path)
    assert r["state"] == rs.QSTATE_UNREADABLE and r["study"] is None
    assert ATR_KEY in r["reason"]
    assert r["state"] in rs.SLOT_HOLDING_BAD_STATES, "holds its slot, collects nothing"


def test_without_multiple_at_activation_the_registered_arms_stay(tmp_path):
    defn = dataclasses.replace(s5_definition(), multiple_at_activation=False)
    q = _record(tmp_path, defn, {ATR_KEY: 2.0})
    st = rs.resolve_queued(q, tmp_path)["study"]
    assert dict(st.arms) == {"A": 2.5, "B": 2.5, "C": 2.5}


def test_pause_compares_the_live_multiple_with_k_act():
    st = resolved(2.0)
    assert rs.pause_reason(st, _live(2.0)) is None
    why = rs.pause_reason(st, _live(2.5))
    assert why.startswith(rs.PAUSE_CONTROL_MISMATCH) and "2.0" in why
    assert rs.pause_reason(st, _live(0)).startswith(rs.PAUSE_CONTROL_MISMATCH)
    assert rs.pause_reason(st, _live(None)) == rs.PAUSE_CONTROL_UNAVAILABLE


def test_a_registry_without_the_kind_skips_s5(tmp_path, monkeypatch):
    # The fail-safe of a separate kind: a registry (or an old checkout) that
    # does not support it never runs B or C as copies of A.
    monkeypatch.setattr(rs, "SUPPORTED_KINDS", ORIGINAL_SUPPORTED_KINDS - {rs.KIND_EXIT_RULES})
    env = Env(tmp_path)
    out = _open(env)
    assert out["unsupported"] == {S5.study_id: "exit_rules"}
    assert env.store.read_frame().empty


# -- legs and state at open --------------------------------------------------------

def test_legs_open_one_per_arm_with_their_state(tmp_path):
    env = Env(tmp_path)
    out = _open(env)
    assert out["error"] is None and out["studies"][S5.study_id]["opened"] == 3
    assert out["studies"][S5.study_id]["exit_rules"]["legs_opened"] == 3
    legs = env.legs()
    assert set(legs.index) == {"A", "B", "C"}
    for arm in "ABC":
        lg = legs.loc[arm]
        assert lg["atr_multiple"] == 2.5 and lg["entry_atr"] == 2.0 and lg["source_entry_price"] == 100.0
        assert lg["high_water_price"] == 100.0 and lg["high_water_at"] == pd.Timestamp(SHADOW)
        assert lg["high_water_guard_skips"] == 0 and pd.isna(lg["exit_session"])
    assert pd.isna(legs.loc["A", "time_stop_due_date"]) and pd.isna(legs.loc["B", "time_stop_due_date"])
    assert pd.isna(legs.loc["A", "time_stop_wait_cycles"])
    assert legs.loc["C", "time_stop_due_date"] == DUE.isoformat() and legs.loc["C", "time_stop_wait_cycles"] == 0


def test_legs_open_at_k_act(tmp_path):
    env = Env(tmp_path, live=_live(2.0))
    _open(env, studies=[resolved(2.0)])
    assert set(env.legs()["atr_multiple"]) == {2.0}


@pytest.mark.parametrize("session,at", [("pre", et(2026, 12, 1, 8, 0)), ("post", et(2026, 12, 1, 17, 0))])
def test_extended_entries_open_in_their_own_session(tmp_path, session, at):
    env = Env(tmp_path)
    env.entry("AAPL", at, price=100.0)
    shadow = at + timedelta(seconds=30)
    out = env.cycle(shadow, session, rows=[row()], quotes={"AAPL": _quote(100.0, shadow)})
    assert out["studies"][S5.study_id]["opened"] == 3
    assert set(env.legs()["status"]) == {"open"}
    # A post entry's session 0 is its own date.
    assert env.legs().loc["C", "time_stop_due_date"] == DUE.isoformat()


def test_late_open_entries_get_no_legs(tmp_path):
    env = Env(tmp_path)
    env.entry("AAPL", ENTRY)
    out = env.cycle(SHADOW + timedelta(days=1), rows=[row()])
    assert out["studies"][S5.study_id]["skipped"] == {"AAPL": "late_open"}
    assert env.store.read_frame().empty


def test_settling_stops_new_legs_and_open_legs_still_exit(tmp_path, monkeypatch):
    env = Env(tmp_path)
    _open(env)
    env.entry("MSFT", ENTRY + timedelta(minutes=10))
    monkeypatch.setattr(rsh, "_settling", lambda study: True)
    later = SHADOW + timedelta(minutes=10)
    out = env.cycle(later, rows=[row(sig="SELL", px=101.0), row("MSFT")])
    assert out["settling"] == {S5.study_id: rsh.SETTLING_READ_FROZEN}
    assert set(env.store.read_frame()["symbol"]) == {"AAPL"}
    assert set(env.legs()["status"]) == {"closed"}


def test_no_new_s5_legs_after_the_hard_stop(tmp_path):
    late = dataclasses.replace(S5, start_date=ENTRY.astimezone(ET).date() - timedelta(weeks=30))
    assert rs.hard_stop_date(late) == ENTRY.astimezone(ET).date()
    env = Env(tmp_path)
    out = _open(env, studies=[late])
    assert out["hard_stopped"] == {S5.study_id: rsh.HARD_STOP_REACHED}
    assert env.store.read_frame().empty
    before = dataclasses.replace(late, start_date=late.start_date + timedelta(days=1))
    out = env.cycle(SHADOW + timedelta(minutes=1), rows=[row()], studies=[before])
    assert out["hard_stopped"] == {} and len(env.store.read_frame()) == 3


def test_open_legs_still_exit_after_the_hard_stop(tmp_path):
    env = Env(tmp_path)
    _open(env)
    late = dataclasses.replace(S5, start_date=day(date(2026, 12, 2)).astimezone(ET).date() - timedelta(weeks=30))
    out = env.cycle(day(date(2026, 12, 2)), rows=[row(sig="SELL", px=101.0)], studies=[late])
    assert out["hard_stopped"] == {S5.study_id: rsh.HARD_STOP_REACHED}
    assert set(env.legs()["close_reason"]) == {"signal_sell"}


def test_pause_when_the_live_multiple_is_not_k_act_and_open_legs_keep_it(tmp_path):
    env = Env(tmp_path)
    _open(env)
    env.live.PAPER_PIPELINE_ATR_STOP_MULTIPLE = 2.0
    env.entry("MSFT", ENTRY + timedelta(minutes=10))
    later = SHADOW + timedelta(minutes=10)
    # 95.5 is above k_act's level (95) but below 2.0's (96): the open legs keep 2.5.
    out = env.cycle(later, rows=[row(px=95.5), row("MSFT")])
    assert out["paused"][S5.study_id].startswith(rs.PAUSE_CONTROL_MISMATCH)
    assert set(env.store.read_frame()["symbol"]) == {"AAPL"}
    assert set(env.legs()["status"]) == {"open"}
    env.cycle(later + timedelta(minutes=10), rows=[row(px=95.0), row("MSFT")])
    assert set(env.legs()["close_reason"]) == {"stop_atr"}


# -- arm A is the S2 replica --------------------------------------------------------

def _path(seed, n=25):
    rnd = random.Random(seed)
    px, out = 100.0, []
    for _ in range(n):
        px = max(55.0, px * (1.0 + rnd.gauss(0.002, 0.025)))
        sig = "SELL" if rnd.random() < 0.04 else "HOLD"
        out.append((round(px, 4), sig))
    return out


_LEG_OUTCOME = ("status", "close_reason", "exit_ts", "exit_price", "gross_ret", "net_ret", "holding_days",
                "last_price", "last_seen_at", "rows_missing_sessions")


@pytest.mark.parametrize("k_act", [2.5, 2.0])
@pytest.mark.parametrize("seed", [1, 2, 3])
def test_arm_a_closes_exactly_as_an_exit_study_arm_at_k_act(tmp_path, k_act, seed):
    replica = dataclasses.replace(rs.get_study("s2_atr_stop"), study_id="s2_replica",
                                  arms={"A": k_act, "B": 3.0})
    s5 = resolved(k_act)
    env = Env(tmp_path, live=_live(k_act))
    _open(env, studies=[replica, s5])
    for i, (px, sig) in enumerate(_path(seed)):
        env.cycle(day(date(2026, 12, 2)) + timedelta(hours=i), rows=[row(sig=sig, px=px)],
                  studies=[replica, s5])
    a = env.legs().loc["A"]
    r = env.legs("s2_replica").loc["A"]
    for col in _LEG_OUTCOME:
        assert (pd.isna(a[col]) and pd.isna(r[col])) or a[col] == r[col], col


# -- arm B: the trailing stop ---------------------------------------------------------

def test_the_mark_ratchets_and_b_closes_stop_trailing(tmp_path):
    env = Env(tmp_path)
    _open(env)
    marks = []
    for i, px in enumerate([104.0, 108.0, 106.0, 103.5]):
        out = env.cycle(day(date(2026, 12, 2)) + timedelta(hours=i), rows=[row(px=px)])
        assert out["error"] is None
        marks.append(env.legs().loc["B", "high_water_price"])
    assert marks == [104.0, 108.0, 108.0, 108.0]
    assert set(env.legs()["status"]) == {"open"}, "103.5 > 108 - 5"
    t = day(date(2026, 12, 2)) + timedelta(hours=4)
    out = env.cycle(t, rows=[row(px=103.0)])
    legs = env.legs()
    assert legs.loc["B", "status"] == "closed" and legs.loc["B", "close_reason"] == "stop_trailing"
    assert legs.loc["B", "exit_price"] == 103.0 and legs.loc["B", "exit_session"] == "regular"
    assert legs.loc["A", "status"] == "open" and legs.loc["C", "status"] == "open"
    assert out["closed_by_reason"] == {"stop_trailing": 1}
    # Every arm stores the same mark path (one price path for all three).
    assert legs.loc["A", "high_water_price"] == legs.loc["C", "high_water_price"] == 108.0


def test_a_never_rose_leg_closes_stop_atr_with_a(tmp_path):
    env = Env(tmp_path)
    _open(env)
    env.cycle(day(date(2026, 12, 2)), rows=[row(px=99.0)])
    env.cycle(day(date(2026, 12, 2), 12), rows=[row(px=94.0)])
    legs = env.legs()
    assert set(legs["close_reason"]) == {"stop_atr"}, "B's level equals A's when the mark never rose"
    assert legs.loc["A", "exit_ts"] == legs.loc["B", "exit_ts"] == legs.loc["C", "exit_ts"]


def test_b_closes_stop_atr_when_both_levels_fire_in_one_cycle(tmp_path):
    env = Env(tmp_path)
    _open(env)
    env.cycle(day(date(2026, 12, 2)), rows=[row(px=108.0)])
    env.cycle(day(date(2026, 12, 2), 12), rows=[row(px=90.0)])  # below 95 and 103
    assert set(env.legs()["close_reason"]) == {"stop_atr"}


def test_b_and_c_never_close_later_than_a(tmp_path):
    """Seeded random paths: B's level is never below A's and C only adds an
    exit, so each closes in the same cycle as A or earlier."""
    trailing = 0
    for seed in range(6):
        trailing += _never_later_than_a(tmp_path / f"seed{seed}", seed)
    assert trailing >= 3, "the paths exercise B's trailing stop"


def _never_later_than_a(path, seed):
    path.mkdir()
    env = Env(path)
    rnd = random.Random(seed)
    syms = ["S0", "S1", "S2", "S3"]
    for s in syms:
        env.entry(s, ENTRY)
    env.cycle(SHADOW, rows=[row(s) for s in syms])
    pxs = {s: 100.0 for s in syms}
    t = day(date(2026, 12, 2), 10)
    for i in range(45):
        rows_ = []
        for s in syms:
            pxs[s] = max(60.0, pxs[s] * (1.0 + rnd.gauss(0.001, 0.03)))
            rows_.append(row(s, sig="SELL" if rnd.random() < 0.02 else "HOLD", px=round(pxs[s], 4)))
        env.cycle(t, rows=rows_)
        t += timedelta(hours=8) if i % 2 else timedelta(hours=16)
    df = env.store.read_frame(study_id=S5.study_id)
    far = pd.Timestamp("2100-01-01", tz="UTC")
    for s in syms:
        legs = df[df["symbol"] == s].set_index("arm")
        when = {a: (legs.loc[a, "exit_ts"] if pd.notna(legs.loc[a, "exit_ts"]) else far) for a in "ABC"}
        assert when["B"] <= when["A"] and when["C"] <= when["A"], (s, when)
    return int((df["close_reason"] == "stop_trailing").sum())


# -- the high-water mark -------------------------------------------------------------

def test_the_mark_ignores_guard_failing_prices_and_counts_them(tmp_path):
    env = Env(tmp_path)
    _open(env)
    t = day(date(2026, 12, 2))
    out = env.cycle(t, rows=[row(px=40.0)])  # 0.4x entry: an unadjusted split, say
    assert out["studies"][S5.study_id]["exit_rules"]["mark_guard_skips"] == 3
    env.cycle(t + timedelta(hours=1), rows=[row(px=210.0)])  # 2.1x entry
    legs = env.legs()
    assert set(legs["status"]) == {"open"}
    assert set(legs["high_water_price"]) == {100.0} and set(legs["high_water_guard_skips"]) == {2}
    assert set(legs["high_water_at"]) == {pd.Timestamp(SHADOW)}
    env.cycle(t + timedelta(hours=2), rows=[row(px=104.0)])
    legs = env.legs()
    assert set(legs["high_water_price"]) == {104.0} and set(legs["high_water_guard_skips"]) == {2}
    assert set(legs["high_water_at"]) == {pd.Timestamp(t + timedelta(hours=2))}


def test_the_mark_never_falls(tmp_path):
    env = Env(tmp_path)
    _open(env)
    t = day(date(2026, 12, 2))
    for i, px in enumerate([104.0, 101.0, 102.0]):
        env.cycle(t + timedelta(hours=i), rows=[row(px=px)])
    legs = env.legs()
    assert set(legs["high_water_price"]) == {104.0}
    assert set(legs["high_water_at"]) == {pd.Timestamp(t)}
    assert set(legs["last_price"]) == {102.0}


def test_the_mark_is_not_raised_on_a_missing_row_or_a_closing_leg(tmp_path):
    env = Env(tmp_path)
    _open(env)
    t = day(date(2026, 12, 2))
    out = env.cycle(t, rows=[row("OTHER", px=500.0)])  # no AAPL row
    assert out["missing_bumped"] == 3
    assert set(env.legs()["high_water_price"]) == {100.0}
    env.cycle(t + timedelta(hours=1), rows=[row(sig="SELL", px=120.0)])
    legs = env.legs()
    assert set(legs["status"]) == {"closed"} and set(legs["high_water_price"]) == {100.0}
    assert set(legs["exit_price"]) == {120.0}


def test_the_mark_is_not_raised_on_an_unpriced_extended_leg(tmp_path):
    env = Env(tmp_path)
    _open(env)
    post = et(2026, 12, 1, 17, 0)
    out = env.cycle(post, "post", rows=[row(px=150.0)], quotes={})  # no quote at all
    assert out["ext_unpriced"] == ["AAPL"]
    legs = env.legs()
    assert set(legs["high_water_price"]) == {100.0} and set(legs["status"]) == {"open"}
    assert set(legs["high_water_guard_skips"]) == {0}


def test_the_mark_is_raised_from_the_extended_bid(tmp_path):
    env = Env(tmp_path)
    _open(env)
    post = et(2026, 12, 1, 17, 0)
    env.cycle(post, "post", rows=[row(px=150.0)], quotes={"AAPL": _quote(107.0, post)})
    legs = env.legs()
    assert set(legs["high_water_price"]) == {107.0}, "the bid, never the dashboard's 150"
    assert set(legs["last_price"]) == {107.0}


def test_the_mark_is_raised_from_mains_decision_bid(tmp_path):
    """A name main_pipeline held: the legs are priced (and the mark raised)
    at main_pipeline's own decision-time bid, never a later book quote."""
    env = Env(tmp_path)
    _open(env)
    post = et(2026, 12, 1, 17, 0)
    main = {"session": "post", "bids": {"AAPL": 106.0}, "reasons": {"AAPL": None}, "not_sent": {}}
    env.cycle(post, "post", rows=[row(px=150.0)], quotes={"AAPL": _quote(109.0, post)}, main_ext=main)
    assert set(env.legs()["high_water_price"]) == {106.0}


def test_the_old_quote_bid_never_raises_the_mark(tmp_path):
    env = Env(tmp_path)
    _open(env)
    post = et(2026, 12, 1, 17, 0)
    stale = _quote(130.0, post, age_s=30 * 60)  # too old to fill, old enough for a stop check
    out = env.cycle(post, "post", rows=[row(px=150.0)], quotes={"AAPL": stale})
    assert out["ext_unpriced"] == ["AAPL"]
    assert set(env.legs()["high_water_price"]) == {100.0} and set(env.legs()["status"]) == {"open"}


# -- arm C: the time stop -----------------------------------------------------------

def _to_due(env, sessions=(), start=date(2026, 12, 2)):
    """Regular cycles at 11:00 ET on every NYSE session from ``start`` to the
    day before ``DUE`` (no exit), then the given ``(when, session, rows,
    quotes)`` cycles."""
    from shared.market_hours import is_nyse_trading_day

    d = start
    while d < DUE:
        if is_nyse_trading_day(d):
            out = env.cycle(day(d), rows=[row(px=101.0)])
            assert out["error"] is None
        d += timedelta(days=1)
    return [env.cycle(w, s, rows=r, quotes=q) for w, s, r, q in sessions]


def test_c_time_stops_on_the_first_cycle_on_the_due_date_in_any_session(tmp_path):
    env = Env(tmp_path)
    _open(env)
    post_before = et(2026, 12, 29, 17, 0)
    pre_due = et(2026, 12, 30, 8, 0)
    outs = _to_due(env, [(post_before, "post", [row(px=101.0)], {"AAPL": _quote(101.0, post_before)}),
                         (pre_due, "pre", [row(px=101.0)], {"AAPL": _quote(100.5, pre_due)})])
    assert outs[0]["closed"] == 0
    assert outs[1]["closed_by_reason"] == {"time_stop": 1}
    assert outs[1]["studies"][S5.study_id]["exit_rules"]["time_stops_fired"] == 1
    legs = env.legs()
    c = legs.loc["C"]
    assert c["close_reason"] == "time_stop" and c["exit_price"] == 100.5 and c["exit_session"] == "pre"
    assert c["exit_ts"] == pd.Timestamp(pre_due) and c["time_stop_wait_cycles"] == 0
    assert legs.loc["A", "status"] == "open" and legs.loc["B", "status"] == "open"


@pytest.mark.parametrize("sig,px,reason", [("SELL", 101.0, "signal_sell"), ("HOLD", 94.0, "stop_atr")])
def test_signal_and_fixed_stop_come_before_the_time_stop(tmp_path, sig, px, reason):
    env = Env(tmp_path)
    _open(env)
    out = _to_due(env, [(day(DUE), "regular", [row(sig=sig, px=px)], None)])[0]
    assert set(env.legs()["close_reason"]) == {reason}
    assert out["studies"][S5.study_id]["exit_rules"]["time_stops_fired"] == 0


def test_a_due_time_stop_fires_on_the_first_cycle_after_the_due_date_too(tmp_path):
    """No cycle on the due date (the daemon was down): the next cycle fires."""
    env = Env(tmp_path)
    _open(env)
    _to_due(env)
    env.cycle(day(date(2026, 12, 31)), rows=[row(px=102.0)])
    c = env.legs().loc["C"]
    assert c["close_reason"] == "time_stop" and c["exit_price"] == 102.0


@pytest.mark.parametrize("entry_at,session,due", [
    # Wed before Thanksgiving, post-market: session 0 is 11-25; the 11-27 half
    # day is session 1; Thanksgiving and both weekends are skipped.
    (et(2026, 11, 25, 17, 0), "post", date(2026, 12, 24)),
    # Fri 11-27 (the half day) regular: weekend skipped, Christmas skipped.
    (et(2026, 11, 27, 10, 0), "regular", date(2026, 12, 28)),
    # Mon 11-30 pre-market.
    (et(2026, 11, 30, 8, 0), "pre", date(2026, 12, 29)),
])
def test_the_due_date_counts_nyse_sessions(tmp_path, entry_at, session, due):
    env = Env(tmp_path)
    env.entry("AAPL", entry_at)
    shadow = entry_at + timedelta(seconds=30)
    env.cycle(shadow, session, rows=[row()], quotes={"AAPL": _quote(100.0, shadow)})
    assert env.legs().loc["C", "time_stop_due_date"] == due.isoformat()
    assert time_stop_due(entry_at, 20) == due


def test_an_unknown_calendar_leaves_the_due_date_null_then_it_is_recomputed(tmp_path, monkeypatch):
    import shared.market_hours as mh

    env = Env(tmp_path)
    with monkeypatch.context() as m:
        m.setattr(mh, "is_nyse_trading_day", lambda d: None)
        _open(env)
        assert pd.isna(env.legs().loc["C", "time_stop_due_date"]), "never a weekday guess"
        out = env.cycle(day(date(2026, 12, 2)), rows=[row(px=101.0)])
        assert out["studies"][S5.study_id]["exit_rules"]["time_stop_calendar_unavailable"] == 1
        assert pd.isna(env.legs().loc["C", "time_stop_due_date"])
    out = env.cycle(day(date(2026, 12, 3)), rows=[row(px=101.0)])
    er = out["studies"][S5.study_id]["exit_rules"]
    assert er["time_stop_due_set"] == 1 and er["time_stop_calendar_unavailable"] == 0
    assert env.legs().loc["C", "time_stop_due_date"] == DUE.isoformat()
    assert pd.isna(env.legs().loc["A", "time_stop_due_date"]), "only an arm with a time stop"


def test_a_null_due_date_recomputed_on_the_due_cycle_fires_that_cycle(tmp_path, monkeypatch):
    import shared.market_hours as mh

    env = Env(tmp_path)
    with monkeypatch.context() as m:
        m.setattr(mh, "is_nyse_trading_day", lambda d: None)
        _open(env)
    env.cycle(day(DUE), rows=[row(px=101.0)])
    assert env.legs().loc["C", "close_reason"] == "time_stop"


@pytest.mark.parametrize("bad", [float("nan"), 210.0, 40.0, None])
def test_an_unusable_or_guard_failing_price_waits_and_is_counted(tmp_path, bad):
    env = Env(tmp_path)
    _open(env)
    _to_due(env)
    t = day(DUE)
    out = env.cycle(t, rows=[row(px=bad)])
    assert out["studies"][S5.study_id]["exit_rules"]["time_stop_waits"] == 1
    c = env.legs().loc["C"]
    assert c["status"] == "open" and c["time_stop_wait_cycles"] == 1
    # Re-running the same cycle counts nothing more (keyed to the cycle).
    env.cycle(t, rows=[row(px=bad)])
    assert env.legs().loc["C", "time_stop_wait_cycles"] == 1
    env.cycle(t + timedelta(hours=1), rows=[row(px=bad)])
    assert env.legs().loc["C", "time_stop_wait_cycles"] == 2
    env.cycle(t + timedelta(hours=2), rows=[row(px=101.0)])
    c = env.legs().loc["C"]
    assert c["close_reason"] == "time_stop" and c["exit_price"] == 101.0 and c["time_stop_wait_cycles"] == 2


def test_an_unpriced_extended_leg_waits_and_is_counted(tmp_path):
    env = Env(tmp_path)
    _open(env)
    _to_due(env)
    pre = et(2026, 12, 30, 8, 0)
    out = env.cycle(pre, "pre", rows=[row(px=101.0)], quotes={})
    assert out["ext_unpriced"] == ["AAPL"]
    assert out["studies"][S5.study_id]["exit_rules"]["time_stop_waits"] == 1
    assert env.legs().loc["C", "time_stop_wait_cycles"] == 1
    env.cycle(pre, "pre", rows=[row(px=101.0)], quotes={})
    assert env.legs().loc["C", "time_stop_wait_cycles"] == 1, "the same cycle again: no second count"


def test_no_atr_still_time_stops(tmp_path):
    env = Env(tmp_path)
    _open(env, atr=None)
    legs = env.legs()
    assert legs["entry_atr"].isna().all()
    _to_due(env, [(day(DUE), "regular", [row(px=50.5, atr=float("nan"))], None)])
    legs = env.legs()
    assert legs.loc["C", "close_reason"] == "time_stop" and legs.loc["C", "exit_price"] == 50.5
    assert legs.loc["A", "status"] == "open" and legs.loc["B", "status"] == "open"


# -- the old (standing) quote -----------------------------------------------------------

def test_old_quote_closes_b_on_its_trailing_level_never_c_on_its_time_stop(tmp_path):
    env = Env(tmp_path)
    _open(env)
    env.cycle(day(date(2026, 12, 2)), rows=[row(px=108.0)])  # mark 108: B's level 103
    d = date(2026, 12, 3)
    while d < DUE:
        if __import__("shared.market_hours", fromlist=["x"]).is_nyse_trading_day(d):
            env.cycle(day(d), rows=[row(px=104.0)])
        d += timedelta(days=1)
    post = et(2026, 12, 30, 17, 0)
    stale = _quote(102.0, post, age_s=30 * 60)  # unpriced for a fill; a stop may use it
    out = env.cycle(post, "post", rows=[row(px=104.0)], quotes={"AAPL": stale})
    assert out["ext_unpriced"] == ["AAPL"]
    legs = env.legs()
    assert legs.loc["B", "close_reason"] == "stop_trailing" and legs.loc["B", "exit_price"] == 102.0
    assert legs.loc["B", "exit_session"] == "post"
    assert legs.loc["A", "status"] == "open", "102 is above A's 95"
    assert legs.loc["C", "status"] == "open" and legs.loc["C", "time_stop_wait_cycles"] == 1
    assert out["ext_old_quote_stops"] == [int(legs.loc["B", "id"])]


def test_old_quote_off_holds_every_arm(tmp_path):
    env = Env(tmp_path, live=_live(old_quote=False))
    _open(env)
    env.cycle(day(date(2026, 12, 2)), rows=[row(px=108.0)])
    post = et(2026, 12, 2, 17, 0)
    out = env.cycle(post, "post", rows=[row(px=104.0)], quotes={"AAPL": _quote(90.0, post, age_s=30 * 60)})
    assert set(env.legs()["status"]) == {"open"} and "ext_old_quote_stops" not in out


# -- guard disclosure ----------------------------------------------------------------

def test_guard_disclosure_takes_bs_trailing_level(tmp_path):
    env = Env(tmp_path)
    _open(env)
    env.cycle(day(date(2026, 12, 2)), rows=[row(px=110.0)])  # B's level 105
    leg = {"source_entry_price": 100.0, "entry_atr": 2.0, "atr_multiple": 2.5, "high_water_price": 110.0}
    r = {"Action Signal": "HOLD", "Price": 45.0, "ATR": 9.9}
    assert rsh.exit_rules_guard_blocked(leg, r, rs.ExitArmProfile(trailing=True)) == pytest.approx(0.45)
    assert rsh.exit_rules_guard_blocked(leg, r, rs.ExitArmProfile()) == pytest.approx(0.45)
    env.cycle(day(date(2026, 12, 2), 12), rows=[row(px=45.0)])
    legs = env.legs()
    assert set(legs["status"]) == {"open"} and set(legs["guard_blocked_cycles"]) == {1}


# -- pure evaluation ------------------------------------------------------------------

def _leg(**kw):
    d = {"symbol": "AAPL", "source_entry_price": 100.0, "entry_atr": 2.0, "atr_multiple": 2.5,
         "high_water_price": 100.0, "time_stop_due_date": None}
    d.update(kw)
    return d


B_PROF, C_PROF, A_PROF = rs.ExitArmProfile(trailing=True), rs.ExitArmProfile(time_stop_sessions=20), \
    rs.ExitArmProfile()


@pytest.mark.parametrize("leg,px,prof,want", [
    (_leg(), 95.0, A_PROF, "stop_atr"),
    (_leg(), 95.5, A_PROF, None),
    (_leg(high_water_price=108.0), 103.0, B_PROF, "stop_trailing"),
    (_leg(high_water_price=108.0), 103.0, A_PROF, None),
    (_leg(high_water_price=108.0), 95.0, B_PROF, "stop_atr"),
    (_leg(high_water_price=float("nan")), 96.0, B_PROF, None),  # no mark: no trailing stop, never guessed
    (_leg(high_water_price=90.0), 95.0, B_PROF, "stop_atr"),  # a mark below entry reads as the entry
    (_leg(time_stop_due_date="2026-12-30"), 101.0, C_PROF, "time_stop"),
    (_leg(time_stop_due_date="2026-12-31"), 101.0, C_PROF, None),
    (_leg(time_stop_due_date=None), 101.0, C_PROF, None),
    (_leg(time_stop_due_date="2026-12-30"), 101.0, A_PROF, None),
])
def test_evaluate_exit_rules_leg(leg, px, prof, want):
    ex, _why, _state = rsh.evaluate_exit_rules_leg(leg, {"Action Signal": "HOLD", "Price": px, "ATR": 9.9}, prof,
                                                   session_date=DUE)
    assert (ex.close_reason if ex else None) == want
    if ex is not None:
        assert ex.exit_price == px


def test_evaluate_exit_rules_leg_states():
    r = {"Action Signal": "HOLD", "Price": 101.0, "ATR": 9.9}
    ev = rsh.evaluate_exit_rules_leg
    assert ev(_leg(), r, A_PROF, session_date=DUE)[2] == rsh.TIME_STOP_OFF
    assert ev(_leg(), r, C_PROF, session_date=DUE)[2] == rsh.TIME_STOP_CALENDAR_UNAVAILABLE
    assert ev(_leg(time_stop_due_date="2026-12-31"), r, C_PROF, session_date=DUE)[2] == rsh.TIME_STOP_NOT_DUE
    assert ev(_leg(time_stop_due_date="2026-12-30"), r, C_PROF, session_date=DUE)[2] == rsh.TIME_STOP_FIRED
    bad = {**r, "Price": 250.0}
    ex, why, state = ev(_leg(time_stop_due_date="2026-12-30"), bad, C_PROF, session_date=DUE)
    assert ex is None and state == rsh.TIME_STOP_WAIT and why == "implausible_price_ratio"
    sell = {**r, "Action Signal": "SELL", "Price": float("nan")}
    ex, _w, _s = ev(_leg(), sell, B_PROF, session_date=DUE)
    assert ex.close_reason == "signal_sell" and ex.exit_price is None, "a signal exit closes unmeasured"


def test_the_close_reasons_fit_the_ledger_and_the_paper_close_reason_column():
    for reason in (rsh.STOP_TRAILING_CLOSE_REASON, rsh.TIME_STOP_CLOSE_REASON):
        assert len(reason) <= 20
    assert rsh.EXIT_RULES_OLD_QUOTE_REASONS == frozenset({"stop_atr", "stop_trailing"})


# -- gates and idempotency ------------------------------------------------------------

def test_persist_block_writes_nothing(tmp_path):
    env = Env(tmp_path)
    env.entry("AAPL", ENTRY)
    out = env.cycle(SHADOW, rows=[row()], may=lambda: False)
    assert out["persist_blocked"] and env.store.read_frame().empty


def test_persist_block_in_phase_1_writes_no_state(tmp_path, monkeypatch):
    import shared.market_hours as mh

    env = Env(tmp_path)
    with monkeypatch.context() as m:
        m.setattr(mh, "is_nyse_trading_day", lambda d: None)
        _open(env)
    before = env.store.read_frame()
    out = env.cycle(day(date(2026, 12, 2)), rows=[row(px=104.0)], may=lambda: False)
    assert out["persist_blocked"]
    pd.testing.assert_frame_equal(env.store.read_frame(), before)


def _snapshot(env):
    return env.store.read_frame().drop(columns=["id"]).sort_values(["study_id", "symbol", "arm"]) \
        .reset_index(drop=True)


def test_rerunning_a_cycle_is_a_no_op(tmp_path):
    env = Env(tmp_path)
    _open(env)
    _to_due(env)
    t = day(DUE)
    rows_ = [row(px=210.0)]  # guard-failing: C waits, every arm counts a guard skip
    env.cycle(t, rows=rows_, cycle_id="c-due")
    first = _snapshot(env)
    env.cycle(t, rows=rows_, cycle_id="c-due")
    pd.testing.assert_frame_equal(_snapshot(env), first)
    legs = env.legs()
    assert legs.loc["C", "time_stop_wait_cycles"] == 1 and set(legs["high_water_guard_skips"]) == {1}


def test_a_failed_mark_write_leaves_the_sighting_and_the_mark_unchanged(tmp_path, monkeypatch):
    env = Env(tmp_path)
    _open(env)
    before = env.store.read_frame()
    real = RuleShadowStore._bump

    def boom(session, ids, column, name):
        raise RuntimeError("disk full")

    monkeypatch.setattr(RuleShadowStore, "_bump", staticmethod(boom))
    out = env.cycle(day(date(2026, 12, 2)), rows=[row(px=210.0)], allow_error=True)
    assert "disk full" in (out["error"] or "")
    monkeypatch.setattr(RuleShadowStore, "_bump", staticmethod(real))
    pd.testing.assert_frame_equal(env.store.read_frame(), before)


def test_no_paper_account_or_transactions_write(tmp_path):
    from transactions_store import TransactionsStore

    env = Env(tmp_path)
    _open(env)
    env.cycle(day(date(2026, 12, 2)), rows=[row(px=108.0)])
    env.cycle(day(date(2026, 12, 2), 12), rows=[row(px=103.0)])
    _to_due(env, start=date(2026, 12, 3))
    env.cycle(day(DUE), rows=[row(sig="SELL", px=101.0)])
    assert set(env.legs()["status"]) == {"closed"}
    assert env.paper.writes == 0
    ts = TransactionsStore()
    assert ts.closed_trades_df().empty and ts.open_trades_df().empty, "never a Kelly-sample trade"


def test_synthetic_cycle_writes_nothing(monkeypatch):
    import asyncio

    from pipeline import production_steps as ps
    from pipeline.synthetic_gate import SYNTHETIC_FLAG_KEY
    from settings import settings
    from tests.test_rule_shadow_step import _ctx

    called = []
    monkeypatch.setattr(rsh, "run_rule_shadow", lambda **kw: called.append(kw) or {})
    monkeypatch.setattr(settings, "RULE_STUDIES_ENABLED", True)
    ctx = _ctx(dashboard_df=_df(row()))
    ctx.context_extras[SYNTHETIC_FLAG_KEY] = True
    asyncio.run(ps.RuleShadowStep().run(ctx))
    assert called == []


# -- interactions: S2, S3, S4 and S6 stay byte-identical ----------------------------------

def _others():
    s2, s3 = rs.get_study("s2_atr_stop"), rs.get_study("s3_entry_rules")
    s4 = dataclasses.replace(rs.STUDY_QUEUE[0].definition, status=rs.STATUS_ACTIVE, start_date=START)
    s6 = dataclasses.replace(rs.STUDY_QUEUE[1].definition, status=rs.STATUS_ACTIVE, start_date=START,
                             activation_controls={"PAPER_PIPELINE_PROBE_WEIGHT": 0.01})
    return [s2, s3, s4, s6]


def _mixed(path, with_s5):
    from tests.test_rule_shadow import _cand3

    others = _others()
    studies = others + [S5] if with_s5 else others
    env = Env(path)
    outs = []
    pre, pre_shadow = et(2026, 12, 1, 8, 0), et(2026, 12, 1, 8, 0, 30)
    env.entry("AAPL", pre, "pre", log=True)
    outs.append(env.cycle(pre_shadow, "pre", rows=[row("AAPL")], studies=studies,
                          quotes={"AAPL": _quote(100.0, pre_shadow)}, started=pre - timedelta(seconds=30)))
    env.entry("MSFT", ENTRY, "regular", log=True)
    # S3's arms decide from the cycle's BUY candidates (NVDA: no live entry).
    ec = {"cycle_id": "cyc-mixed", "decided_at": ENTRY, "candidates": [_cand3("NVDA"), _cand3("MSFT")],
          "kill_switch_active": False, "open_at_start": [{"symbol": "AAPL", "entry_ts": None}]}
    outs.append(env.cycle(SHADOW, rows=[row("AAPL"), row("MSFT", sig="BUY"), row("NVDA", sig="BUY")],
                          studies=studies, started=ENTRY - timedelta(seconds=30), entry_candidates=ec))
    path_ = [(108.0, 104.0), (103.0, 101.0), (104.0, 210.0), (96.0, 40.0), (101.0, 97.0)]
    for i, (a, m) in enumerate(path_):
        t = day(date(2026, 12, 2)) + timedelta(hours=i)
        outs.append(env.cycle(t, rows=[row("AAPL", px=a), row("MSFT", px=m), row("NVDA", px=m)],
                              studies=studies))
    post = et(2026, 12, 2, 17, 0)
    outs.append(env.cycle(post, "post", rows=[row("AAPL", px=99.0), row("MSFT", sig="SELL", px=99.0)],
                          studies=studies, quotes={"AAPL": _quote(99.0, post, age_s=30 * 60),
                                                   "MSFT": _quote(98.0, post)}))
    return env, outs, [s.study_id for s in others]


def test_mixed_s2_s3_s4_s6_s5_cycle_leaves_the_others_byte_identical(tmp_path, monkeypatch):
    real = rs.pause_reason
    # S3 collects under test control (its entry rules need the whole live
    # settings surface); every other study keeps the real pause rule.
    monkeypatch.setattr(rs, "pause_reason",
                        lambda st, so=None: None if st.kind == rs.KIND_ENTRY else real(st, so))
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    env_a, outs_a, ids = _mixed(tmp_path / "a", with_s5=False)
    env_b, outs_b, _ = _mixed(tmp_path / "b", with_s5=True)
    assert all(o["error"] is None for o in outs_a + outs_b)
    assert len(env_b.store.read_frame(study_id=S5.study_id)) == 6, "S5 collected both entries"
    for sid in ids:
        a = env_a.store.read_frame(study_id=sid).drop(columns=["id"]).reset_index(drop=True)
        b = env_b.store.read_frame(study_id=sid).drop(columns=["id"]).reset_index(drop=True)
        pd.testing.assert_frame_equal(a, b, check_exact=True)
        for c in ("high_water_price", "time_stop_due_date", "exit_session", "high_water_guard_skips"):
            assert b[c].isna().all(), (sid, c)
        da = env_a.store.read_deferrals(sid).drop(columns=["id"])
        db_ = env_b.store.read_deferrals(sid).drop(columns=["id"])
        pd.testing.assert_frame_equal(da, db_, check_exact=True)
        sa = env_a.store.read_sizing(sid).drop(columns=["id"])
        sb = env_b.store.read_sizing(sid).drop(columns=["id"])
        pd.testing.assert_frame_equal(sa, sb, check_exact=True)
        for oa, ob in zip(outs_a, outs_b):
            assert oa["studies"][sid] == ob["studies"][sid], sid
            assert oa["paused"].get(sid) == ob["paused"].get(sid)
    assert env_a.store.read_frame(study_id="s2_atr_stop").shape[0] == 6
    assert len(env_a.store.read_frame(study_id="s3_entry_rules")) > 0, "S3 collected too"
    assert len(env_a.store.read_deferrals("s4_extended_hours_entries")) == 1
    assert len(env_a.store.read_sizing("s6_sizing")) == 2
    assert "stop_trailing" in set(env_b.store.read_frame(study_id=S5.study_id)["close_reason"])


# -- no lookahead (perturbation) --------------------------------------------------------

_PATH = [(104.0, "HOLD", 9.9), (108.0, "HOLD", 9.9), (40.0, "HOLD", 9.9), (106.0, "HOLD", 9.9),
         (103.5, "HOLD", 9.9), (102.0, "HOLD", 9.9), (101.0, "HOLD", 9.9), (100.0, "HOLD", 9.9)]


def _states(env):
    df = env.store.read_frame(study_id=S5.study_id).set_index("arm")
    cols = ["status", "close_reason", "exit_price", "exit_ts", "last_price", *STATE]
    out = []
    for arm in "ABC":
        for c in cols:
            v = df.loc[arm, c]
            out.append(None if pd.isna(v) else (float(v).hex() if isinstance(v, float) else str(v)))
    return out


def _run_path(path_dir, t_cut=None, perturb=None):
    env = Env(path_dir)
    _open(env)
    snaps = []
    for i, (px, sig, atr) in enumerate(_PATH):
        if t_cut is not None and i > t_cut:
            px, sig, atr = perturb(i, px, sig, atr)
        env.cycle(day(date(2026, 12, 2)) + timedelta(hours=i), rows=[row(sig=sig, px=px, atr=atr)])
        snaps.append(_states(env))
    return snaps


@pytest.mark.parametrize("t_cut", [0, 2, 4])
def test_no_lookahead_future_prices_atr_and_signals(tmp_path, t_cut):
    def perturb(i, px, sig, atr):
        return px * (0.6 if i % 2 else 1.7), ("SELL" if i % 3 == 0 else "TRIM"), atr * 3.0

    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    base = _run_path(tmp_path / "a")
    alt = _run_path(tmp_path / "b", t_cut=t_cut, perturb=perturb)
    assert base[: t_cut + 1] == alt[: t_cut + 1]
    assert base != alt, "the perturbation changes the later state (the test can see a difference)"


def test_cycle_ts_trailing_level_uses_the_mark_through_t_minus_1(tmp_path, monkeypatch):
    """Each cycle's evaluator sees the mark through the previous cycle, never
    this cycle's price; the raise is written after the exit check."""
    seen = []
    real = rsh.evaluate_exit_rules_leg

    def spy(leg, row_, profile, *, session_date):
        if leg.get("arm") == "B":
            seen.append((float(leg["high_water_price"]), float(row_["Price"])))
        return real(leg, row_, profile, session_date=session_date)

    monkeypatch.setattr(rsh, "evaluate_exit_rules_leg", spy)
    env = Env(tmp_path)
    _open(env)
    prices = [104.0, 108.0, 106.0, 110.0, 104.0]
    for i, px in enumerate(prices):
        env.cycle(day(date(2026, 12, 2)) + timedelta(hours=i), rows=[row(px=px)])
    marks_before = [100.0, 104.0, 108.0, 108.0, 110.0]
    assert seen == list(zip(marks_before, prices))
    # 104 <= 110 - 5: the new high at cycle 3 moved the level only from cycle 4 on.
    assert env.legs().loc["B", "close_reason"] == "stop_trailing"
    assert env.legs().loc["B", "exit_price"] == 104.0


def test_a_new_high_never_closes_its_own_cycle(tmp_path):
    env = Env(tmp_path)
    _open(env)
    t = day(date(2026, 12, 2))
    env.cycle(t, rows=[row(px=108.0)])
    out = env.cycle(t + timedelta(hours=1), rows=[row(px=150.0)])  # a new high (within 2x entry)
    assert out["closed"] == 0 and env.legs().loc["B", "high_water_price"] == 150.0


@pytest.mark.parametrize("scale", [0.7, 1.0, 1.6])
def test_no_lookahead_the_due_date_ignores_prices(tmp_path, scale):
    (tmp_path / "x").mkdir()
    env = Env(tmp_path / "x")
    _open(env, px=100.0 * scale)
    for i, px in enumerate([1.1, 0.97, 1.3]):
        env.cycle(day(date(2026, 12, 2)) + timedelta(hours=i), rows=[row(px=px * 100.0 * scale)])
    assert env.legs().loc["C", "time_stop_due_date"] == DUE.isoformat() == time_stop_due(ENTRY, 20).isoformat()
