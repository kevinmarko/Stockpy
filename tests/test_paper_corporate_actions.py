"""Paper corporate actions: stock splits (part 1) and cash dividends (part 2).

docs/known_issues/paper_corporate_actions_2026_11.md. Fixture prices, ratios
and dividend amounts are illustrative inputs, not market data.

Positions are opened through the real ``apply_fill`` and then back-dated
(``entry_ts`` and the order timestamp) so they were held across a chosen
ex-date; FMP is replaced by stub fetchers (no network).
"""
import json
import math
import os
import tempfile
from datetime import datetime, timezone

import pytest
from sqlalchemy import text

from data.paper_account_store import (
    PaperAccountStore,
    PaperClosedTrade,
    PaperCorporateAction,
    PaperCorporateActionEffect,
    PaperOrder,
    PaperPosition,
)
from db_config import session_scope
from execution.paper_corporate_actions import parse_splits, run_paper_corporate_actions

ENTRY = datetime(2026, 1, 5, 15, 0)          # naive UTC, a Monday regular session
EX = "2026-03-02"                            # ex-date after ENTRY
NOW_EX = datetime(2026, 3, 2, 14, 0, tzinfo=timezone.utc)   # 09:00 ET on the ex-date


@pytest.fixture(autouse=True)
def _no_bridge(monkeypatch):
    monkeypatch.setattr("settings.settings.PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", False,
                        raising=False)


def _store(cash: float = 100_000.0) -> PaperAccountStore:
    url = "sqlite:///" + os.path.join(tempfile.mkdtemp(prefix="paper_ca_"), "paper.db")
    store = PaperAccountStore(db_url=url)
    store.reset_account(cash)
    return store


def _open(store, symbol="X", qty=100.0, price=100.0, sid="main_pipeline", coid=None,
          short=False, when=ENTRY, indicators=None):
    coid = coid or f"open-{sid}-{symbol}"
    kw = {}
    if indicators is not None:
        kw = dict(provenance="pipeline", key_indicators_json=json.dumps(indicators))
    ok = store.apply_fill(
        coid, symbol, "sell" if short else "buy", qty, price, 0.0,
        allow_short=short, collateral_required=qty * price if short else None,
        strategy_id=sid, **kw,
    )
    assert ok
    with session_scope(store.Session) as s:
        s.query(PaperPosition).filter_by(symbol=symbol, strategy_id=sid).update({"entry_ts": when})
        s.query(PaperOrder).filter_by(client_order_id=coid).update({"timestamp": when or ENTRY})
    return coid


def _pos(store, symbol="X", sid="main_pipeline"):
    with session_scope(store.Session) as s:
        p = s.query(PaperPosition).filter_by(symbol=symbol, strategy_id=sid).first()
        return None if p is None else (float(p.qty), float(p.avg_entry_price))


def _equity_at(store, monkeypatch, mark):
    monkeypatch.setattr("data.paper_account_store._fetch_stock_prices",
                        lambda symbols: {s.upper(): mark for s in symbols})
    return store.get_account().equity


def _splits_payload(symbol="X", ex=EX, num=4, den=1):
    return [{"symbol": symbol, "date": ex, "numerator": num, "denominator": den,
             "splitType": "stock-split"}]


# ---------------------------------------------------------------------------
# Part 1: splits
# ---------------------------------------------------------------------------
class TestSplitRatios:
    @pytest.mark.parametrize("num,den,ratio", [(2, 1, 2.0), (4, 1, 4.0), (1, 10, 0.1), (3, 2, 1.5)])
    def test_qty_times_ratio_avg_divided_cost_basis_unchanged(self, num, den, ratio):
        store = _store()
        _open(store, qty=100.0, price=100.0)
        res = store.apply_split("X", EX, num, den)
        assert res["status"] == "applied"
        qty, avg = _pos(store)
        assert qty == pytest.approx(100.0 * ratio)
        assert avg == pytest.approx(100.0 / ratio)
        assert qty * avg == pytest.approx(10_000.0)

    def test_fractional_reverse_split_keeps_fractional_qty(self):
        store = _store()
        _open(store, qty=7.0, price=10.0)
        store.apply_split("X", EX, 1, 3)
        qty, avg = _pos(store)
        assert qty == pytest.approx(7.0 / 3.0)   # no cash in lieu, fractional paper qty
        assert avg == pytest.approx(30.0)

    def test_parse_splits_drops_unusable_rows_and_rejects_non_list(self):
        events, err = parse_splits("X", [
            {"symbol": "X", "date": "2026-03-02", "numerator": 4, "denominator": 1},
            {"symbol": "X", "date": "bad", "numerator": 4, "denominator": 1},
            {"symbol": "X", "date": "2025-01-02", "numerator": 0, "denominator": 1},
            {"symbol": "Y", "date": "2025-01-03", "numerator": 2, "denominator": 1},
        ])
        assert err is None and [e.ex_date for e in events] == ["2026-03-02"]
        assert events[0].ratio == 4.0
        assert parse_splits("X", {"Error Message": "x"}) == (None, "malformed_payload:dict")


