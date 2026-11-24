"""tests/test_rule_arm_sleeves.py

Rule-arm paper sleeves (``execution/rule_arm_sleeves.py``, S3 Stage 2): the
S3 entry-study arms paper-traded as their own sleeves against a real
file-backed paper ledger.

* gates (enabled, ADVISORY_ONLY, going live, market closed by the caller's
  clock or by the real wall clock) place nothing;
* golden: the A sleeve buys exactly live's taken set, with an empty and with
  a non-empty main_pipeline book; live's earlier entries count in the daily cap;
* the non-control arms' seed: main_pipeline's book minus what sleeve A
  mirrored counts in their sector and daily caps (the 2026-11-24 live case),
  a name A mirrored never does (review wave 2's case), A's plans do not
  depend on it, and unknown A holdings fail closed;
* each run arm's one difference (B sector cap off, C run-up cap, F regime
  veto, G daily cap); D and E (sizing only) get no sleeve;
* cap slots are spent only on accepted orders;
* sizing on the live quote with the common weight scale; equity net of open
  entry fees; estimated marks report no equity;
* exits: signal sell, ATR stop anchored on the entry snapshot, missing row
  holds (``holds``), ``row_lost`` after 3 sessions; the stop cooldown;
* capacity: per-sleeve budget, account backstop, main_pipeline cash reserve,
  each written to capacity_skips.jsonl;
* idempotent re-run, may_persist re-check, deadline, rotation, regime skip set;
* a paused study runs exits only; stale candidates open nothing;
* isolation: rulearm strategy ids + experiment_arm, never main_pipeline.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import date, datetime, timedelta, timezone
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
# Later regular-hours sessions: Mon 11-30, Tue 12-01, Wed 12-02.
LATER = datetime(2026, 11, 30, 15, 0, tzinfo=timezone.utc)
LATER2 = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)
LATER3 = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)
CASH = 5000.0
SCALE = 0.5
RUN_ARMS = ("A", "B", "C", "F", "G")


def sid(arm: str) -> str:
    return f"rulearm/{STUDY}/{arm}"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

class _FakeBroker:
    """FMPPaperBroker's ledger path: quotes and fills at ``quotes``, records
    the decision context and forwards experiment_arm like the real broker."""

    def __init__(self, quotes: Dict[str, float], store: Any = None, fee: float = 0.0):
        from data.paper_account_store import PaperAccountStore
        import tempfile

        self.store = store if store is not None else PaperAccountStore(
            f"sqlite:///{tempfile.mkdtemp(prefix='rule_arm_sleeves_')}/paper.db")
        self.quotes = dict(quotes)
        self.fee = fee
        self.submitted: List[Any] = []
        self.estimated: set = set()
        self.quote_calls: List[str] = []

    async def get_live_quote_price(self, symbol):
        self.quote_calls.append(symbol)
        return self.quotes.get(symbol)

    async def get_open_positions(self):
        out = []
        for p in self.store.get_open_positions():
            px = self.quotes.get(p.symbol.upper(), p.avg_entry_price)
            out.append(dataclasses.replace(
                p, market_value=p.qty * px, unrealized_pl=(px - p.avg_entry_price) * p.qty,
                mark_is_estimated=p.symbol.upper() in self.estimated))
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
            commission_and_fees=self.fee, strategy_id=intent.strategy_id, **arm,
            **apply_fill_kwargs(getattr(intent, "decision_context", None)))
        return OrderResult(intent.client_order_id, "b1",
                           OrderStatus.FILLED if ok else OrderStatus.REJECTED,
                           filled_qty=intent.qty if ok else 0.0, filled_avg_price=px)


class _Pacer:
    def __init__(self):
        self.calls = 0

    async def wait_for_slot(self):
        self.calls += 1


class _Wall:
    """The pinned real clock (ras._wall_now) and its market-hours check."""

    def __init__(self, at: datetime):
        self.at = at
        self.open_override = None

    def now(self) -> datetime:
        return self.at

    def is_open(self, at: datetime) -> bool:
        from shared.market_hours import is_us_market_open

        if self.open_override is not None:
            return self.open_override(at)
        return is_us_market_open(at)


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
def wall(monkeypatch):
    w = _Wall(NOW)
    monkeypatch.setattr(ras, "_wall_now", w.now)
    monkeypatch.setattr(ras, "_market_open_now", w.is_open)
    return w


@pytest.fixture
def paper_env(monkeypatch, wall, tmp_path):
    for name, value in {
        "RULE_ARM_SLEEVES_ENABLED": True, "ADVISORY_ONLY": False, "PAPER_TRADING": True,
        "RULE_ARM_SLEEVE_CASH": CASH, "RULE_ARM_MAX_ACCOUNT_FRACTION": 0.30,
        "RULE_ARM_SLEEVE_WEIGHT_SCALE": SCALE, "OUTPUT_DIR": tmp_path,
        "FORWARD_TEST_SKIP_REGIME_GATES": True, "MAX_ORDER_RATE_PER_MIN": 1000,
        "RISK_GATE_ENFORCE_MARKET_HOURS": True, "MAX_POSITION_WEIGHT": 1.0,
        "MACRO_REGIME_GATE_ENABLED": False,  # S3 baseline: the macro gate as deployed (off)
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
    yield tmp_path


def _at(monkeypatch, wall, when: datetime) -> None:
    """Move the store clock and the wall clock to ``when``."""
    _freeze_store_clock(monkeypatch, when)
    wall.at = when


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
          "FFF": 40.0, "GGG": 80.0, "HHH": 10.0, "XXX": 30.0, "YYY": 60.0}
SECTORS = {"AAA": "Tech", "BBB": "Tech", "CCC": "Tech", "DDD": "Health", "EEE": "Energy",
           "FFF": "Financials", "GGG": "Utilities", "HHH": "Energy", "XXX": "Tech",
           "YYY": "Tech"}

# A recorded live cycle (processing order), main_pipeline holding nothing at
# its start. Live took AAA, BBB, EEE, FFF, GGG; CCC hit live's sector cap (two
# Tech names this cycle), DDD the earnings blackout (shared by every arm).
# EEE ran up 20% in 20 days (arm C's cap); the regime vetoes FFF (arm F).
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


def _payload(cands=RECORDED, *, decided=None, kill=False, open_at_start=()):
    return {"cycle_id": "cycle-1", "decided_at": decided or (NOW - timedelta(minutes=2)),
            "candidates": list(cands), "kill_switch_active": kill,
            "open_at_start": [{"symbol": s, "entry_ts": None} for s in open_at_start]}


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


def _qty_for(weight, price, equity=CASH):
    return _qty(SCALE * weight * equity / price)


def _capacity_lines(output_dir) -> List[Dict[str, Any]]:
    path = output_dir / ras.STATE_DIRNAME / ras.CAPACITY_FILENAME
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def test_fixture_matches_arm_a_so_the_study_is_unpaused(paper_env):
    assert pause_reason(S3) is None


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

def test_sizing_only_arms_are_d_and_e():
    assert ras.sizing_only_arms(S3) == frozenset({"D", "E"})


def test_rotation_is_deterministic_and_moves_daily():
    ids = [sid(a) for a in S3.arm_ids]
    a = ras.rotated(ids, date(2026, 11, 25))
    assert a == ras.rotated(list(reversed(ids)), date(2026, 11, 25))
    assert sorted(a) == sorted(ids)
    firsts = {ras.rotated(ids, date(2026, 11, 25) + timedelta(days=i))[0] for i in range(7)}
    assert len(firsts) == 7


def test_regime_skip_follows_the_main_pipeline_switch(paper_env, monkeypatch):
    class _Macro:
        data_unavailable = True

    monkeypatch.setattr(settings, "PAPER_PIPELINE_SKIP_REGIME_GATES", True, raising=False)
    monkeypatch.setattr(settings, "FORWARD_TEST_SKIP_REGIME_GATES", False, raising=False)
    assert ras.regime_risk_skip(None) == frozenset({"hmm_regime", "macro_kill_switch"})
    assert ras.regime_risk_skip(_Macro()) == frozenset({"hmm_regime"})
    report = _run(_FakeBroker(PRICES))
    assert report.skipped_risk_checks == ["hmm_regime", "macro_kill_switch"]
    monkeypatch.setattr(settings, "PAPER_PIPELINE_SKIP_REGIME_GATES", False, raising=False)
    monkeypatch.setattr(settings, "FORWARD_TEST_SKIP_REGIME_GATES", True, raising=False)
    assert ras.regime_risk_skip(None) == frozenset()
    report = _run(_FakeBroker(PRICES))
    assert report.skipped_risk_checks == []


# ---------------------------------------------------------------------------
# Gates and the real clock
# ---------------------------------------------------------------------------

def test_advisory_only_places_nothing(paper_env, monkeypatch):
    monkeypatch.setattr(settings, "ADVISORY_ONLY", True, raising=False)
    broker = _FakeBroker(PRICES)
    report = _run(broker)
    assert not report.ran and "ADVISORY_ONLY" in report.reason
    assert broker.submitted == [] and broker.store.get_open_positions() == []
    # Off as well: still nothing at all (no exits either).
    monkeypatch.setattr(settings, "RULE_ARM_SLEEVES_ENABLED", False, raising=False)
    assert not _run(broker).ran and broker.submitted == []


def test_disabled_runs_exits_only_and_never_strands_positions(paper_env, monkeypatch, wall):
    """RULE_ARM_SLEEVES_ENABLED off: held rule-arm positions still exit
    (signal sell, ATR stop), nothing new opens, no cycle_ran row."""
    broker = _FakeBroker(PRICES)
    _seed(broker)
    n_lines = len(_capacity_lines(paper_env))
    monkeypatch.setattr(settings, "RULE_ARM_SLEEVES_ENABLED", False, raising=False)
    _at(monkeypatch, wall, LATER)
    prices = dict(PRICES, BBB=97.0)
    broker.quotes = prices
    rows = _hold_rows(prices, AAA=_row("AAA", 50.0, signal="SELL"))
    payload = _payload([_cand("HHH", sector="Energy", price=10.0)], decided=LATER - timedelta(minutes=1))
    report = _run(broker, now=LATER, rows=rows, payload=payload)
    assert report.ran and report.reason == ras.ENTRY_DISABLED
    assert report.studies[STUDY]["entry_reason"] == ras.ENTRY_DISABLED
    a = _sleeve(report, "A")
    assert {e["symbol"]: e["close_reason"] for e in a["exits"]} == {"AAA": "signal_sell", "BBB": "stop_atr"}
    assert a["entries_allowed"] is False
    assert {o["side"] for s in report.sleeves for o in s["orders"]} == {"sell"}
    assert all("HHH" not in v for v in _held(broker).values())
    assert len(_capacity_lines(paper_env)) == n_lines  # entries not evaluated: no coverage row
    # ADVISORY_ONLY / going live / market closed still place nothing at all.
    monkeypatch.setattr(settings, "ADVISORY_ONLY", True, raising=False)
    n = len(broker.submitted)
    rows = _hold_rows(prices, EEE=_row("EEE", 10.0, sector="Energy", signal="SELL"))
    assert not _run(broker, now=LATER, rows=rows, payload=None).ran and len(broker.submitted) == n


def test_going_live_and_closed_market_place_nothing(paper_env, monkeypatch):
    broker = _FakeBroker(PRICES)
    report = _run(broker, market_open=lambda _n: False)
    assert not report.ran and report.reason == "US market closed"
    monkeypatch.setattr("execution.broker_selection.resolve_broker_backend", lambda: None)
    report = _run(broker)
    assert not report.ran and "going live" in report.reason
    assert broker.submitted == []


def test_broker_clock_open_but_wall_clock_after_close_places_nothing(paper_env, wall):
    wall.at = datetime(2026, 11, 25, 21, 30, tzinfo=timezone.utc)  # 16:30 ET
    broker = _FakeBroker(PRICES)
    report = _run(broker, now=NOW, market_open=lambda _n: True)
    assert not report.ran and report.reason == "US market closed (wall clock)"
    assert broker.submitted == []


def test_wall_clock_closing_mid_run_stops_ordering(paper_env, wall):
    broker = _FakeBroker(PRICES)
    wall.open_override = lambda _at: len(broker.submitted) < 2
    report = _run(broker)
    assert report.ran and len(broker.submitted) == 2
    closed = [o for s in report.sleeves for o in s["orders"] if o["error"] == ras.SKIP_MARKET_CLOSED]
    assert closed and all(o["status"] == "skipped" for o in closed)


def test_risk_gate_is_judged_at_the_real_time(paper_env, wall, monkeypatch):
    from execution.order_manager import OrderManager

    seen: List[datetime] = []
    orig = OrderManager.submit_order_with_idempotency

    async def _spy(self, intent, *, timestamp=None, risk_context=None):
        seen.append(risk_context.timestamp)
        return await orig(self, intent, timestamp=timestamp, risk_context=risk_context)

    monkeypatch.setattr(OrderManager, "submit_order_with_idempotency", _spy)
    wall.at = NOW + timedelta(minutes=20)
    _run(_FakeBroker(PRICES), now=NOW)
    assert seen and all(t == wall.at for t in seen)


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
    for s in LIVE_TAKEN:  # scale x live's weight x the $5,000 sleeve / the live quote
        assert held[sid("A")][s] == pytest.approx(_qty_for(0.04, PRICES[s]))
    a = _sleeve(report, "A")
    assert a["skips"] == {"live:earnings_within_blackout": 1, "sector_cap": 1}
    assert a["entries_allowed"] is True and a["sleeve"] == ras.SLEEVE_RUN
    assert report.studies[STUDY]["entry_reason"] is None
    assert report.studies[STUDY]["main_open_source"] == "open_at_start"
    json.dumps(report.to_dict(), allow_nan=False)


def test_arm_a_mirrors_live_with_a_non_empty_main_book(paper_env):
    """main_pipeline holds two Tech names at the start of the cycle, so live
    skipped the Tech candidate AAA at sector_cap: sleeve A skips it too, and
    B (no sector cap) buys it."""
    broker = _FakeBroker(PRICES)
    cands = [_skip("AAA", "sector_cap", price=50.0), _cand("EEE", sector="Energy", price=10.0)]
    report = _run(broker, payload=_payload(cands, open_at_start=("XXX", "YYY")))
    held = {k: set(v) for k, v in _held(broker).items()}
    assert held[sid("A")] == {"EEE"}
    assert _sleeve(report, "A")["skips"] == {"sector_cap": 1}
    assert held[sid("B")] == {"AAA", "EEE"}


def test_lives_earlier_entries_today_count_in_every_capped_arms_daily_cap(paper_env, monkeypatch, wall):
    """Live bought two names earlier this session that sleeve A did not take
    (the sleeves missed that cycle): no arm's own legs stand for them, so they
    count toward every arm's daily cap, as they do toward live's (the shadow's
    ``exogenous_entries_today``). G (3 a day) has one slot left. A has no
    daily cap in S3, so a variant of the study whose A has a cap of 3 shows
    the planner really counts them for A too."""
    capped = dataclasses.replace(S3, entry_profiles={
        **S3.entry_profiles, "A": dataclasses.replace(S3.entry_profiles["A"], max_new_entries_per_day=3)})
    brokers = {"s3": _FakeBroker(PRICES), "capped": _FakeBroker(PRICES)}
    for b in brokers.values():
        for i, sym in enumerate(("XXX", "YYY")):  # live bought two names earlier this session
            b.store.apply_fill(client_order_id=f"live-{i}", symbol=sym, side="buy", qty=1.0,
                               fill_price=PRICES[sym], strategy_id="main_pipeline")
    _at(monkeypatch, wall, NOW + timedelta(minutes=10))
    cands = [_cand("EEE", sector="Energy", price=10.0), _cand("FFF", sector="Financials", price=40.0),
             _cand("GGG", sector="Utilities", price=80.0)]
    payload = _payload(cands, decided=NOW + timedelta(minutes=8), open_at_start=("XXX", "YYY"))
    report = _run(brokers["s3"], now=NOW + timedelta(minutes=10), payload=payload)
    held = {k: set(v) for k, v in _held(brokers["s3"]).items()}
    assert held[sid("A")] == {"EEE", "FFF", "GGG"}
    assert held[sid("B")] == {"EEE", "FFF", "GGG"}  # no daily cap
    assert held[sid("G")] == {"EEE"}  # 3 - live's 2 unmirrored entries today
    assert _sleeve(report, "G")["skips"]["daily_entry_cap"] == 2
    assert report.studies[STUDY]["control_mirrored"] == []
    # The live control matching the capped A keeps that study unpaused.
    monkeypatch.setattr(settings, "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY", 3, raising=False)
    assert pause_reason(capped) is None
    report = _run(brokers["capped"], now=NOW + timedelta(minutes=10), payload=payload, studies=[capped])
    held = {k: set(v) for k, v in _held(brokers["capped"]).items()}
    assert held[sid("A")] == {"EEE"} and _sleeve(report, "A")["skips"]["daily_entry_cap"] == 2
    assert held[sid("G")] == {"EEE"}


def test_a_live_entry_today_that_sleeve_a_mirrored_does_not_use_gs_daily_cap(paper_env, monkeypatch, wall):
    """Live bought XXX and YYY earlier this session; sleeve A mirrored XXX (it
    bought it too) but not YYY. G holds no XXX (its own decision), so only YYY
    is exogenous for G: two of G's three slots are left."""
    broker = _FakeBroker(PRICES)
    for i, sym in enumerate(("XXX", "YYY")):
        broker.store.apply_fill(client_order_id=f"live-{i}", symbol=sym, side="buy", qty=1.0,
                                fill_price=PRICES[sym], strategy_id="main_pipeline")
    broker.store.apply_fill(client_order_id="a-0", symbol="XXX", side="buy", qty=1.0,
                            fill_price=PRICES["XXX"], strategy_id=sid("A"))
    _at(monkeypatch, wall, NOW + timedelta(minutes=10))
    cands = [_cand("EEE", sector="Energy", price=10.0), _cand("FFF", sector="Financials", price=40.0),
             _cand("GGG", sector="Utilities", price=80.0)]
    payload = _payload(cands, decided=NOW + timedelta(minutes=8), open_at_start=("XXX", "YYY"))
    report = _run(broker, now=NOW + timedelta(minutes=10), payload=payload)
    held = {k: set(v) for k, v in _held(broker).items()}
    assert report.studies[STUDY]["control_mirrored"] == ["XXX"]
    assert held[sid("G")] == {"EEE", "FFF"}
    assert _sleeve(report, "G")["skips"]["daily_entry_cap"] == 1


