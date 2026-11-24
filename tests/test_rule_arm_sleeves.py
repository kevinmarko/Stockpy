"""tests/test_rule_arm_sleeves.py

Rule-arm paper sleeves (``execution/rule_arm_sleeves.py``, S3 Stage 2): every
arm of the S3 entry study, arm A included, paper-traded as its own sleeve
against a real file-backed paper ledger.

* gates (enabled, ADVISORY_ONLY, going live, market closed) place nothing;
* golden: the A sleeve buys exactly live's taken set from a recorded cycle;
* each arm's one difference (B sector cap off, C run-up cap, D/E regime
  sizing, F regime veto, G daily cap);
* exits: signal sell, ATR stop anchored on the entry snapshot, missing row holds;
* the sleeve's own stop cooldown blocks re-entry;
* combined gross cap, idempotent re-run, may_persist re-check, deadline;
* a paused study runs exits only; stale candidates open nothing;
* isolation: rulearm strategy ids + experiment_arm, never main_pipeline.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

import pytest

import execution.rule_arm_sleeves as ras
from execution.forward_test_sleeves import _qty
from execution.rule_studies import get_study, pause_reason
from settings import settings

S3 = get_study("s3_entry_rules")
STUDY = S3.study_id
# Wed 2026-11-25 10:00 ET (the study's start date): regular hours.
NOW = datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc)
# Mon 2026-11-30 10:00 ET and Tue 12-01 10:00 ET: later sessions.
LATER = datetime(2026, 11, 30, 15, 0, tzinfo=timezone.utc)
LATER2 = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)
CASH = 5000.0


def sid(arm: str) -> str:
    return f"rulearm/{STUDY}/{arm}"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

class _FakeBroker:
    """FMPPaperBroker's ledger path: fills at the symbol's quote, records the
    decision context and forwards experiment_arm like the real broker."""

    def __init__(self, quotes: Dict[str, float], store: Any = None):
        from data.paper_account_store import PaperAccountStore
        import tempfile

        self.store = store if store is not None else PaperAccountStore(
            f"sqlite:///{tempfile.mkdtemp(prefix='rule_arm_sleeves_')}/paper.db")
        self.quotes = dict(quotes)
        self.submitted: List[Any] = []

    async def get_open_positions(self):
        out = []
        for p in self.store.get_open_positions():
            px = self.quotes.get(p.symbol.upper(), p.avg_entry_price)
            out.append(dataclasses.replace(
                p, market_value=p.qty * px, unrealized_pl=(px - p.avg_entry_price) * p.qty,
                mark_is_estimated=False))
        return out

    async def get_account(self):
        return self.store.get_account()

    async def submit_order(self, intent):
        from execution.broker_base import OrderResult, OrderStatus
        from execution.trade_context import apply_fill_kwargs

        self.submitted.append(intent)
        px = self.quotes[intent.symbol]
        arm = {"experiment_arm": intent.experiment_arm} if intent.experiment_arm else {}
        ok = self.store.apply_fill(
            client_order_id=intent.client_order_id, symbol=intent.symbol,
            side=intent.side.value, qty=intent.qty, fill_price=px,
            strategy_id=intent.strategy_id, **arm,
            **apply_fill_kwargs(getattr(intent, "decision_context", None)))
        return OrderResult(intent.client_order_id, "b1",
                           OrderStatus.FILLED if ok else OrderStatus.REJECTED,
                           filled_qty=intent.qty if ok else 0.0, filled_avg_price=px)


class _Pacer:
    def __init__(self):
        self.calls = 0

    async def wait_for_slot(self):
        self.calls += 1


def _freeze_store_clock(monkeypatch, when: datetime) -> None:
    import data.paper_account_store as pas

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return when if tz is not None else when.replace(tzinfo=None)

        @classmethod
        def utcnow(cls):
            return when.replace(tzinfo=None)

    monkeypatch.setattr(pas, "datetime", _Frozen)


@pytest.fixture
def paper_env(monkeypatch):
    for name, value in {
        "RULE_ARM_SLEEVES_ENABLED": True, "ADVISORY_ONLY": False, "PAPER_TRADING": True,
        "RULE_ARM_SLEEVE_CASH": CASH, "RULE_ARM_MAX_ACCOUNT_FRACTION": 0.25,
        "FORWARD_TEST_SKIP_REGIME_GATES": True, "MAX_ORDER_RATE_PER_MIN": 1000,
        "RISK_GATE_ENFORCE_MARKET_HOURS": True, "MAX_POSITION_WEIGHT": 1.0,
        # The live paper control = arm A's profile, so the study is unpaused.
        "ENTRY_DECISION_LOG_ENABLED": True, "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY": 0,
        "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR": 2, "PAPER_PIPELINE_MAX_RUNUP_20D": 0.0,
        "HMM_BEAR_MIN_SIZE_MULTIPLIER": 0.25, "PAPER_PIPELINE_SKIP_REGIME_GATES": True,
        "HMM_REGIME_GATE_MODE": "size_down", "PAPER_PIPELINE_ATR_STOP_MULTIPLE": 2.5,
        "PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS": 5,
    }.items():
        monkeypatch.setattr(settings, name, value, raising=False)
    monkeypatch.setattr("execution.broker_selection.resolve_broker_backend", lambda: "fmp_paper")
    monkeypatch.setattr("execution.kill_switch.GlobalKillSwitch.is_active",
                        lambda self, *a, **k: False, raising=False)
    _freeze_store_clock(monkeypatch, NOW)
    yield


def _row(sym, price, *, sector="Tech", atr=1.0, signal="BUY"):
    return {"Symbol": sym, "Price": price, "ATR": atr, "Sector": sector,
            "Action Signal": signal, "Market Cap": 5e10}


def _cand(sym, outcome="taken", reason="submitted", *, sector="Tech", price=20.0, ew=0.04,
          kelly=None, rm=0.3, p=0.3, roc=0.01, regime=None, **kw):
    d = {
        "symbol": sym, "outcome": outcome, "reason": reason, "sector": sector,
        "decision_price": price, "fill_price": price if outcome == "taken" else None,
        "effective_weight": ew, "kelly_target": ew if kelly is None else kelly,
        "regime_multiplier": rm, "hmm_risk_on_probability": p, "roc_20": roc,
        "rule_runup": None, "rule_earnings": "off", "rule_cooldown": "off", "rule_caps": None,
        "rule_regime": regime,
    }
    d.update(kw)
    return d


def _skip(sym, reason, **kw):
    kw.setdefault("ew", None)
    kw.setdefault("kelly", 0.04)
    return _cand(sym, "skipped", reason, **kw)


PRICES = {"AAA": 50.0, "BBB": 100.0, "CCC": 25.0, "DDD": 20.0, "EEE": 10.0,
          "FFF": 40.0, "GGG": 80.0}
SECTORS = {"AAA": "Tech", "BBB": "Tech", "CCC": "Tech", "DDD": "Health", "EEE": "Energy",
           "FFF": "Financials", "GGG": "Utilities"}

# A recorded live cycle (processing order). Live took AAA, BBB, EEE, FFF, GGG;
# CCC hit live's sector cap (two Tech names this cycle), DDD the earnings
# blackout (shared by every arm). EEE ran up 20% in 20 days (arm C's cap);
# the regime vetoes FFF (arm F). p = 0.3 < arm D's 0.5 floor.
RECORDED = [
    _cand("AAA", price=50.0),
    _cand("BBB", price=100.0),
    _skip("CCC", "sector_cap", price=25.0),
    _skip("DDD", "earnings_within_blackout", sector="Health", price=20.0),
    _cand("EEE", sector="Energy", price=10.0, roc=0.20),
    _cand("FFF", sector="Financials", price=40.0, regime="hmm_regime"),
    _cand("GGG", sector="Utilities", price=80.0),
]
LIVE_TAKEN = {"AAA", "BBB", "EEE", "FFF", "GGG"}


def _rows(prices=None, **overrides) -> Dict[str, Dict[str, Any]]:
    prices = prices or PRICES
    out = {s: _row(s, px, sector=SECTORS.get(s, "Tech")) for s, px in prices.items()}
    for s, row in overrides.items():
        if row is None:
            out.pop(s, None)
        else:
            out[s] = row
    return out


def _payload(cands=RECORDED, *, decided=None, kill=False):
    return {"cycle_id": "cycle-1", "decided_at": decided or (NOW - timedelta(minutes=2)),
            "candidates": list(cands), "kill_switch_active": kill}


def _run(broker, *, cands=RECORDED, rows=None, now=NOW, payload=None, **kw) -> ras.RuleArmSleeveReport:
    kw.setdefault("pacer", _Pacer())
    kw.setdefault("market_open", lambda _n: True)
    return asyncio.run(ras.run_rule_arm_sleeves(
        entry_candidates=payload if payload is not None else _payload(cands),
        rows_by_symbol=rows if rows is not None else _rows(), now=now, broker=broker, **kw))


def _held(broker) -> Dict[str, Dict[str, float]]:
    out: Dict[str, Dict[str, float]] = {}
    for p in broker.store.get_open_positions():
        out.setdefault(p.strategy_id, {})[p.symbol] = p.qty
    return out


def _sleeve(report, arm) -> Dict[str, Any]:
    return next(s for s in report.sleeves if s["strategy_id"] == sid(arm))


def _closed(broker, strategy_id) -> Dict[str, Dict[str, Any]]:
    return {t["symbol"]: t for t in broker.store.get_full_closed_trades()
            if t["strategy_id"] == strategy_id}


def test_fixture_matches_arm_a_so_the_study_is_unpaused(paper_env):
    assert pause_reason(S3) is None


# ---------------------------------------------------------------------------
# Gates
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("setting,value,needle", [
    ("RULE_ARM_SLEEVES_ENABLED", False, "RULE_ARM_SLEEVES_ENABLED"),
    ("ADVISORY_ONLY", True, "ADVISORY_ONLY"),
])
def test_settings_gates_place_nothing(paper_env, monkeypatch, setting, value, needle):
    monkeypatch.setattr(settings, setting, value, raising=False)
    broker = _FakeBroker(PRICES)
    report = _run(broker)
    assert not report.ran and needle in report.reason
    assert broker.submitted == [] and broker.store.get_open_positions() == []


def test_going_live_and_closed_market_place_nothing(paper_env, monkeypatch):
    broker = _FakeBroker(PRICES)
    report = _run(broker, market_open=lambda _n: False)
    assert not report.ran and report.reason == "US market closed"
    monkeypatch.setattr("execution.broker_selection.resolve_broker_backend", lambda: None)
    report = _run(broker)
    assert not report.ran and "going live" in report.reason
    assert broker.submitted == []


def test_kill_switch_stops_every_order(paper_env, monkeypatch):
    monkeypatch.setattr("execution.kill_switch.GlobalKillSwitch.is_active",
                        lambda self, *a, **k: True, raising=False)
    broker = _FakeBroker(PRICES)
    report = _run(broker)
    orders = [o for s in report.sleeves for o in s["orders"]]
    assert orders and broker.submitted == []
    assert orders[0]["status"] == "kill_switch"
    assert all(o["status"] in ("kill_switch", "skipped") for o in orders)


def test_never_raises_on_a_broken_broker(paper_env):
    class _Broken(_FakeBroker):
        async def get_open_positions(self):
            raise RuntimeError("ledger down")

    report = _run(_Broken(PRICES))
    assert not report.ran and report.reason.startswith("failed: RuntimeError")
    json.dumps(report.to_dict(), allow_nan=False)


# ---------------------------------------------------------------------------
# Entries: golden arm A and each arm's one difference
# ---------------------------------------------------------------------------

def test_arm_a_sleeve_buys_exactly_lives_taken_set(paper_env):
    broker = _FakeBroker(PRICES)
    report = _run(broker)
    assert report.ran, report.reason
    held = _held(broker)
    assert set(held[sid("A")]) == LIVE_TAKEN
    # Sized at live's effective weight x the $5,000 sleeve / the row price.
    for s in LIVE_TAKEN:
        assert held[sid("A")][s] == pytest.approx(_qty(0.04 * CASH / PRICES[s]))
    a = _sleeve(report, "A")
    assert a["skips"]["sector_cap"] == 1 and a["skips"]["live:earnings_within_blackout"] == 1
    assert a["entries_allowed"] is True and a["experiment_arm"] == f"{STUDY}:A"
    assert report.studies[STUDY]["entry_reason"] is None
    json.dumps(report.to_dict(), allow_nan=False)


def test_each_arm_changes_one_rule(paper_env):
    broker = _FakeBroker(PRICES)
    report = _run(broker)
    held = {k: set(v) for k, v in _held(broker).items()}
    assert held[sid("B")] == LIVE_TAKEN | {"CCC"}          # sector cap off
    assert held[sid("C")] == LIVE_TAKEN - {"EEE"}          # run-up cap 0.10
    assert held[sid("D")] == LIVE_TAKEN and held[sid("E")] == LIVE_TAKEN
    assert held[sid("F")] == LIVE_TAKEN - {"FFF"}          # regime veto
    assert held[sid("G")] == {"AAA", "BBB", "EEE"}         # 3 entries a day
    assert _sleeve(report, "C")["skips"]["runup_20d_above_max"] == 1
    assert _sleeve(report, "F")["skips"]["regime_veto:hmm_regime"] == 1
    assert _sleeve(report, "G")["skips"]["daily_entry_cap"] == 2
    # D and E: the regime level rescales the weight (p = 0.3, live mult 0.3).
    qty = _held(broker)
    assert qty[sid("D")]["AAA"] == pytest.approx(_qty(0.04 * 0.5 / 0.3 * CASH / 50.0))
    assert qty[sid("E")]["AAA"] == pytest.approx(_qty(0.04 * 1.0 / 0.3 * CASH / 50.0))


def test_entry_snapshot_records_atr_and_the_arm(paper_env):
    broker = _FakeBroker(PRICES)
    _run(broker)
    from data.paper_account_store import PaperPosition, session_scope

    with session_scope(broker.store.Session) as s:
        snap_id = (s.query(PaperPosition.entry_snapshot_id)
                   .filter(PaperPosition.strategy_id == sid("B"),
                           PaperPosition.symbol == "CCC").scalar())
    snap = broker.store.get_entry_snapshot(snap_id)
    assert snap["provenance_tag"] == f"rule_arm:{STUDY}:B"
    assert snap["experiment_arm"] == f"{STUDY}:B"
    ind = json.loads(snap["key_indicators_json"])
    assert ind["atr_at_entry"] == 1.0 and ind["sector"] == "Tech"
    assert ind["rule_arm"]["arm"] == "B" and ind["rule_arm"]["live_reason"] == "sector_cap"


def test_unmeasured_quote_opens_nothing(paper_env):
    broker = _FakeBroker(PRICES)
    rows = _rows(AAA=dict(_row("AAA", float("nan")), Price=None))
    report = _run(broker, rows=rows)
    assert "AAA" not in _held(broker)[sid("A")]
    assert _sleeve(report, "A")["skips"][ras.SKIP_QUOTE_UNMEASURED] == 1


def test_gross_cap_skips_new_exposure(paper_env, monkeypatch):
    # Account equity x 0.005 leaves room for a few $200 entries only.
    monkeypatch.setattr(settings, "RULE_ARM_MAX_ACCOUNT_FRACTION", 0.005, raising=False)
    broker = _FakeBroker(PRICES)
    report = _run(broker)
    total = sum(q * PRICES[s] for d in _held(broker).values() for s, q in d.items())
    assert total <= report.gross_cap + 1e-6
    assert sum(s["skips"].get(ras.SKIP_GROSS_CAP, 0) for s in report.sleeves) > 0
    # Admitted round-robin: the first entry of several sleeves, not all of A's.
    assert len({p.strategy_id for p in broker.store.get_open_positions()}) > 1


def test_rerun_of_the_same_cycle_is_a_no_op(paper_env):
    broker = _FakeBroker(PRICES)
    _run(broker)
    n, held = len(broker.submitted), _held(broker)
    orders_before = len(broker.store.get_full_orders(limit=1000))
    report = _run(broker)
    assert report.ran and len(broker.submitted) == n
    assert _held(broker) == held
    assert len(broker.store.get_full_orders(limit=1000)) == orders_before
    assert _sleeve(report, "A")["skips"]["already_open"] == len(LIVE_TAKEN)


def test_may_persist_turning_false_stops_orders(paper_env):
    calls = {"n": 0}

    def _gate():
        calls["n"] += 1
        return calls["n"] <= 3  # the start-of-day check + two orders

    broker = _FakeBroker(PRICES)
    report = _run(broker, may_persist=_gate)
    assert len(broker.submitted) == 2
    skipped = [o for s in report.sleeves for o in s["orders"] if o["error"] == ras.SKIP_ABANDONED]
    assert skipped and all(o["status"] == "skipped" for o in skipped)


def test_deadline_defers_the_rest(paper_env):
    broker = _FakeBroker(PRICES)
    # The budget runs out once three orders have gone.
    report = _run(broker, clock=lambda: 1000.0 if len(broker.submitted) >= 3 else 0.0,
                  deadline_s=500.0)
    assert report.ran and report.deferred > 0
    deferred = [o for s in report.sleeves for o in s["orders"] if o["status"] == "deferred"]
    assert len(deferred) == report.deferred
    assert len(broker.submitted) == 3


def test_stale_candidates_open_nothing(paper_env, monkeypatch):
    # Candidates decided in the previous session (11-25) seen on 11-30.
    _freeze_store_clock(monkeypatch, LATER)
    broker = _FakeBroker(PRICES)
    report = _run(broker, now=LATER, payload=_payload(decided=NOW))
    assert report.ran and broker.submitted == []
    assert report.studies[STUDY]["entry_reason"] == ras.ENTRY_STALE
    for payload in (None, {}, {"decided_at": LATER}):
        report = asyncio.run(ras.run_rule_arm_sleeves(
            entry_candidates=payload, rows_by_symbol=_rows(), now=LATER, broker=broker,
            market_open=lambda _n: True, pacer=_Pacer()))
        assert report.ran and broker.submitted == []


def test_before_the_study_start_opens_nothing(paper_env, monkeypatch):
    early = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)
    _freeze_store_clock(monkeypatch, early)
    broker = _FakeBroker(PRICES)
    report = _run(broker, now=early, payload=_payload(decided=early - timedelta(minutes=1)))
    assert broker.submitted == []
    assert report.studies[STUDY]["entry_reason"] == ras.ENTRY_BEFORE_START


# ---------------------------------------------------------------------------
# Exits
# ---------------------------------------------------------------------------

def _seed(broker):
    report = _run(broker)
    assert set(_held(broker)[sid("A")]) == LIVE_TAKEN
    return report


def test_exits_signal_sell_atr_stop_and_missing_row_holds(paper_env, monkeypatch):
    broker = _FakeBroker(PRICES)
    _seed(broker)
    _freeze_store_clock(monkeypatch, LATER)
    prices = dict(PRICES, BBB=97.0)
    broker.quotes = prices
    rows = _rows(prices,
                 AAA=_row("AAA", 50.0, signal="SELL"),
                 # Entry ATR 1.0 -> stop 100 - 2.5 = 97.5: 97 triggers. The
                 # current ATR (10) would not: the stop is anchored on entry.
                 BBB=_row("BBB", 97.0, atr=10.0, signal="HOLD"),
                 EEE=None,
                 FFF=_row("FFF", 40.0, sector="Financials", signal="HOLD"),
                 GGG=_row("GGG", 80.0, sector="Utilities", signal="HOLD"))
    report = _run(broker, now=LATER, rows=rows, payload=None)
    a = _sleeve(report, "A")
    reasons = {e["symbol"]: e["close_reason"] for e in a["exits"]}
    assert reasons == {"AAA": "signal_sell", "BBB": "stop_atr"}
    assert a["held_no_row"] == ["EEE"]
    assert set(_held(broker)[sid("A")]) == {"EEE", "FFF", "GGG"}
    closed = _closed(broker, sid("A"))
    assert closed["AAA"]["close_reason"] == "signal_sell"
    assert closed["BBB"]["close_reason"] == "stop_atr"
    # The paused-or-not exits use every sleeve: B sold its AAA too.
    assert _closed(broker, sid("B"))["AAA"]["close_reason"] == "signal_sell"


def test_stop_cooldown_blocks_re_entry(paper_env, monkeypatch):
    broker = _FakeBroker(PRICES)
    _seed(broker)
    _freeze_store_clock(monkeypatch, LATER)
    prices = dict(PRICES, BBB=97.0)
    broker.quotes = prices
    _run(broker, now=LATER, rows=_rows(prices), payload=None)
    assert "BBB" not in _held(broker)[sid("A")]
    _freeze_store_clock(monkeypatch, LATER2)
    payload = _payload([_cand("BBB", price=97.0), _cand("HHH", sector="Energy", price=10.0)],
                       decided=LATER2 - timedelta(minutes=1))
    rows = _rows(dict(prices, HHH=10.0))
    broker.quotes = dict(prices, HHH=10.0)
    report = _run(broker, now=LATER2, rows=rows, payload=payload)
    held = _held(broker)[sid("A")]
    assert "BBB" not in held and "HHH" in held
    assert _sleeve(report, "A")["skips"]["stop_reentry_cooldown"] == 1


def test_paused_study_runs_exits_only(paper_env, monkeypatch):
    broker = _FakeBroker(PRICES)
    _seed(broker)
    monkeypatch.setattr(settings, "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR", 3, raising=False)
    assert pause_reason(S3) is not None
    _freeze_store_clock(monkeypatch, LATER)
    rows = _rows(dict(PRICES, HHH=10.0), AAA=_row("AAA", 50.0, signal="SELL"))
    broker.quotes = dict(PRICES, HHH=10.0)
    payload = _payload([_cand("HHH", sector="Energy", price=10.0)],
                       decided=LATER - timedelta(minutes=1))
    report = _run(broker, now=LATER, rows=rows, payload=payload)
    assert report.studies[STUDY]["paused"]
    assert report.studies[STUDY]["entry_reason"].startswith(ras.ENTRY_PAUSED)
    held = _held(broker)
    assert all("HHH" not in v for v in held.values())
    assert all("AAA" not in held.get(sid(a), {}) for a in S3.arm_ids)
    sides = {o["side"] for s in report.sleeves for o in s["orders"]}
    assert sides == {"sell"}


# ---------------------------------------------------------------------------
# Isolation
# ---------------------------------------------------------------------------

def test_sleeve_orders_are_tagged_and_never_main_pipeline(paper_env):
    from execution.module_sleeve_ids import is_paper_sleeve_strategy

    broker = _FakeBroker(PRICES)
    _run(broker)
    assert broker.submitted
    for intent in broker.submitted:
        assert intent.strategy_id.startswith(f"rulearm/{STUDY}/")
        assert intent.experiment_arm == f"{STUDY}:{intent.strategy_id[-1]}"
        assert is_paper_sleeve_strategy(intent.strategy_id)
    for p in broker.store.get_open_positions():
        assert p.experiment_arm == f"{STUDY}:{p.strategy_id[-1]}"
    assert broker.store.open_position_symbols("main_pipeline") == set()
    assert broker.store.count_filled_buys_between(
        "main_pipeline", NOW - timedelta(days=1), NOW + timedelta(days=1)) == 0


def test_report_to_dict_is_json_safe(paper_env):
    broker = _FakeBroker(PRICES)
    report = _run(broker)
    d = report.to_dict()
    text = json.dumps(d, allow_nan=False)
    assert json.loads(text)["session_date"] == "2026-11-25"
    assert {s["arm"] for s in d["sleeves"]} == set(S3.arm_ids)


def test_daily_cap_counts_the_sleeves_fills_earlier_this_session(paper_env):
    broker = _FakeBroker(dict(PRICES, HHH=10.0))
    _seed(broker)
    payload = _payload([_cand("HHH", sector="Energy", price=10.0)],
                       decided=NOW + timedelta(minutes=10))
    report = _run(broker, now=NOW + timedelta(minutes=12), rows=_rows(dict(PRICES, HHH=10.0)),
                  payload=payload)
    held = _held(broker)
    assert "HHH" in held[sid("A")] and "HHH" not in held[sid("G")]
    assert _sleeve(report, "G")["skips"]["daily_entry_cap"] == 1
