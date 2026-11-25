"""S3 amendment 8 (2026-11-25): the no-caps re-base.

The registered S3 restarts at ``RuleStudy.rebased_at``
(``execution.rule_arm_voids.S3_REBASE_CUTOFF_UTC``) inside ET session
2026-11-25 with new arms (arm A has no entry caps; each other arm puts back
one rule). Everything stamped before the cutoff was made under the old arms:

* sleeve entries before it are voided (sold at the next cycle, close reason
  ``voided_rebase``) and are never sleeve-read legs;
* shadow legs before it are no arm's state (holdings, counts, cooldown) and
  never enter the shadow read; the cycle's candidates before it open nothing;
* run markers, capacity rows and live decisions before it are not the study's.

Also the planner fixes the re-base needed: a capped arm walks the candidates
in live's capped order (Kelly Target) when the uncapped control did not, and
reads a candidate's sector from the dashboard row when live recorded none.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pandas as pd
import pytest

import execution.entry_rule_arms as era
import execution.rule_studies as rs
from execution.rule_arm_voids import (
    S3_REBASE_CUTOFF_UTC,
    VOIDED_CLOSE_REASON,
    VOIDED_CLOSE_REASONS,
    VOIDED_REBASE_CLOSE_REASON,
    is_rebase_voided,
    is_voided_entry,
)
from settings import settings

REAL_S3 = rs.get_study("s3_entry_rules")
CUT = S3_REBASE_CUTOFF_UTC
BEFORE = CUT - timedelta(minutes=1)
AFTER = CUT + timedelta(minutes=5)


# ---------------------------------------------------------------------------
# The void rule
# ---------------------------------------------------------------------------

def test_rebase_reason_fits_the_closed_trades_column():
    import re

    assert VOIDED_REBASE_CLOSE_REASON == "voided_rebase"
    assert re.fullmatch(r"[a-z][a-z0-9_]{0,19}", VOIDED_REBASE_CLOSE_REASON)
    assert VOIDED_CLOSE_REASONS == {VOIDED_CLOSE_REASON, VOIDED_REBASE_CLOSE_REASON}


def test_is_rebase_voided_by_entry_time_then_session():
    assert is_rebase_voided(CUT, "2026-11-25", entry_ts=BEFORE)
    assert is_rebase_voided(CUT, "2026-11-24", entry_ts=datetime(2026, 11, 24, 15, 0))  # naive = UTC
    assert is_rebase_voided(CUT, None, entry_ts=BEFORE.isoformat())
    assert not is_rebase_voided(CUT, "2026-11-25", entry_ts=CUT)
    assert not is_rebase_voided(CUT, "2026-11-25", entry_ts=AFTER)
    assert not is_rebase_voided(CUT, "2026-11-25", entry_ts="not a time")
    # No entry time: the stricter reading up to and including the cutoff's session.
    assert is_rebase_voided(CUT, date(2026, 11, 24))
    assert is_rebase_voided(CUT, "2026-11-25")
    assert not is_rebase_voided(CUT, "2026-11-27")
    assert not is_rebase_voided(CUT, None)
    assert not is_rebase_voided(None, "2026-11-24", entry_ts=BEFORE)


def test_listed_voids_are_unchanged():
    # Amendment 6's outcome-blind list still matches only its own entries.
    assert is_voided_entry("s3_entry_rules", "C", "CBOE", "2026-11-24",
                           entry_ts=datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc))
    assert not is_voided_entry("s3_entry_rules", "A", "CBOE", "2026-11-24")


# ---------------------------------------------------------------------------
# The start instant gates
# ---------------------------------------------------------------------------

def _leg(arm, sym, ts, status="open", **kw):
    return {"study_id": "s3_entry_rules", "arm": arm, "symbol": sym, "source_entry_ts": pd.Timestamp(ts),
            "status": status, **kw}


def test_old_arm_legs_are_no_arm_state():
    legs = pd.DataFrame([
        _leg("B", "OLD", BEFORE),
        _leg("B", "NEW", AFTER),
        _leg("B", "STOPPED", BEFORE, status="closed", close_reason="stop_atr",
             exit_ts=pd.Timestamp(BEFORE + timedelta(seconds=30))),
    ])
    st = era.arm_states_from_legs(REAL_S3, legs[legs["status"] == "open"], legs,
                                  session_date=date(2026, 11, 25),
                                  cooldown_since=datetime(2026, 11, 20, tzinfo=timezone.utc))
    assert st["B"].open_symbols == frozenset({"NEW"})
    assert st["B"].entries_today == 1 and st["B"].today_symbols == frozenset({"NEW"})
    assert st["B"].cooldown_symbols == frozenset()
    # A study without a re-base keeps every leg (unchanged behaviour).
    plain = replace(REAL_S3, rebased_at=None)
    assert rs.study_rebased_at(plain) is None
    st2 = era.arm_states_from_legs(plain, legs[legs["status"] == "open"], legs, session_date=date(2026, 11, 25))
    assert st2["B"].open_symbols == frozenset({"OLD", "NEW"})


def test_old_control_legs_do_not_represent_a_live_holding():
    from execution.rule_shadow import _control_open_symbols

    legs = pd.DataFrame([_leg("A", "OLD", BEFORE), _leg("A", "NEW", AFTER)])
    assert _control_open_symbols(REAL_S3, legs) == {"NEW"}


def test_live_holdings_entered_before_the_cutoff_are_pre_study():
    from execution.rule_shadow import _pre_study_open_symbols

    ec = {"open_at_start": [{"symbol": "EARLY", "entry_ts": BEFORE.isoformat()},
                            {"symbol": "LATE", "entry_ts": AFTER.isoformat()}]}
    out, today, info = _pre_study_open_symbols(
        REAL_S3, ec, positions=[], entry_ts_by_symbol={}, paper_store=None,
        decided=AFTER + timedelta(minutes=10), control_open_symbols=set())
    assert set(out) == {"EARLY", "LATE"}
    assert info["exogenous_post_start"] == ["LATE"] and today == ["LATE"]


def test_candidates_before_the_cutoff_open_no_sleeve_entry():
    import execution.rule_arm_sleeves as ras

    reason, _, _ = ras._candidate_gate(REAL_S3, {"decided_at": BEFORE, "candidates": [{"symbol": "X"}]},
                                       BEFORE + timedelta(seconds=10))
    assert reason == ras.ENTRY_BEFORE_START
    reason, _, _ = ras._candidate_gate(REAL_S3, {"decided_at": AFTER, "candidates": [{"symbol": "X"}]},
                                       AFTER + timedelta(seconds=10))
    assert reason is None


# ---------------------------------------------------------------------------
# The reads
# ---------------------------------------------------------------------------

def test_shadow_read_leaves_out_old_arm_legs():
    from execution.rule_study_read import legs_from_start

    legs = pd.DataFrame([_leg("A", "OLD", BEFORE), _leg("A", "NEW", AFTER),
                         {**_leg("A", "S2", BEFORE), "study_id": "s2_atr_stop"}])
    kept = legs_from_start(legs, REAL_S3)
    assert sorted(kept["symbol"]) == ["NEW", "S2"]  # another study's legs are untouched
    assert len(legs_from_start(legs, replace(REAL_S3, rebased_at=None))) == 3


def test_agreement_leaves_out_live_decisions_before_the_cutoff():
    from execution.rule_study_read import entry_agreement

    decisions = pd.DataFrame([
        {"strategy_id": "main_pipeline", "outcome": "taken", "symbol": "OLD", "trading_date": "2026-11-25",
         "decided_at": pd.Timestamp(BEFORE)},
        {"strategy_id": "main_pipeline", "outcome": "taken", "symbol": "NEW", "trading_date": "2026-11-25",
         "decided_at": pd.Timestamp(AFTER)},
    ])
    by_arm_day = {a: {} for a in REAL_S3.arm_ids}
    by_arm_day["A"] = {date(2026, 11, 25): [{"symbol": "NEW"}]}
    out = entry_agreement(by_arm_day, replace(REAL_S3, min_agreement_entries=1), decisions,
                          [date(2026, 11, 25)])
    assert out["live_taken"] == 1 and out["rate"] == 1.0


def test_capacity_rows_before_the_cutoff_are_not_the_studys():
    from execution.rule_arm_sleeves import CYCLE_RAN_REASON, SKIP_SLEEVE_CASH
    from execution.rule_study_read import _capacity_by_arm

    sid = "rulearm/s3_entry_rules/B"
    rows = [
        {"session_date": "2026-11-25", "strategy_id": sid, "reason": CYCLE_RAN_REASON, "attempted": 4,
         "entry_reason": None, "recorded_at": BEFORE.isoformat()},
        {"session_date": "2026-11-25", "strategy_id": sid, "reason": SKIP_SLEEVE_CASH, "count": 4,
         "recorded_at": BEFORE.isoformat()},
        {"session_date": "2026-11-25", "strategy_id": sid, "reason": CYCLE_RAN_REASON, "attempted": 2,
         "entry_reason": None, "recorded_at": AFTER.isoformat()},
        {"session_date": "2026-11-25", "strategy_id": sid, "reason": SKIP_SLEEVE_CASH, "count": 1},  # no time
    ]
    cap = _capacity_by_arm(REAL_S3, rows, [date(2026, 11, 25)])
    assert cap["B"]["attempted"] == 2 and cap["B"]["skipped"] == 0 and cap["B"]["covered"] == 1


def test_observed_sessions_count_only_runs_after_the_cutoff(tmp_path):
    from data.rule_shadow_store import RuleShadowStore
    from execution.rule_study_read import _load_observed_sessions

    store = RuleShadowStore(db_url=f"sqlite:///{tmp_path / 'shadow.db'}")
    store.open_legs_and_record_run([], opened_at=BEFORE, opened_cycle_id="c1", study_id="s3_entry_rules",
                                   session_date="2026-11-24", cycle_id="c1", ran_at=BEFORE - timedelta(days=1))
    store.open_legs_and_record_run([], opened_at=BEFORE, opened_cycle_id="c2", study_id="s3_entry_rules",
                                   session_date="2026-11-25", cycle_id="c2", ran_at=BEFORE)
    assert store.observed_sessions("s3_entry_rules") == {"2026-11-24", "2026-11-25"}
    assert store.observed_sessions("s3_entry_rules", since=CUT) == set()
    got, reason, raised = _load_observed_sessions(store, REAL_S3)
    assert (got, reason, raised) == (set(), None, False)  # only old-arm runs so far: none observed
    store.open_legs_and_record_run([], opened_at=AFTER, opened_cycle_id="c3", study_id="s3_entry_rules",
                                   session_date="2026-11-25", cycle_id="c3", ran_at=AFTER)
    assert _load_observed_sessions(store, REAL_S3)[0] == {"2026-11-25"}


def test_sleeve_read_drops_old_arm_entries():
    from execution.rule_study_read import build_sleeve_read

    def leg(sym, ts, **kw):
        return {"symbol": sym, "source_entry_ts": ts, "notional": 100.0, "status": "open", **kw}

    legs = {a: [] for a in REAL_S3.arm_ids}
    legs["B"] = [leg("OLD", BEFORE), leg("SOLD", BEFORE, status="closed", close_reason=VOIDED_REBASE_CLOSE_REASON),
                 leg("NEW", AFTER)]
    closes = pd.Series([400.0, 401.0, 402.0], index=pd.to_datetime(["2026-11-24", "2026-11-25", "2026-11-26"]))
    block = build_sleeve_read(REAL_S3, None, date(2026, 11, 27), sleeve_legs=legs,
                              observed_sessions={"2026-11-25"}, capacity=[], sleeve_cash=5000.0,
                              benchmark=closes, leg_closes={"NEW": closes, "OLD": closes, "SOLD": closes})
    assert block["arms"]["B"]["legs_voided"] == 2


# ---------------------------------------------------------------------------
# The runner sells the old arms' sleeve positions
# ---------------------------------------------------------------------------

from tests.test_rule_arm_sleeves import (  # noqa: E402,F401
    _FakeBroker, _at, _closed, _freeze_store_clock, _hold_rows, _held, _payload, _row, _run, _sleeve,
    paper_env, sid, wall,
)


#: A fixed re-base instant for the runner tests (13:00 ET), so they do not move
#: with S3_REBASE_CUTOFF_UTC (registered: 2026-11-25 20:45 UTC).
RUN_CUT = datetime(2026, 11, 25, 18, 0, tzinfo=timezone.utc)
RUN_S3 = replace(REAL_S3, rebased_at=RUN_CUT)


def _register_run_s3(monkeypatch):
    monkeypatch.setattr(rs, "RULE_STUDIES", tuple(
        RUN_S3 if s.study_id == RUN_S3.study_id else s for s in rs.RULE_STUDIES))
    monkeypatch.setattr(settings, "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR", 0, raising=False)
    assert rs.pause_reason(RUN_S3) is None


def _seed_old_and_new(monkeypatch, broker, px):
    """A (11-24) and G (just before the instant) are old-arm entries; B's is after it."""
    for when, arm, sym in ((datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc), "A", "AAA"),
                           (RUN_CUT - timedelta(minutes=1), "G", "BBB"),
                           (RUN_CUT + timedelta(minutes=5), "B", "CCC")):
        _freeze_store_clock(monkeypatch, when)
        broker.store.apply_fill(client_order_id=f"seed-{arm}-{sym}", symbol=sym, side="buy", qty=1.0,
                                fill_price=px[sym], strategy_id=sid(arm))