class TestSplitPnLContinuity:
    def test_4_for_1_unrealized_continuous_and_equity_unchanged(self, monkeypatch):
        """The audit's measured case: $10k at $100, 4:1, post-split mark $25."""
        store = _store()
        _open(store, qty=100.0, price=100.0)
        before = _equity_at(store, monkeypatch, 100.0)          # pre-split mark
        broken = _equity_at(store, monkeypatch, 25.0)           # post-split mark, not adjusted
        assert before - broken == pytest.approx(7_500.0)        # the bug the audit measured
        store.apply_split("X", EX, 4, 1)
        after = _equity_at(store, monkeypatch, 25.0)
        assert after == pytest.approx(before)
        snap = store.get_open_positions()[0]
        assert snap.unrealized_pl == pytest.approx(0.0)
        assert snap.qty == pytest.approx(400.0)

    def test_closed_trade_after_split_realizes_only_real_move(self, monkeypatch):
        store = _store()
        _open(store, qty=100.0, price=100.0)
        store.apply_split("X", EX, 4, 1)
        assert store.apply_fill("close1", "X", "sell", 400.0, 26.0, 0.0, strategy_id="main_pipeline")
        with session_scope(store.Session) as s:
            t = s.query(PaperClosedTrade).one()
            assert t.realized_pnl == pytest.approx(400.0)        # (26 - 25) x 400, not -7,500
            assert t.entry_price == pytest.approx(25.0)

    def test_existing_closed_trades_untouched(self):
        store = _store()
        _open(store, qty=10.0, price=100.0, sid="a")
        assert store.apply_fill("c-a", "X", "sell", 10.0, 101.0, 0.0, strategy_id="a")
        with session_scope(store.Session) as s:
            pnl_before = s.query(PaperClosedTrade).one().realized_pnl
        _open(store, qty=10.0, price=100.0, sid="b")
        store.apply_split("X", EX, 2, 1)
        with session_scope(store.Session) as s:
            assert s.query(PaperClosedTrade).one().realized_pnl == pnl_before


class TestSplitEligibility:
    def test_position_opened_on_or_after_ex_date_not_adjusted(self):
        store = _store()
        _open(store, sid="old", when=ENTRY)
        _open(store, sid="new", price=25.0, when=PaperAccountStore.ex_date_start_utc(EX))
        res = store.apply_split("X", EX, 4, 1)
        assert _pos(store, sid="old") == (pytest.approx(400.0), pytest.approx(25.0))
        assert _pos(store, sid="new") == (100.0, 25.0)
        assert [a["strategy_id"] for a in res["applied"]] == ["old"]

    def test_short_adjusts_and_keeps_sign_reserve_unchanged(self, monkeypatch):
        store = _store()
        _open(store, qty=100.0, price=100.0, sid="fwd/x", short=True)
        bp_before = store.get_account().buying_power
        store.apply_split("X", EX, 4, 1)
        qty, avg = _pos(store, sid="fwd/x")
        assert qty == pytest.approx(-400.0) and avg == pytest.approx(25.0)
        assert store.get_account().buying_power == pytest.approx(bp_before)
        before = 100_000.0 - 0.0
        assert _equity_at(store, monkeypatch, 25.0) == pytest.approx(before)

    def test_fills_after_ex_date_skipped_and_recorded(self):
        store = _store()
        _open(store, qty=100.0, price=100.0)
        assert store.apply_fill("late", "X", "buy", 10.0, 25.0, 0.0, strategy_id="main_pipeline")
        res = store.apply_split("X", EX, 4, 1)
        assert res["skipped"] == [{"strategy_id": "main_pipeline", "reason": "fills_after_ex_date"}]
        assert _pos(store) == (110.0, pytest.approx((10_000 + 250) / 110))
        with session_scope(store.Session) as s:
            eff = s.query(PaperCorporateActionEffect).one()
            assert eff.status == "skipped" and eff.reason == "fills_after_ex_date"

    def test_unknown_entry_ts_skipped(self):
        store = _store()
        _open(store, when=None)
        res = store.apply_split("X", EX, 4, 1)
        assert res["skipped"][0]["reason"] == "entry_ts_unknown"
        assert _pos(store) == (100.0, 100.0)