# The 2026-11-24 live cycle (sectors assigned by the test): main_pipeline
# held pre-study names filling the Financial Services and Energy sectors
# (cap 2), sleeve A held nothing, and live skipped CBOE, RNR and CVX at
# sector_cap.
BOOK_SECTORS = {"FS1": "Financial Services", "FS2": "Financial Services",
                "PBF": "Energy", "EN2": "Energy", "WMT": "Consumer Defensive"}
FULL_SECTOR = {"CBOE": "Financial Services", "RNR": "Financial Services", "CVX": "Energy"}
FULL_PRICES = dict(PRICES, FS1=30.0, FS2=30.0, PBF=30.0, EN2=30.0, WMT=30.0,
                   CBOE=50.0, RNR=40.0, CVX=20.0)


def _full_sector_rows():
    rows = _rows(FULL_PRICES)
    for sym, sec in {**BOOK_SECTORS, **FULL_SECTOR}.items():
        rows[sym] = _row(sym, FULL_PRICES[sym], sector=sec)
    return rows


def _full_sector_payload():
    cands = [_skip(s, "sector_cap", sector=sec, price=FULL_PRICES[s]) for s, sec in FULL_SECTOR.items()]
    return _payload(cands, open_at_start=tuple(BOOK_SECTORS))


def test_lives_pre_study_book_fills_every_capped_arms_sector(paper_env):
    """Regression (2026-11-24 live): main_pipeline's pre-study names that
    sleeve A does not hold count toward every arm's sector cap, as they do
    toward live's (the shadow's ``pre_study_open_symbols``). C, F and G keep
    the sector cap of 2, so they skip CBOE, RNR and CVX like live and A; only
    B (sector cap off) buys them."""
    broker = _FakeBroker(FULL_PRICES)
    report = _run(broker, rows=_full_sector_rows(), payload=_full_sector_payload())
    assert report.ran, report.reason
    held = {k: set(v) for k, v in _held(broker).items()}
    assert held.get(sid("B")) == set(FULL_SECTOR)
    for arm in ("A", "C", "F", "G"):
        assert sid(arm) not in held, arm
        assert _sleeve(report, arm)["skips"] == {"sector_cap": 3}, arm
    assert report.studies[STUDY]["control_mirrored"] == []