def test_old_arm_sleeve_positions_are_sold_as_voided_rebase(paper_env, monkeypatch, wall):
    """With the re-based S3 registered: every sleeve position entered before
    the instant, any arm, is sold in full at the next cycle with
    ``voided_rebase``; one entered after it is a normal position."""
    _register_run_s3(monkeypatch)
    now = RUN_CUT + timedelta(minutes=30)  # 13:30 ET, regular hours
    px = {"AAA": 50.0, "BBB": 100.0, "CCC": 25.0, "DDD": 20.0}
    broker = _FakeBroker(px)
    _seed_old_and_new(monkeypatch, broker, px)
    _freeze_store_clock(monkeypatch, now)
    _at(monkeypatch, wall, now)
    rows = {s: _row(s, p, sector="Tech", signal="HOLD") for s, p in px.items()}
    report = _run(broker, rows=rows, now=now, payload=_payload([], decided=now - timedelta(minutes=2)))
    assert report.paper_session == "regular"
    held = {k: set(v) for k, v in _held(broker).items()}
    assert held.get(sid("B")) == {"CCC"}
    assert sid("A") not in held and sid("G") not in held
    assert _closed(broker, sid("A"))["AAA"]["close_reason"] == VOIDED_REBASE_CLOSE_REASON
    assert _closed(broker, sid("G"))["BBB"]["close_reason"] == VOIDED_REBASE_CLOSE_REASON
    assert [e["close_reason"] for e in _sleeve(report, "G")["exits"]] == [VOIDED_REBASE_CLOSE_REASON]