class TestSplitExactlyOnce:
    def test_two_runs_and_a_restart_apply_once(self):
        store = _store()
        _open(store)
        assert store.apply_split("X", EX, 4, 1)["status"] == "applied"
        assert store.apply_split("X", EX, 4, 1)["status"] == "already_applied"
        restarted = PaperAccountStore(db_url=str(store.engine.url))
        assert restarted.apply_split("X", EX, 4, 1)["status"] == "already_applied"
        assert _pos(restarted) == (pytest.approx(400.0), pytest.approx(25.0))
        with session_scope(store.Session) as s:
            assert s.query(PaperCorporateAction).count() == 1
            assert s.query(PaperCorporateActionEffect).count() == 1

    def test_runner_two_cycles_same_day_and_next_day_once(self):
        store = _store()
        _open(store)
        calls = []

        def fetch(sym):
            calls.append(sym)
            return _splits_payload()

        r1 = run_paper_corporate_actions(store, now=NOW_EX, fetch_splits=fetch)
        r2 = run_paper_corporate_actions(store, now=NOW_EX, fetch_splits=fetch)
        restarted = PaperAccountStore(db_url=str(store.engine.url))
        r3 = run_paper_corporate_actions(restarted, now=datetime(2026, 3, 3, 14, tzinfo=timezone.utc),
                                         fetch_splits=fetch)
        assert [s["status"] for s in r1.splits] == ["applied"]
        assert r2.splits == [] and calls.count("X") == 2       # once per ET session
        assert r3.splits == []                                  # next day: refetched, not reapplied
        assert _pos(store) == (pytest.approx(400.0), pytest.approx(25.0))


class TestRunnerGates:
    def test_future_split_not_applied(self):
        store = _store()
        _open(store)
        r = run_paper_corporate_actions(store, now=datetime(2026, 2, 27, 14, tzinfo=timezone.utc),
                                        fetch_splits=lambda s: _splits_payload())
        assert r.splits == [] and _pos(store) == (100.0, 100.0)

    def test_split_before_entry_ignored_and_not_written(self):
        store = _store()
        _open(store)
        r = run_paper_corporate_actions(store, now=NOW_EX,
                                        fetch_splits=lambda s: _splits_payload(ex="2021-07-20"))
        assert r.splits == []
        with session_scope(store.Session) as s:
            assert s.query(PaperCorporateAction).count() == 0

    def test_fmp_unavailable_applies_nothing_logs_and_retries(self, caplog):
        from data.fmp_client import FMPUnavailable

        store = _store()
        _open(store)

        def down(sym):
            raise FMPUnavailable("breaker open")

        with caplog.at_level("WARNING"):
            r = run_paper_corporate_actions(store, now=NOW_EX, fetch_splits=down)
        assert r.splits == [] and "split:X" in r.fetch_failed
        assert _pos(store) == (100.0, 100.0)
        assert "retried next cycle" in caplog.text
        # No check marker was written, so the next cycle the same session refetches.
        r2 = run_paper_corporate_actions(store, now=NOW_EX, fetch_splits=lambda s: _splits_payload())
        assert [s["status"] for s in r2.splits] == ["applied"]

    def test_malformed_payload_is_a_failure_not_no_splits(self):
        store = _store()
        _open(store)
        r = run_paper_corporate_actions(store, now=NOW_EX, fetch_splits=lambda s: {"Error": "x"})
        assert r.fetch_failed == {"split:X": "malformed_payload:dict"}
        assert store.corporate_action_checked_symbols("2026-03-02", "split") == set()

    def test_stops_writing_when_cycle_stops_persisting(self):
        store = _store()
        _open(store)
        r = run_paper_corporate_actions(store, now=NOW_EX, may_persist=lambda: False,
                                        fetch_splits=lambda s: _splits_payload())
        assert r.reason == "stopped_persisting" and r.splits == []
        assert _pos(store) == (100.0, 100.0)

    def test_option_positions_never_fetched(self):
        store = _store()
        anchors, _ = store.corporate_action_watchlist()
        assert anchors == {}
        r = run_paper_corporate_actions(store, now=NOW_EX, fetch_splits=lambda s: pytest.fail("fetched"))
        assert r.reason == "no_open_stock_positions"