def test_a_live_entry_sleeve_a_mirrored_does_not_use_cs_sector_cap(paper_env, monkeypatch, wall):
    """Review wave 2's case: live took the Energy name XXX after the start
    and sleeve A mirrored it; C refused it (its run-up cap). Live also holds
    the pre-study Energy name HHH, so live and A skip the Energy candidate
    EEE at the sector cap (XXX + HHH). XXX is not C's position, so it must
    not use C's sector cap: C counts only HHH and buys EEE."""
    _at(monkeypatch, wall, NOW - timedelta(days=1))  # Tue 11-24, the study start
    broker = _FakeBroker(PRICES)
    for i, sym in enumerate(("XXX", "HHH")):
        broker.store.apply_fill(client_order_id=f"live-{i}", symbol=sym, side="buy", qty=1.0,
                                fill_price=PRICES[sym], strategy_id="main_pipeline")
    broker.store.apply_fill(client_order_id="a-0", symbol="XXX", side="buy", qty=1.0,
                            fill_price=PRICES["XXX"], strategy_id=sid("A"))
    _at(monkeypatch, wall, NOW)
    rows = _rows(XXX=_row("XXX", PRICES["XXX"], sector="Energy"))
    cands = [_skip("EEE", "sector_cap", sector="Energy", price=10.0, roc=0.01)]
    report = _run(broker, rows=rows, payload=_payload(cands, open_at_start=("XXX", "HHH")))
    held = {k: set(v) for k, v in _held(broker).items()}
    assert report.studies[STUDY]["control_mirrored"] == ["XXX"]
    assert held[sid("A")] == {"XXX"}
    assert _sleeve(report, "A")["skips"] == {"sector_cap": 1}
    assert held[sid("C")] == {"EEE"}
    assert "sector_cap" not in _sleeve(report, "C")["skips"]
    # F and G hold no copy of XXX either: the same reading.
    assert held[sid("F")] == {"EEE"} and held[sid("G")] == {"EEE"}