def test_old_arm_positions_are_sold_in_post_as_limits_at_a_fresh_bid(monkeypatch, tmp_path):
    """After the close (post session) the voided sells go out like every
    extended-hours exit: a LIMIT a buffer under a fresh bid, tagged ``post``;
    a voided name without a usable bid is held (retried), never sold at the
    close; the post-instant position is untouched."""
    from execution.broker_base import OrderSide, OrderType
    from tests.test_paper_extended_sessions_sleeves import _book, _payload as _q, _ras_env

    post = datetime(2026, 11, 25, 22, 0, tzinfo=timezone.utc)  # Wed 17:00 ET
    tr, _ras, _w = _ras_env(monkeypatch, tmp_path, post)
    monkeypatch.setattr("execution.risk_gate._wall_clock_utc", lambda: post)
    monkeypatch.setattr("shared.market_hours.is_us_market_open_now", lambda now: False)
    _register_run_s3(monkeypatch)
    px = {"AAA": 50.0, "BBB": 100.0, "CCC": 25.0}
    broker = tr._FakeBroker(dict(tr.PRICES, **px))
    _seed_old_and_new(monkeypatch, broker, px)
    _freeze_store_clock(monkeypatch, post)
    rows = {s: tr._row(s, p, sector="Tech", signal="HOLD") for s, p in px.items()}
    # AAA: a usable bid; BBB: too wide (no usable bid); CCC: usable.
    book = _book({"AAA": _q(49.95, 49.97, post), "BBB": _q(90.0, 100.0, post),
                  "CCC": _q(24.98, 24.99, post)}, post)
    report = tr._run(broker, rows=rows, now=post, payload=tr._payload([], decided=post),
                     market_open=lambda _n: False, quote_book=book)
    assert report.ran, report.reason
    assert report.paper_session == "post"
    sells = [i for i in broker.submitted if i.side is OrderSide.SELL]
    (aaa,) = [i for i in sells if i.symbol == "AAA"]
    assert aaa.order_type is OrderType.LIMIT and aaa.session == "post"
    assert aaa.limit_price == pytest.approx(
        49.95 * (1 - float(settings.PAPER_EXT_EXIT_LIMIT_BUFFER_BPS) / 1e4))
    assert _closed(broker, sid("A"))["AAA"]["close_reason"] == VOIDED_REBASE_CLOSE_REASON
    # No usable bid: not sent, still held for the next cycle.
    assert not [i for i in sells if i.symbol == "BBB"]
    assert "BBB" in _held(broker).get(sid("G"), {})
    g = [o for o in tr._sleeve(report, "G")["orders"] if o["symbol"] == "BBB"]
    assert g and g[0]["status"] == "skipped" and g[0]["error"] == "ext_spread_too_wide"
    # The post-instant position is a normal (HOLD) position.
    assert not [i for i in sells if i.symbol == "CCC"]
    assert "CCC" in _held(broker).get(sid("B"), {})