class TestSplitSideState:
    def test_entry_snapshot_atr_and_price_rebased(self):
        store = _store()
        _open(store, indicators={"atr_at_entry": 4.0, "rsi": 55})
        with session_scope(store.Session) as s:
            snap_id = s.query(PaperPosition).one().entry_snapshot_id
        assert snap_id
        store.apply_split("X", EX, 4, 1)
        snap = store.get_entry_snapshot(snap_id)
        ind = json.loads(snap["key_indicators_json"])
        assert snap["entry_price"] == pytest.approx(25.0)
        assert snap["qty"] == pytest.approx(400.0)
        assert ind["atr_at_entry"] == pytest.approx(1.0)
        assert ind["rsi"] == 55
        assert ind["corporate_actions"][0]["atr_at_entry_before"] == 4.0

    def test_atr_stop_not_tripped_by_split(self):
        """Before the snapshot rebase: entry 25 - 2 x 4 (old ATR) = 17 stop;
        after: 25 - 2 x 1 = 23. A real drop to 22 triggers only the latter."""
        from execution.paper_entry_rules import evaluate_atr_stop

        store = _store()
        _open(store, indicators={"atr_at_entry": 4.0})
        store.apply_split("X", EX, 4, 1)
        pos = store.open_positions_by_strategy(["main_pipeline"])["main_pipeline"][0]
        ind = store.open_position_entry_indicators("main_pipeline")["X"]
        decision, _ = evaluate_atr_stop(symbol="X", entry_price=pos["avg_entry_price"], price=22.0,
                                        entry_atr=ind["atr_at_entry"], current_atr=None, multiple=2.0)
        assert decision is not None and decision.stop_level == pytest.approx(23.0)
        decision, reason = evaluate_atr_stop(symbol="X", entry_price=pos["avg_entry_price"],
                                             price=25.0, entry_atr=ind["atr_at_entry"],
                                             current_atr=None, multiple=2.0)
        assert decision is None and reason == "not_triggered"

    def test_rule_shadow_legs_rebased_same_transaction(self):
        from data.rule_shadow_store import RuleShadowStore

        store = _store()
        _open(store)
        shadow = RuleShadowStore(db_url=str(store.engine.url))
        shadow.open_legs([{
            "study_id": "s1", "arm": "A", "symbol": "X", "source_entry_ts": ENTRY,
            "source_entry_price": 100.0, "qty": 100.0, "atr_multiple": 2.0, "entry_atr": 4.0,
        }], opened_at=ENTRY)
        # A leg opened after the ex-date (already post-split prices) stays.
        shadow.open_legs([{
            "study_id": "s1", "arm": "B", "symbol": "X", "source_entry_ts": datetime(2026, 3, 3),
            "source_entry_price": 25.0, "qty": 10.0, "atr_multiple": 2.0, "entry_atr": 1.0,
        }], opened_at=datetime(2026, 3, 3))
        res = store.apply_split("X", EX, 4, 1)
        assert res["shadow_legs"] == 1
        with store.engine.connect() as c:
            rows = dict((r[0], r[1:]) for r in c.execute(text(
                "SELECT arm, source_entry_price, qty, entry_atr FROM rule_shadow_legs")))
        assert rows["A"] == (pytest.approx(25.0), pytest.approx(400.0), pytest.approx(1.0))
        assert rows["B"] == (25.0, 10.0, 1.0)

    def test_sleeve_positions_adjust_too(self):
        store = _store()
        for sid in ("main_pipeline", "module/momentum", "rulearm/s3/B", "spy_timing/v1"):
            _open(store, qty=10.0, price=100.0, sid=sid)
        res = store.apply_split("X", EX, 2, 1)
        assert len(res["applied"]) == 4
        for sid in ("main_pipeline", "module/momentum", "rulearm/s3/B", "spy_timing/v1"):
            assert _pos(store, sid=sid) == (pytest.approx(20.0), pytest.approx(50.0))
        # The sleeve read path (no mark) sees the adjusted rows.
        by = store.open_positions_by_strategy(["module/momentum"])
        assert by["module/momentum"][0]["qty"] == pytest.approx(20.0)

    def test_split_is_not_a_trade(self):
        store = _store()
        _open(store)
        with session_scope(store.Session) as s:
            n_orders = s.query(PaperOrder).count()
        cash = store.get_account().cash
        store.apply_split("X", EX, 4, 1)
        with session_scope(store.Session) as s:
            assert s.query(PaperOrder).count() == n_orders
            assert s.query(PaperClosedTrade).count() == 0
        assert store.get_account().cash == cash