def _arm_a_view(report, broker):
    a = _sleeve(report, "A")
    return (set(_held(broker).get(sid("A"), {})), a["skips"],
            [(o["symbol"], o["side"], o["qty"], o["status"]) for o in a["orders"]])


@pytest.mark.parametrize("scenario", ["recorded", "full_sector", "daily"])
def test_arm_a_does_not_depend_on_the_non_control_seed(paper_env, monkeypatch, wall, scenario):
    """Arm A's plans are identical whatever sleeve A's mirrored set is taken
    to be (the real one, empty, everything, or unknown): A is seeded with
    main_pipeline's whole book exactly as before; only the other arms read
    the mirrored set."""
    def _setup(m):
        if scenario == "recorded":
            return _FakeBroker(PRICES), dict(payload=_payload(RECORDED, open_at_start=("XXX", "YYY")))
        if scenario == "full_sector":
            return _FakeBroker(FULL_PRICES), dict(rows=_full_sector_rows(), payload=_full_sector_payload())
        # Live bought XXX and YYY earlier this session; A's daily cap is on.
        b = _FakeBroker(PRICES)
        for i, sym in enumerate(("XXX", "YYY")):
            b.store.apply_fill(client_order_id=f"live-{i}", symbol=sym, side="buy", qty=1.0,
                               fill_price=PRICES[sym], strategy_id="main_pipeline")
        _at(m, wall, NOW + timedelta(minutes=10))
        m.setattr(settings, "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY", 3, raising=False)
        capped = dataclasses.replace(S3, entry_profiles={
            **S3.entry_profiles,
            "A": dataclasses.replace(S3.entry_profiles["A"], max_new_entries_per_day=3)})
        cands = [_cand("EEE", sector="Energy", price=10.0), _skip("AAA", "sector_cap", price=50.0),
                 _skip("FFF", "daily_entry_cap", sector="Financials", price=40.0)]
        return b, dict(payload=_payload(cands, decided=NOW + timedelta(minutes=8),
                                        open_at_start=("XXX", "YYY")),
                       now=NOW + timedelta(minutes=10), studies=[capped])

    views = []
    for fake in (ras._control_mirrored, lambda c, b: set(),
                 lambda c, b: {"XXX", "YYY", "FS1", "PBF"}, lambda c, b: None):
        wall.at = NOW
        with monkeypatch.context() as m:
            m.setattr(ras, "_control_mirrored", fake)
            broker, kw = _setup(m)
            report = _run(broker, **kw)
            assert report.ran, report.reason
            views.append(_arm_a_view(report, broker))
    held, skips, _orders = views[0]
    assert held or skips  # the scenario exercises A
    assert all(v == views[0] for v in views[1:]), views
    # Golden: live's book (two Tech names) fills A's Tech slots; in "daily"
    # live's two earlier BUYs leave A's cap of 3 one slot.
    expected = {"recorded": {"EEE", "FFF", "GGG"}, "full_sector": set(), "daily": {"EEE"}}[scenario]
    assert held == expected


def test_unknown_sleeve_a_holdings_fail_closed_for_capped_arms(paper_env):
    """Sleeve A's holdings cannot be read (a control position whose qty is
    not a number): it cannot be told which live names A mirrored, so every
    non-control arm with a sector or daily cap opens nothing
    (``arm_state_unavailable``); B (no caps) still trades."""
    import math

    broker = _FakeBroker(PRICES)
    broker.store.apply_fill(client_order_id="a-0", symbol="XXX", side="buy", qty=1.0,
                            fill_price=PRICES["XXX"], strategy_id=sid("A"))
    real_open = broker.get_open_positions

    async def _open_with_nan_qty():
        out = []
        for p in await real_open():
            if p.strategy_id == sid("A"):
                p = dataclasses.replace(p, qty=math.nan)  # market value stays measured
            out.append(p)
        return out

    broker.get_open_positions = _open_with_nan_qty
    report = _run(broker)
    assert report.ran, report.reason
    assert report.studies[STUDY]["control_mirrored"] is None
    held = {k: set(v) for k, v in _held(broker).items()}
    assert held[sid("B")] == LIVE_TAKEN | {"CCC"}
    for arm in ("C", "F", "G"):
        assert sid(arm) not in held, arm
        assert set(_sleeve(report, arm)["skips"]) == {"arm_state_unavailable"}, arm


def test_control_mirrored_helper():
    P = dataclasses.make_dataclass("P", ["symbol", "qty"])
    ctrl = ras._Sleeve(sid("A"), S3, "A", 2.5)
    ctrl.positions = [P("xxx", 1.0), P("ZZZ", 0.0), P("SSS", -1.0)]
    assert ras._control_mirrored(ctrl, [("yyy", NOW)]) == {"XXX", "YYY"}
    assert ras._control_mirrored(None, []) is None
    assert ras._control_mirrored(ctrl, None) is None
    ctrl.positions.append(P("NNN", float("nan")))
    assert ras._control_mirrored(ctrl, []) is None


def test_each_run_arm_changes_one_rule_and_sizing_only_arms_get_no_sleeve(paper_env):
    broker = _FakeBroker(PRICES)
    report = _run(broker)
    held = {k: set(v) for k, v in _held(broker).items()}
    assert held[sid("B")] == LIVE_TAKEN | {"CCC"}          # sector cap off
    assert held[sid("C")] == LIVE_TAKEN - {"EEE"}          # run-up cap 0.10
    assert held[sid("F")] == LIVE_TAKEN - {"FFF"}          # regime veto
    assert held[sid("G")] == {"AAA", "BBB", "EEE"}         # 3 entries a day
    assert _sleeve(report, "C")["skips"]["runup_20d_above_max"] == 1
    assert _sleeve(report, "F")["skips"]["regime_veto:hmm_regime"] == 1
    assert _sleeve(report, "G")["skips"]["daily_entry_cap"] == 2
    for arm in ("D", "E"):
        row = _sleeve(report, arm)
        assert row["sleeve"] == ras.SLEEVE_NOT_RUN_SIZING_ONLY and row["orders"] == []
        assert sid(arm) not in held
    assert report.studies[STUDY]["sizing_only_arms"] == ["D", "E"]