# ---------------------------------------------------------------------------
# Planner: capped arms against an uncapped control
# ---------------------------------------------------------------------------

def _cand(sym, kelly, sector=None):
    return {"symbol": sym, "outcome": "taken", "reason": "submitted", "sector": sector,
            "decision_price": 10.0, "effective_weight": 0.02, "kelly_target": kelly,
            "regime_multiplier": 0.6, "hmm_risk_on_probability": 0.6, "roc_20": 0.01,
            "rule_runup": "off", "rule_earnings": "off", "rule_cooldown": "off", "rule_caps": "off",
            "rule_regime": "pass", "fill_price": 10.0}


def _states(study):
    return {a: era.ArmState(frozenset(), 0) for a in study.arm_ids}


def test_capped_arms_use_live_capped_order_and_the_row_sector():
    # Live (uncapped) recorded no sector and its own dashboard order.
    cands = [_cand("LOW", 0.01), _cand("HIGH", 0.05), _cand("MID", 0.03)]
    rows = {s: {"Symbol": s, "Sector": "Tech", "Price": 10.0, "ATR": 1.0} for s in ("LOW", "HIGH", "MID")}
    plan = era.plan_entry_arm_legs(REAL_S3, cands, _states(REAL_S3), decided_at=AFTER,
                                   rows_by_symbol=rows, max_position_weight=0.10, kill_switch_active=False)
    assert plan.error is None
    assert plan.entered("A") == ["LOW", "HIGH", "MID"]  # uncapped: live's order, every name
    # B (sector cap 2): the two best by Kelly Target, the third Tech name capped.
    assert plan.entered("B") == ["HIGH", "MID"] and plan.decisions["B"]["LOW"] == "sector_cap"
    # G (daily cap 3): all three, by Kelly Target.
    assert plan.entered("G") == ["HIGH", "MID", "LOW"]
    # Without the row's sector B would have bucketed them as UNKNOWN; with it,
    # a name in another sector is not capped.
    rows["LOW"]["Sector"] = "Energy"
    plan2 = era.plan_entry_arm_legs(REAL_S3, cands, _states(REAL_S3), decided_at=AFTER,
                                    rows_by_symbol=rows, max_position_weight=0.10, kill_switch_active=False)
    assert sorted(plan2.entered("B")) == ["HIGH", "LOW", "MID"]


@pytest.mark.parametrize("arm", list("BCDEFG"))
def test_every_treatment_arm_differs_from_the_uncapped_control_by_one_rule(arm):
    a, p = REAL_S3.entry_profiles["A"], REAL_S3.entry_profiles[arm]
    assert (a.max_new_entries_per_day, a.max_positions_per_sector, a.max_runup_20d) == (None, None, None)
    diffs = [f for f in ("max_new_entries_per_day", "max_positions_per_sector", "max_runup_20d",
                         "regime_size_floor", "regime_veto") if getattr(p, f) != getattr(a, f)]
    assert len(diffs) == 1