def test_a_dropped_leg_does_not_spend_a_cap_slot(paper_env):
    """BBB has no live quote: G's slot (and Tech slot) it would have used go
    to the next candidates, CCC and EEE."""
    broker = _FakeBroker({k: v for k, v in PRICES.items() if k != "BBB"})
    report = _run(broker)
    held = {k: set(v) for k, v in _held(broker).items()}
    assert held[sid("G")] == {"AAA", "CCC", "EEE"}
    g = _sleeve(report, "G")
    assert g["skips"][ras.SKIP_QUOTE_UNMEASURED] == 1 and g["skips"]["daily_entry_cap"] == 2
    assert held[sid("A")] == {"AAA", "CCC", "EEE", "FFF", "GGG"}


def test_sizes_on_the_live_quote_not_the_row_price(paper_env):
    quotes = dict(PRICES, AAA=40.0)
    broker = _FakeBroker(quotes)
    _run(broker)  # rows still say 50
    assert _held(broker)[sid("A")]["AAA"] == pytest.approx(_qty_for(0.04, 40.0))
    assert broker.quote_calls.count("AAA") == 1  # memoised across sleeves


def test_sizing_uses_the_fixed_sleeve_cash_not_drifting_equity(paper_env, monkeypatch):
    """The same decision is the same size in every sleeve: a sleeve that is up
    $1,000 still sizes on RULE_ARM_SLEEVE_CASH (its equity only caps gross)."""
    import execution.rule_arm_sleeves as ras

    monkeypatch.setattr(ras, "sleeve_equity", lambda cash, realized, unrealized: cash + 1000.0)
    broker = _FakeBroker(dict(PRICES, AAA=40.0))
    report = _run(broker)
    assert _held(broker)[sid("A")]["AAA"] == pytest.approx(_qty_for(0.04, 40.0, equity=CASH))
    assert _sleeve(report, "A")["sleeve_equity"] == pytest.approx(CASH + 1000.0)


def test_unmeasured_quote_opens_nothing(paper_env):
    broker = _FakeBroker(dict(PRICES, AAA=float("nan")))
    report = _run(broker)
    assert "AAA" not in _held(broker)[sid("A")]
    assert _sleeve(report, "A")["skips"][ras.SKIP_QUOTE_UNMEASURED] == 1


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
    assert ind["rule_arm"]["weight_scale"] == SCALE


def test_equity_is_net_of_open_entry_fees(paper_env, monkeypatch, wall):
    broker = _FakeBroker(PRICES, fee=1.0)
    _run(broker)
    _at(monkeypatch, wall, LATER)
    report = _run(broker, now=LATER, payload=None,
                  rows=_rows(**{s: _row(s, PRICES[s], sector=SECTORS[s], signal="HOLD")
                                for s in LIVE_TAKEN}))
    a = _sleeve(report, "A")
    assert a["open_entry_fees"] == pytest.approx(5.0)
    assert a["sleeve_equity"] == pytest.approx(CASH - 5.0)


def test_estimated_mark_reports_no_equity_and_opens_nothing(paper_env, monkeypatch, wall):
    broker = _FakeBroker(PRICES)
    _run(broker)
    broker.estimated = {"AAA"}
    _at(monkeypatch, wall, NOW + timedelta(minutes=10))
    report = _run(broker, now=NOW + timedelta(minutes=10),
                  payload=_payload([_cand("HHH", sector="Energy", price=10.0)],
                                   decided=NOW + timedelta(minutes=9)))
    a = _sleeve(report, "A")
    assert a["sleeve_equity"] is None and a["unrealized_pnl"] is None
    assert a["skips"][ras.SKIP_MARK_ESTIMATED] == 1
    assert "HHH" not in _held(broker)[sid("A")]


def test_unreadable_market_value_never_aborts_the_run(paper_env):
    class _NoMark(_FakeBroker):
        async def get_open_positions(self):
            return [dataclasses.replace(p, market_value=None, unrealized_pl=None)
                    for p in await super().get_open_positions()]

    broker = _NoMark(PRICES)
    _run(broker)
    report = _run(broker)
    assert report.ran, report.reason
    assert _sleeve(report, "A")["sleeve_equity"] is None


# ---------------------------------------------------------------------------
# Capacity
# ---------------------------------------------------------------------------

def test_sleeve_budget_caps_its_own_gross(paper_env):
    cands = [_cand(s, ew=0.9, price=PRICES[s], sector=SECTORS[s]) for s in ("AAA", "EEE", "FFF")]
    broker = _FakeBroker(PRICES)
    report = _run(broker, payload=_payload(cands))
    held = _held(broker)[sid("A")]
    assert set(held) == {"AAA", "EEE"}  # 0.45 of equity each: a third would pass 100%
    assert sum(q * PRICES[s] for s, q in held.items()) <= CASH + 1e-6
    assert _sleeve(report, "A")["capacity_skips"] == {ras.SKIP_SLEEVE_CASH: 1}
    lines = [r for r in _capacity_lines(paper_env)
             if r["strategy_id"] == sid("A") and r["reason"] != ras.CYCLE_RAN_REASON]
    assert lines and lines[0]["reason"] == ras.SKIP_SLEEVE_CASH and lines[0]["count"] == 1
    assert lines[0]["session_date"] == "2026-11-25" and lines[0]["cycle_id"] == "cycle-1"


def test_account_backstop_skips_new_exposure(paper_env, monkeypatch):
    monkeypatch.setattr(settings, "RULE_ARM_MAX_ACCOUNT_FRACTION", 0.004, raising=False)
    broker = _FakeBroker(PRICES)
    report = _run(broker)
    total = sum(q * PRICES[s] for d in _held(broker).values() for s, q in d.items())
    assert total <= report.gross_cap + 1e-6
    assert sum(s["capacity_skips"].get(ras.SKIP_GROSS_CAP, 0) for s in report.sleeves) > 0
    assert any(r["reason"] == ras.SKIP_GROSS_CAP for r in _capacity_lines(paper_env))


def test_main_pipeline_cash_reserve_is_kept(paper_env):
    broker = _FakeBroker(PRICES)
    cash = broker.store.get_account().cash
    # main_pipeline puts 91% of the account to work: cash is under the reserve.
    broker.store.apply_fill(client_order_id="live-big", symbol="XXX", side="buy",
                            qty=round(cash * 0.91 / PRICES["XXX"], 6), fill_price=PRICES["XXX"],
                            strategy_id="main_pipeline")
    report = _run(broker)
    assert broker.submitted == []
    # Each taken name, plus CCC once AAA's drop freed its Tech slot.
    assert _sleeve(report, "A")["capacity_skips"][ras.SKIP_MAIN_CASH_RESERVE] == len(LIVE_TAKEN) + 1
    assert any(r["reason"] == ras.SKIP_MAIN_CASH_RESERVE for r in _capacity_lines(paper_env))


def test_no_capacity_file_when_persist_is_off(paper_env, monkeypatch):
    monkeypatch.setattr(settings, "RULE_ARM_MAX_ACCOUNT_FRACTION", 0.004, raising=False)
    _run(_FakeBroker(PRICES), may_persist=lambda: False)
    assert _capacity_lines(paper_env) == []


# ---------------------------------------------------------------------------
# Re-runs, persist gate, deadline, freshness
# ---------------------------------------------------------------------------

def test_rerun_of_the_same_cycle_is_a_no_op(paper_env):
    broker = _FakeBroker(PRICES)
    _run(broker)
    n, held = len(broker.submitted), _held(broker)
    orders_before = len(broker.store.get_full_orders(limit=1000))
    report = _run(broker)
    assert report.ran and len(broker.submitted) == n
    assert _held(broker) == held
    assert len(broker.store.get_full_orders(limit=1000)) == orders_before
    assert "already_open" in _sleeve(report, "A")["skips"]


def test_may_persist_turning_false_stops_orders(paper_env):
    broker = _FakeBroker(PRICES)
    report = _run(broker, may_persist=lambda: len(broker.submitted) < 2)
    assert len(broker.submitted) == 2
    skipped = [o for s in report.sleeves for o in s["orders"] if o["error"] == ras.SKIP_ABANDONED]
    assert skipped and all(o["status"] == "skipped" for o in skipped)


def test_deadline_defers_the_rest(paper_env):
    broker = _FakeBroker(PRICES)
    report = _run(broker, clock=lambda: 1000.0 if len(broker.submitted) >= 3 else 0.0,
                  deadline_s=500.0)
    assert report.ran and report.deferred > 0 and len(broker.submitted) == 3
    deferred = [o for s in report.sleeves for o in s["orders"] if o["status"] == "deferred"]
    assert len(deferred) == report.deferred
    assert all(o["error"] == "step deadline: not sent this cycle" for o in deferred)


def test_processing_order_is_rotated_by_session(paper_env):
    report = _run(_FakeBroker(PRICES))
    assert report.processing_order == ras.rotated([sid(a) for a in S3.arm_ids], date(2026, 11, 25))
    assert [s["strategy_id"] for s in report.sleeves] == report.processing_order


def test_stale_candidates_open_nothing(paper_env, monkeypatch, wall):
    _at(monkeypatch, wall, LATER)
    broker = _FakeBroker(PRICES)
    report = _run(broker, now=LATER, payload=_payload(decided=NOW))
    assert report.ran and broker.submitted == []
    assert report.studies[STUDY]["entry_reason"] == ras.ENTRY_STALE
    for payload in (None, {}, {"decided_at": LATER}):
        report = asyncio.run(ras.run_rule_arm_sleeves(
            entry_candidates=payload, rows_by_symbol=_rows(), now=LATER, broker=broker,
            market_open=lambda _n: True, pacer=_Pacer()))
        assert report.ran and broker.submitted == []


def test_before_the_study_start_opens_nothing(paper_env, monkeypatch, wall):
    early = datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)  # Mon, the session before the start
    _at(monkeypatch, wall, early)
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


def _hold_rows(prices=PRICES, **overrides):
    rows = {s: _row(s, px, sector=SECTORS.get(s, "Tech"), signal="HOLD") for s, px in prices.items()}
    for s, row in overrides.items():
        if row is None:
            rows.pop(s, None)
        else:
            rows[s] = row
    return rows


def test_exits_signal_sell_atr_stop_and_missing_row_holds(paper_env, monkeypatch, wall):
    broker = _FakeBroker(PRICES)
    _seed(broker)
    _at(monkeypatch, wall, LATER)
    prices = dict(PRICES, BBB=97.0)
    broker.quotes = prices
    rows = _hold_rows(prices,
                      AAA=_row("AAA", 50.0, signal="SELL"),
                      # Entry ATR 1.0 -> stop 100 - 2.5 = 97.5: 97 triggers. The
                      # current ATR (10) would not: the stop is anchored on entry.
                      BBB=_row("BBB", 97.0, atr=10.0, signal="HOLD"),
                      EEE=None)
    report = _run(broker, now=LATER, rows=rows, payload=None)
    a = _sleeve(report, "A")
    assert {e["symbol"]: e["close_reason"] for e in a["exits"]} == {"AAA": "signal_sell",
                                                                    "BBB": "stop_atr"}
    assert a["held_no_row"] == ["EEE"] and a["holds"]["no_row"] == 1
    assert not any(k.startswith("hold") or k == "no_row" for k in a["skips"])
    assert set(_held(broker)[sid("A")]) == {"EEE", "FFF", "GGG"}
    closed = _closed(broker, sid("A"))
    assert closed["AAA"]["close_reason"] == "signal_sell"
    assert closed["BBB"]["close_reason"] == "stop_atr"
    assert _closed(broker, sid("B"))["AAA"]["close_reason"] == "signal_sell"


def test_row_lost_after_three_sessions_still_holds_then_clears(paper_env, monkeypatch, wall, caplog):
    broker = _FakeBroker(PRICES)
    _seed(broker)
    path = paper_env / ras.STATE_DIRNAME / ras.NO_ROW_FILENAME
    for i, when in enumerate((LATER, LATER2, LATER3)):
        _at(monkeypatch, wall, when)
        report = _run(broker, now=when, rows=_hold_rows(EEE=None), payload=None)
        a = _sleeve(report, "A")
        assert a["row_lost"] == (["EEE"] if i == 2 else [])
        # A second cycle in the same session does not count twice.
        report = _run(broker, now=when + timedelta(minutes=5), rows=_hold_rows(EEE=None), payload=None)
    assert "EEE" in _held(broker)[sid("A")]
    assert len(json.loads(path.read_text())[sid("A")]["EEE"]) == 3
    report = _run(broker, now=LATER3, rows=_hold_rows(), payload=None)
    assert sid("A") not in json.loads(path.read_text())


def test_stop_cooldown_blocks_re_entry(paper_env, monkeypatch, wall):
    broker = _FakeBroker(PRICES)
    _seed(broker)
    _at(monkeypatch, wall, LATER)
    prices = dict(PRICES, BBB=97.0)
    broker.quotes = prices
    _run(broker, now=LATER, rows=_hold_rows(prices), payload=None)
    assert "BBB" not in _held(broker)[sid("A")]
    _at(monkeypatch, wall, LATER2)
    payload = _payload([_cand("BBB", price=97.0), _cand("HHH", sector="Energy", price=10.0)],
                       decided=LATER2 - timedelta(minutes=1))
    report = _run(broker, now=LATER2, rows=_rows(prices), payload=payload)
    held = _held(broker)[sid("A")]
    assert "BBB" not in held and "HHH" in held
    assert _sleeve(report, "A")["skips"]["stop_reentry_cooldown"] == 1


def test_paused_study_runs_exits_only(paper_env, monkeypatch, wall):
    broker = _FakeBroker(PRICES)
    _seed(broker)
    monkeypatch.setattr(settings, "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR", 3, raising=False)
    assert pause_reason(S3) is not None
    _at(monkeypatch, wall, LATER)
    rows = _rows(AAA=_row("AAA", 50.0, signal="SELL"))
    payload = _payload([_cand("HHH", sector="Energy", price=10.0)],
                       decided=LATER - timedelta(minutes=1))
    report = _run(broker, now=LATER, rows=rows, payload=payload)
    assert report.studies[STUDY]["paused"]
    assert report.studies[STUDY]["entry_reason"].startswith(ras.ENTRY_PAUSED)
    held = _held(broker)
    assert all("HHH" not in v for v in held.values())
    assert all("AAA" not in held.get(sid(a), {}) for a in RUN_ARMS)
    assert {o["side"] for s in report.sleeves for o in s["orders"]} == {"sell"}


def test_held_positions_of_a_sizing_only_arm_still_exit(paper_env, monkeypatch, wall):
    broker = _FakeBroker(PRICES)
    broker.store.apply_fill(client_order_id="legacy-d", symbol="AAA", side="buy", qty=2.0,
                            fill_price=50.0, strategy_id=sid("D"), experiment_arm=f"{STUDY}:D")
    _at(monkeypatch, wall, LATER)
    report = _run(broker, now=LATER, rows=_rows(AAA=_row("AAA", 50.0, signal="SELL")), payload=None)
    d = _sleeve(report, "D")
    assert d["sleeve"] == ras.SLEEVE_NOT_RUN_SIZING_ONLY
    assert [e["close_reason"] for e in d["exits"]] == ["signal_sell"]
    assert sid("D") not in _held(broker)


# ---------------------------------------------------------------------------
# Isolation and the report
# ---------------------------------------------------------------------------

def test_sleeve_orders_are_tagged_and_never_main_pipeline(paper_env):
    from execution.module_sleeve_ids import is_paper_sleeve_strategy

    broker = _FakeBroker(PRICES)
    _run(broker)
    assert broker.submitted
    for intent in broker.submitted:
        assert intent.strategy_id.startswith(f"rulearm/{STUDY}/")
        assert intent.strategy_id[-1] in RUN_ARMS
        assert intent.experiment_arm == f"{STUDY}:{intent.strategy_id[-1]}"
        assert is_paper_sleeve_strategy(intent.strategy_id)
    for p in broker.store.get_open_positions():
        assert p.experiment_arm == f"{STUDY}:{p.strategy_id[-1]}"
    assert broker.store.open_position_symbols("main_pipeline") == set()
    assert broker.store.count_filled_buys_between(
        "main_pipeline", NOW - timedelta(days=1), NOW + timedelta(days=1)) == 0


def test_report_to_dict_is_json_safe(paper_env):
    report = _run(_FakeBroker(PRICES))
    d = report.to_dict()
    text = json.dumps(d, allow_nan=False)
    assert json.loads(text)["session_date"] == "2026-11-25"
    assert {s["arm"] for s in d["sleeves"]} == set(S3.arm_ids)
    assert d["weight_scale"] == SCALE and d["main_cash_reserve_fraction"] == 0.10


def test_weight_scale_is_read_at_call_time_and_never_guessed(paper_env, monkeypatch):
    monkeypatch.setattr(settings, "RULE_ARM_SLEEVE_WEIGHT_SCALE", 0.25, raising=False)
    broker = _FakeBroker(PRICES)
    report = _run(broker)
    assert report.weight_scale == 0.25
    assert _held(broker)[sid("A")]["AAA"] == pytest.approx(_qty(0.25 * 0.04 * CASH / PRICES["AAA"]))
    monkeypatch.setattr(settings, "RULE_ARM_SLEEVE_WEIGHT_SCALE", float("nan"), raising=False)
    broker = _FakeBroker(PRICES)
    report = _run(broker)
    assert broker.submitted == [] and _sleeve(report, "A")["skips"][ras.SKIP_SCALE_UNMEASURED] >= 1


# ---------------------------------------------------------------------------
# The capacity log's coverage rows, failure isolation, the bounded rate wait
# ---------------------------------------------------------------------------

def _cycle_rows(output_dir) -> List[Dict[str, Any]]:
    return [r for r in _capacity_lines(output_dir) if r["reason"] == ras.CYCLE_RAN_REASON]


def test_every_evaluated_run_sleeve_writes_a_cycle_ran_row_with_no_capacity_skips(paper_env):
    broker = _FakeBroker(PRICES)
    report = _run(broker)
    assert all(not s["capacity_skips"] for s in report.sleeves)
    rows = {r["strategy_id"]: r for r in _cycle_rows(paper_env)}
    assert set(rows) == {sid(a) for a in RUN_ARMS}  # D/E run no entries: no row
    for arm in RUN_ARMS:
        r = rows[sid(arm)]
        assert r["count"] == 0 and r["session_date"] == "2026-11-25" and r["entry_reason"] is None
    # attempted = every entry the planner wanted, accepted or skipped.
    assert rows[sid("A")]["attempted"] == len(LIVE_TAKEN)
    assert rows[sid("B")]["attempted"] == len(LIVE_TAKEN) + 1
    assert rows[sid("G")]["attempted"] == 3
    assert len(_capacity_lines(paper_env)) == len(RUN_ARMS)  # no per-reason rows


def test_no_candidates_still_records_the_cycle_and_paused_or_dry_runs_do_not(paper_env, monkeypatch):
    broker = _FakeBroker(PRICES)
    _run(broker, payload=_payload([]))
    rows = _cycle_rows(paper_env)
    assert len(rows) == len(RUN_ARMS)
    assert all(r["attempted"] == 0 and r["entry_reason"] == ras.ENTRY_NO_CANDIDATES for r in rows)
    _run(broker, dry_run=True)
    _run(broker, may_persist=lambda: False)
    assert len(_cycle_rows(paper_env)) == len(RUN_ARMS)
    monkeypatch.setattr(settings, "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR", 3, raising=False)
    assert pause_reason(S3) is not None
    _run(broker)
    assert len(_cycle_rows(paper_env)) == len(RUN_ARMS)  # paused: entries not evaluated


def test_capacity_rows_are_flushed_when_the_entry_loop_fails(paper_env, monkeypatch):
    """An unexpected error mid-loop fails the run, but the sleeves evaluated
    so far (and their capacity skips) are still written."""
    import execution.entry_rule_arms as era

    # Room for two $100 buys in all: the first sleeve hits the backstop.
    monkeypatch.setattr(settings, "RULE_ARM_MAX_ACCOUNT_FRACTION", 0.002, raising=False)
    seen: List[str] = []
    real = era.plan_entry_arm_legs

    def _boom(study, *a, **k):
        arm = study.arm_ids[0]
        if arm not in seen:
            seen.append(arm)
        if len(seen) >= 2:  # the second sleeve's planner blows up
            raise RuntimeError("planner blew up")
        return real(study, *a, **k)

    monkeypatch.setattr(era, "plan_entry_arm_legs", _boom)
    broker = _FakeBroker(PRICES)
    report = _run(broker)
    assert not report.ran and "planner blew up" in report.reason
    first, second = (sid(a) for a in seen[:2])
    lines = _capacity_lines(paper_env)
    cyc = {r["strategy_id"]: r for r in lines if r["reason"] == ras.CYCLE_RAN_REASON}
    assert set(cyc) == {first, second}
    assert cyc[first]["attempted"] > 0 and cyc[second]["attempted"] == 0
    assert any(r["strategy_id"] == first and r["reason"] == ras.SKIP_GROSS_CAP and r["count"] > 0
               for r in lines)


def test_capacity_log_append_is_atomic(tmp_path, monkeypatch):
    path = tmp_path / "rule_arm_sleeves" / "capacity_skips.jsonl"
    ras._append_jsonl(path, [{"a": 1}])
    ras._append_jsonl(path, [{"a": 2}, {"a": 3}])
    assert [json.loads(x)["a"] for x in path.read_text().splitlines()] == [1, 2, 3]
    # A failed replace leaves the old file whole (and no temp file behind).
    before = path.read_text()

    def _fail(*a, **k):
        raise OSError("disk full")

    with monkeypatch.context() as m:
        m.setattr(ras.os, "replace", _fail)
        with pytest.raises(OSError):
            ras._append_jsonl(path, [{"a": 4}])
    assert path.read_text() == before
    assert sorted(p.name for p in path.parent.iterdir()) == ["capacity_skips.jsonl"]
    # A torn last line from an old non-atomic write stays on its own line.
    path.write_text(before + '{"a": 9')
    ras._append_jsonl(path, [{"a": 5}])
    lines = path.read_text().splitlines()
    assert lines[-2] == '{"a": 9' and json.loads(lines[-1]) == {"a": 5}


def test_unreadable_account_blocks_entries_but_exits_still_run(paper_env, monkeypatch, wall):
    class _NoAccount(_FakeBroker):
        async def get_account(self):
            raise RuntimeError("account endpoint down")

    broker = _FakeBroker(PRICES)
    _seed(broker)
    n_cycle = len(_cycle_rows(paper_env))
    broker.__class__ = _NoAccount
    _at(monkeypatch, wall, LATER)
    rows = _hold_rows(AAA=_row("AAA", 50.0, signal="SELL"))
    payload = _payload([_cand("HHH", sector="Energy", price=10.0)], decided=LATER - timedelta(minutes=1))
    report = _run(broker, now=LATER, rows=rows, payload=payload)
    assert report.ran, report.reason
    assert report.studies[STUDY]["entry_reason"] == ras.ENTRY_ACCOUNT_UNAVAILABLE
    assert "account endpoint down" in report.studies[STUDY]["account_error"]
    assert [e["symbol"] for e in _sleeve(report, "A")["exits"]] == ["AAA"]
    assert "AAA" not in _held(broker)[sid("A")]  # the sell filled
    assert all("HHH" not in v for v in _held(broker).values())
    assert len(_cycle_rows(paper_env)) == n_cycle


def test_no_row_state_is_written_before_any_order(paper_env, monkeypatch, wall):
    """The no-row state depends only on the exit decisions: a cycle that dies
    after them (here: the order manager cannot be built) still keeps it."""
    broker = _FakeBroker(PRICES)
    _seed(broker)
    _at(monkeypatch, wall, LATER)

    class _Broken:
        def __init__(self, *a, **k):
            raise RuntimeError("no order manager")

    monkeypatch.setattr("execution.order_manager.OrderManager", _Broken)
    report = _run(broker, now=LATER, rows=_hold_rows(EEE=None), payload=None)
    assert not report.ran and "no order manager" in report.reason
    path = paper_env / ras.STATE_DIRNAME / ras.NO_ROW_FILENAME
    assert json.loads(path.read_text())[sid("A")]["EEE"] == ["2026-11-30"]


def test_runner_to_report_with_no_capacity_skips_freezes_the_sleeve_read(paper_env, monkeypatch, wall):
    """End to end: three sessions of the runner on the shared paper DB with no
    capacity skip at all, then the report's real loaders. The capacity log
    exists (cycle_ran rows), every read session is covered, and the sleeve
    read freezes: before this fix the log was never created, so the read
    stayed "capacity unknown" (pending) forever."""
    import pandas as pd

    from data.paper_account_store import PaperAccountStore
    from execution import rule_study_read as rsr

    study = dataclasses.replace(S3, planned_days=3)
    broker = _FakeBroker(PRICES, store=PaperAccountStore())  # conftest: the isolated shared DB
    sessions = [NOW, LATER, LATER2]
    _run(broker, studies=[study])
    _at(monkeypatch, wall, LATER)
    _run(broker, now=LATER, studies=[study], rows=_hold_rows(),
         payload=_payload([_cand("HHH", sector="Energy", price=10.0)], decided=LATER - timedelta(minutes=1)))
    _at(monkeypatch, wall, LATER2)
    _run(broker, now=LATER2, studies=[study], rows=_hold_rows(AAA=_row("AAA", 50.0, signal="SELL")),
         payload=_payload([], decided=LATER2 - timedelta(minutes=1)))

    capacity, cap_err = rsr._load_capacity_skips(paper_env / ras.STATE_DIRNAME / ras.CAPACITY_FILENAME)
    assert cap_err is None and capacity
    assert all(r["reason"] == ras.CYCLE_RAN_REASON for r in capacity)  # no capacity skip anywhere
    rows = rsr._load_closed_trades(rsr.sleeve_strategy_ids(study))
    legs, legs_err = rsr._load_sleeve_legs(study, rows)
    assert legs_err is None and legs["A"]
    assert {lg["market_cap"] for arm in legs for lg in legs[arm]} == {5e10}  # the decision row's cap
    assert any(lg["status"] == "closed" for lg in legs["A"])  # AAA was sold in session 3

    today = date(2026, 12, 3)
    days = [s.astimezone(rsr._ET).date() for s in sessions]
    cal = rsr.session_days(date(2026, 6, 1), date(2027, 1, 15))
    flat = pd.Series(100.0, index=pd.to_datetime(cal))
    closes = {s: flat for s in {lg["symbol"] for arm in legs for lg in legs[arm]}}
    window = [days[0].isoformat(), days[-1].isoformat()]
    shadow = {"frozen_read_path": "/tmp/s3_read.json", "read_window": window, "today_et": today.isoformat(),
              "book": {"calendar_window": [window[0], rsr.session_days(days[0], today)[-1].isoformat()]},
              "results": {a: {"mean_d": 0.001} for a in study.treatment_arms}}
    block = rsr.build_sleeve_read(study, shadow, today, sleeve_legs=legs,
                                  observed_sessions={d.isoformat() for d in days}, benchmark=flat,
                                  leg_closes=closes, capacity=capacity, sleeve_cash=CASH)
    assert block["pending"] is None, block["pending"]
    path = paper_env / "s3_sleeve_read.json"
    frozen = rsr.freeze_or_load_sleeve_read(study, block, path)
    assert frozen["status"] == rsr.SLEEVE_STATUS_FROZEN and path.exists()
    for arm in RUN_ARMS:
        x = frozen["arms"][arm]
        assert x["capacity_bound"] is False and x["coverage_gaps"] == 0 and x["capacity_skip_share"] == 0.0
        if arm != "A":
            reason = x["contradicts_reason"] or ""
            assert "capacity" not in reason and "coverage" not in reason


def test_the_rate_wait_is_bounded_by_the_deadline(paper_env):
    """A pacer that would wait 30 s never holds the cycle past deadline_s:
    the order is deferred (not sent) and the rest are deferred too."""
    import time

    class _SlowPacer:
        async def wait_for_slot(self):
            await asyncio.sleep(30)

    broker = _FakeBroker(PRICES)
    t = time.monotonic()
    report = _run(broker, pacer=_SlowPacer(), deadline_s=0.3)
    assert time.monotonic() - t < 5.0
    assert report.ran and broker.submitted == []
    orders = [o for s in report.sleeves for o in s["orders"]]
    assert orders and all(o["status"] == "deferred" for o in orders)
    assert report.deferred == len(orders)
    # Deferred legs still count as attempted in the coverage row.
    rows = {r["strategy_id"]: r for r in _cycle_rows(paper_env)}
    assert rows[sid("A")]["attempted"] == len(LIVE_TAKEN)
