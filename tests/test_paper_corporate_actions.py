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
from datetime import date, datetime, timedelta, timezone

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
from execution.paper_corporate_actions import (
    parse_dividends,
    parse_splits,
    run_paper_corporate_actions as _run_ca,
)


def run_paper_corporate_actions(store, **kw):
    """The runner with no dividend history unless a test passes one."""
    kw.setdefault("fetch_dividends", lambda s: [])
    kw.setdefault("fetch_splits", lambda s: [])
    return _run_ca(store, **kw)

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
        closed_at = datetime(2026, 2, 2, 15)      # closed BEFORE the ex-date
        with session_scope(store.Session) as s:
            s.query(PaperOrder).filter_by(client_order_id="c-a").update({"timestamp": closed_at})
            s.query(PaperClosedTrade).update({"exit_ts": closed_at})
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

    def test_late_split_rebased_through_an_add_after_ex_date(self, monkeypatch):
        """FMP listed the 4:1 late; the position bought 10 more at $25 after
        the ex-date. Rebuilt exactly: 400 + 10 sh, cost 10,000 + 250."""
        store = _store()
        _open(store, qty=100.0, price=100.0)
        assert store.apply_fill("late", "X", "buy", 10.0, 25.0, 0.0, strategy_id="main_pipeline")
        res = store.apply_split("X", EX, 4, 1)
        assert res["skipped"] == [] and res["applied"][0]["note"].startswith("rebased_through_post_ex_fills")
        qty, avg = _pos(store)
        assert qty == pytest.approx(410.0) and avg == pytest.approx(10_250.0 / 410.0)
        assert _equity_at(store, monkeypatch, 25.0) == pytest.approx(100_000.0)   # no fake loss

    def test_late_split_close_after_ex_date_is_corrected(self, monkeypatch):
        """A sale of 40 post-split shares at $25 before the split was applied
        was booked against the $100 basis (-$3,000). The split re-books it at
        the new $25 basis ($0) and the position becomes 360 @ $25."""
        sent = []
        monkeypatch.setattr("alerting.notify", lambda t, m, p="default": sent.append((t, m, p)) or True)
        store = _store()
        _open(store, qty=100.0, price=100.0)
        assert store.apply_fill("cut", "X", "sell", 40.0, 25.0, 0.0, strategy_id="main_pipeline")
        with session_scope(store.Session) as s:
            assert s.query(PaperClosedTrade).one().realized_pnl == pytest.approx(-3_000.0)
        r = run_paper_corporate_actions(store, now=NOW_EX, fetch_splits=lambda s: _splits_payload())
        qty, avg = _pos(store)
        assert qty == pytest.approx(360.0) and avg == pytest.approx(25.0)
        fixed = r.splits[0]["closed_trades_corrected"]
        assert len(fixed) == 1 and fixed[0]["old_realized_pnl"] == pytest.approx(-3_000.0)
        with session_scope(store.Session) as s:
            t = s.query(PaperClosedTrade).one()
            assert t.realized_pnl == pytest.approx(0.0) and t.entry_price == pytest.approx(25.0)
            assert t.realized_pnl_pct == pytest.approx(0.0)
        assert r.attention == [] and sent == []          # fixed, nothing left to review

    def test_late_split_after_stop_out_reinstates_the_split_shares(self):
        """The likely real case: FMP down on the ex-date, the -75% mark trips a
        stop that sells the 100 shares the ledger believes it holds, at $24.
        A real account would still hold 300 of its 400 split shares. The
        split re-books the close (100 x ($24 - $25) = -$100 instead of
        -$7,600) and reinstates 300 sh @ $25."""
        store = _store()
        _open(store, qty=100.0, price=100.0)
        assert store.apply_fill("stop", "X", "sell", 100.0, 24.0, 0.0, strategy_id="main_pipeline")
        with session_scope(store.Session) as s:
            assert s.query(PaperClosedTrade).one().realized_pnl == pytest.approx(-7_600.0)
        assert _pos(store) is None
        r = run_paper_corporate_actions(store, now=datetime(2026, 3, 3, 14, tzinfo=timezone.utc),
                                        fetch_splits=lambda s: _splits_payload())
        assert "split_shares_reinstated" in r.splits[0]["applied"][0]["note"]
        assert _pos(store) == (pytest.approx(300.0), pytest.approx(25.0))
        with session_scope(store.Session) as s:
            t = s.query(PaperClosedTrade).one()
            assert t.entry_price == pytest.approx(25.0) and t.realized_pnl == pytest.approx(-100.0)
            assert s.query(PaperPosition).one().entry_ts == ENTRY

    def test_late_split_after_short_cover_reinstates_the_short(self):
        """Short 100 @ $100; the -75% drop looks like a +$7,400 win and the
        ledger covers 100 at $26. Really short 400: 300 still owed."""
        store = _store()
        _open(store, qty=100.0, price=100.0, sid="fwd/x", short=True)
        assert store.apply_fill("cover", "X", "buy", 100.0, 26.0, 0.0, strategy_id="fwd/x")
        assert _pos(store, sid="fwd/x") is None
        store.apply_split("X", EX, 4, 1)
        assert _pos(store, sid="fwd/x") == (pytest.approx(-300.0), pytest.approx(25.0))
        with session_scope(store.Session) as s:
            assert s.query(PaperClosedTrade).one().realized_pnl == pytest.approx(-100.0)

    def test_store_api_reinstates_and_corrects_without_the_runner(self):
        store = _store()
        _open(store, qty=100.0, price=100.0)
        assert store.apply_fill("c1", "X", "sell", 100.0, 24.0, 0.0, strategy_id="main_pipeline")
        # The paper later learns of the split and the sleeve sold the rest by hand.
        res = store.apply_split("X", EX, 4, 1)
        assert _pos(store) == (pytest.approx(300.0), pytest.approx(25.0))
        assert res["closed_trades_corrected"][0]["new_realized_pnl"] == pytest.approx(-100.0)

    def test_kelly_row_correction_failure_keeps_paper_fix_and_is_flagged(self, monkeypatch):
        """The bridged Kelly row cannot be corrected (here: no companion
        transactions_store, the bridge is off). The paper close is still re-booked; the row is flagged in
        attention and alerted, never silent."""
        sent = []
        monkeypatch.setattr("alerting.notify", lambda t, m, p="default": sent.append((t, m, p)) or True)
        store = _store()
        _open(store, qty=100.0, price=100.0)
        assert store.apply_fill("cut", "X", "sell", 40.0, 25.0, 0.0, strategy_id="main_pipeline")
        with session_scope(store.Session) as s:
            s.query(PaperClosedTrade).update({"bridge_status": "bridged", "bridged_trade_id": 77})
        r = run_paper_corporate_actions(store, now=NOW_EX, fetch_splits=lambda s: _splits_payload())
        fixed = r.splits[0]["closed_trades_corrected"][0]
        assert fixed["kelly_row_corrected"] is None and fixed["kelly_row_correction_failed"] == 77
        assert fixed["kelly_row_correction_error"] == "transactions_store bridge unavailable"
        with session_scope(store.Session) as s:
            assert s.query(PaperClosedTrade).one().realized_pnl == pytest.approx(0.0)
        assert _pos(store) == (pytest.approx(360.0), pytest.approx(25.0))
        assert r.attention and "kelly_ledger_rows_correction_failed=1" in r.attention[0]["reason"]
        assert len(sent) == 1 and sent[0][2] == "high"

    def test_late_split_unreconstructable_fill_is_skipped_loudly(self):
        store = _store()
        _open(store, qty=100.0, price=100.0)
        assert store.apply_fill("late", "X", "buy", 10.0, 25.0, 0.0, strategy_id="main_pipeline")
        with session_scope(store.Session) as s:
            s.query(PaperOrder).filter_by(client_order_id="late").update({"filled_avg_price": None})
        res = store.apply_split("X", EX, 4, 1)
        assert res["skipped"] == [{"strategy_id": "main_pipeline",
                                   "reason": "fills_after_ex_date_unreconstructable"}]
        assert _pos(store)[0] == 110.0
        assert store.corporate_action_attention()[0]["status"] == "skipped"

    def test_unknown_entry_ts_read_from_the_order_history(self):
        """No entry_ts, but its orders show it was held before the ex-date."""
        store = _store()
        _open(store, when=None)
        res = store.apply_split("X", EX, 4, 1)
        assert res["skipped"] == []
        assert res["applied"][0]["note"].startswith("held_per_order_history")
        assert _pos(store) == (pytest.approx(400.0), pytest.approx(25.0))

    def test_unknown_entry_ts_with_no_orders_is_still_skipped(self):
        store = _store()
        _open(store, when=None)
        with session_scope(store.Session) as s:
            s.query(PaperOrder).delete()
        res = store.apply_split("X", EX, 4, 1)
        assert res["skipped"][0]["reason"] == "entry_ts_unknown"
        assert _pos(store) == (100.0, 100.0)
        assert store.corporate_action_watchlist()[1] == [("X", "main_pipeline")]

    def test_watchlist_anchors_unknown_entry_at_first_order_and_recent_closes(self):
        store = _store()
        _open(store, symbol="AAA", coid="a", when=None)
        _open(store, symbol="BBB", coid="b")
        assert store.apply_fill("cb", "BBB", "sell", 100.0, 100.0, 0.0, strategy_id="main_pipeline")
        anchors, unknown = store.corporate_action_watchlist()
        assert anchors == {"AAA": ENTRY, "BBB": ENTRY} and unknown == []
        assert store.corporate_action_ledger_symbols() == {"AAA", "BBB"}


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

    def test_one_symbol_failing_does_not_skip_the_rest(self, monkeypatch):
        store = _store()
        _open(store, symbol="AAA", coid="a")
        _open(store, symbol="BBB", coid="b")
        real = store.apply_split

        def flaky(symbol, *a, **k):
            if symbol == "AAA":
                raise RuntimeError("database is locked")
            return real(symbol, *a, **k)

        monkeypatch.setattr(store, "apply_split", flaky)
        r = run_paper_corporate_actions(store, now=NOW_EX,
                                        fetch_splits=lambda s: _splits_payload(symbol=s))
        assert r.fetch_failed == {"error:AAA": "RuntimeError: database is locked"}
        assert [x["symbol"] for x in r.splits] == ["BBB"]
        assert _pos(store, symbol="BBB") == (pytest.approx(400.0), pytest.approx(25.0))
        assert store.corporate_action_checked_symbols("2026-03-02", "split") == {"BBB"}   # AAA retried
        monkeypatch.setattr(store, "apply_split", real)
        r2 = run_paper_corporate_actions(store, now=NOW_EX,
                                         fetch_splits=lambda s: _splits_payload(symbol=s))
        assert [x["symbol"] for x in r2.splits] == ["AAA"]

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


# ---------------------------------------------------------------------------
# Part 2: cash dividends
# ---------------------------------------------------------------------------
def _divs_payload(symbol="X", ex=EX, amount=1.0, pay="2026-03-20", adj=None):
    row = {"symbol": symbol, "date": ex, "recordDate": ex, "paymentDate": pay,
           "declarationDate": "2026-02-10", "dividend": amount,
           "adjDividend": amount if adj is None else adj, "frequency": "Quarterly"}
    if pay is None:
        row.pop("paymentDate")
    return [row]


def _effects(store):
    with session_scope(store.Session) as s:
        return [(e.strategy_id, e.status, e.eligible_qty, e.amount, e.pay_date, e.reason)
                for e in s.query(PaperCorporateActionEffect).order_by(PaperCorporateActionEffect.id)]


class TestDividendLongShort:
    def test_long_accrues_on_ex_date_and_is_paid_on_pay_date(self, monkeypatch):
        """The audit's case: 100 sh at $100, $1.00 dividend, ex-date mark $99."""
        store = _store()
        _open(store, qty=100.0, price=100.0)
        before = _equity_at(store, monkeypatch, 100.0)
        r = run_paper_corporate_actions(store, now=NOW_EX, fetch_dividends=lambda s: _divs_payload())
        assert [d["status"] for d in r.dividends] == ["applied"] and r.payments == []
        acct_cash = store.get_account().cash
        # Ex-date: mark drops by the dividend, the receivable keeps equity whole.
        assert _equity_at(store, monkeypatch, 99.0) == pytest.approx(before)
        assert store.get_account().cash == acct_cash
        assert store.get_account().buying_power == pytest.approx(acct_cash)   # not spendable yet
        # Pay date: cash moves, equity unchanged.
        r2 = run_paper_corporate_actions(store, now=datetime(2026, 3, 20, 14, tzinfo=timezone.utc),
                                         fetch_dividends=lambda s: _divs_payload())
        assert [p["amount"] for p in r2.payments] == [pytest.approx(100.0)]
        assert store.get_account().cash == pytest.approx(acct_cash + 100.0)
        assert _equity_at(store, monkeypatch, 99.0) == pytest.approx(before)

    def test_short_owes_the_dividend(self, monkeypatch):
        store = _store()
        _open(store, qty=100.0, price=100.0, sid="fwd/x", short=True)
        before = _equity_at(store, monkeypatch, 100.0)
        run_paper_corporate_actions(store, now=NOW_EX, fetch_dividends=lambda s: _divs_payload(pay=None))
        assert _effects(store) == [("fwd/x", "paid", pytest.approx(-100.0), pytest.approx(-100.0),
                                    EX, None)]
        # The short gains $100 on the mark and pays $100: equity unchanged.
        assert _equity_at(store, monkeypatch, 99.0) == pytest.approx(before)

    def test_no_pay_date_pays_on_ex_date(self):
        store = _store()
        _open(store)
        cash = store.get_account().cash
        r = run_paper_corporate_actions(store, now=NOW_EX, fetch_dividends=lambda s: _divs_payload(pay=None))
        assert r.dividends[0]["pay_date"] == EX
        assert store.get_account().cash == pytest.approx(cash + 100.0)
        assert store.get_corporate_actions()[0]["pay_date_source"] == "ex_date_fallback"

    def test_position_bought_on_ex_date_not_entitled(self):
        store = _store()
        _open(store, when=PaperAccountStore.ex_date_start_utc(EX))
        r = store.accrue_dividend("X", EX, 1.0, "2026-03-20")
        assert r["accrued"] == [] and _effects(store) == []

    def test_raw_dividend_used_not_adjusted(self):
        events, err = parse_dividends("X", _divs_payload(amount=0.04, adj=0.004))
        assert err is None and events[0].amount_per_share == 0.04
        assert parse_dividends("X", [{"symbol": "X", "date": EX, "adjDividend": 1.0}]) == ([], None)


class TestDividendQtyAtPriorClose:
    def test_fills_after_ex_date_walked_back(self):
        """FMP was down on the ex-date; the position added 50 sh the day
        after; the catch-up still pays on the 100 held at the prior close."""
        store = _store()
        _open(store, qty=100.0, price=100.0)
        assert store.apply_fill("add", "X", "buy", 50.0, 99.0, 0.0, strategy_id="main_pipeline")
        with session_scope(store.Session) as s:
            s.query(PaperOrder).filter_by(client_order_id="add").update({"timestamp": datetime(2026, 3, 3, 15)})
        r = store.accrue_dividend("X", EX, 1.0, "2026-03-20")
        assert r["accrued"][0]["eligible_qty"] == pytest.approx(100.0)
        assert r["accrued"][0]["amount"] == pytest.approx(100.0)

    def test_split_after_dividend_walked_back(self):
        """Dividend ex 2026-02-02 (raw $1.00 on the old shares), then a 4:1
        split ex 2026-03-02 applied first: 400 sh today, 100 at the prior close."""
        store = _store()
        _open(store, qty=100.0, price=100.0)
        store.apply_split("X", EX, 4, 1)
        r = store.accrue_dividend("X", "2026-02-02", 1.0, "2026-02-20")
        assert r["accrued"][0]["eligible_qty"] == pytest.approx(100.0)
        assert r["accrued"][0]["amount"] == pytest.approx(100.0)

    def test_runner_applies_split_before_dividend_catch_up(self):
        store = _store()
        _open(store, qty=100.0, price=100.0)
        r = run_paper_corporate_actions(
            store, now=datetime(2026, 3, 5, 14, tzinfo=timezone.utc),
            fetch_splits=lambda s: _splits_payload(),
            fetch_dividends=lambda s: _divs_payload(ex="2026-02-02", pay="2026-02-20", amount=1.0)
            + _divs_payload(ex="2026-03-03", pay="2026-03-25", amount=0.25),
        )
        amounts = sorted(d["accrued"][0]["amount"] for d in r.dividends)
        assert amounts == [pytest.approx(100.0), pytest.approx(100.0)]   # 100 x $1, 400 x $0.25
        assert [p["amount"] for p in r.payments] == [pytest.approx(100.0)]   # only Feb's pay date passed


class TestDividendExactlyOnceAndAttribution:
    def test_two_runs_and_restart_book_once(self):
        store = _store()
        _open(store)
        cash = store.get_account().cash
        payload = lambda s: _divs_payload(pay=None)  # noqa: E731
        run_paper_corporate_actions(store, now=NOW_EX, fetch_dividends=payload)
        run_paper_corporate_actions(store, now=NOW_EX, fetch_dividends=payload)
        restarted = PaperAccountStore(db_url=str(store.engine.url))
        run_paper_corporate_actions(restarted, now=datetime(2026, 3, 3, 14, tzinfo=timezone.utc),
                                    fetch_dividends=payload)
        assert restarted.accrue_dividend("X", EX, 1.0)["status"] == "already_applied"
        assert restarted.pay_due_dividends("2026-12-31") == []
        assert restarted.get_account().cash == pytest.approx(cash + 100.0)
        assert len(_effects(store)) == 1

    def test_income_attributed_to_holding_strategy(self):
        store = _store()
        _open(store, qty=100.0, sid="main_pipeline")
        _open(store, qty=40.0, sid="module/momentum")
        store.accrue_dividend("X", EX, 0.5, None)
        store.pay_due_dividends(EX)
        income = store.corporate_action_income_by_strategy(["main_pipeline", "module/momentum", "other"])
        assert income == {"main_pipeline": pytest.approx(50.0), "module/momentum": pytest.approx(20.0)}
        # The closed-trade stats contract is unchanged: no row for an income-only id.
        assert store.closed_trade_stats_by_strategy(["main_pipeline", "module/momentum"]) == {}

    def test_realized_pnl_stays_trades_only(self):
        store = _store()
        _open(store, qty=100.0, sid="a")
        store.accrue_dividend("X", EX, 1.0, None)
        assert store.apply_fill("c", "X", "sell", 100.0, 101.0, 0.0, strategy_id="a")
        st = store.closed_trade_stats_by_strategy(["a"])["a"]
        assert st == {"n": 1, "realized_pnl": pytest.approx(100.0), "wins": 1,
                      "last_exit_ts": st["last_exit_ts"]}
        assert store.corporate_action_income_by_strategy(["a"]) == {"a": pytest.approx(100.0)}

    def test_sleeve_equity_includes_labelled_income(self):
        from execution.forward_test_sleeves import SleeveState, SleeveTarget, plan_sleeve

        target = SleeveTarget(strategy_id="spy/x", strategy="spy", variant="x", exposure=1.0,
                              as_of="2026-03-02", reason=None)
        no_income = plan_sleeve(target, SleeveState(), price=100.0, sleeve_cash=10_000.0, band=0.0)
        with_income = plan_sleeve(target, SleeveState(income_pnl=100.0), price=100.0,
                                  sleeve_cash=10_000.0, band=0.0)
        assert with_income.sleeve_equity - no_income.sleeve_equity == pytest.approx(100.0)

    def test_module_sleeve_equity_includes_income(self):
        from datetime import date as _date

        from execution.module_sleeves import ModuleSelection, plan_module_sleeve

        sel = ModuleSelection("module/m", "m", targets=[])
        kw = dict(quotes={}, sleeve_cash=5_000.0, k=5, session_date=_date(2026, 3, 2))
        base = plan_module_sleeve(sel, {}, realized_pnl=10.0, **kw)
        plus = plan_module_sleeve(sel, {}, realized_pnl=10.0, income_pnl=25.0, **kw)
        assert plus.sleeve_equity - base.sleeve_equity == pytest.approx(25.0)

    def test_forward_tests_read_reports_income_apart(self, tmp_path):
        from execution.forward_test_ids import all_sleeves
        from pilots.forward_tests import forward_test_rows

        sid = all_sleeves()[0][0]
        store = _store()
        _open(store, symbol="SPY", qty=10.0, sid=sid)
        store.accrue_dividend("SPY", EX, 1.5, None)
        out = forward_test_rows(store=store, output_dir=tmp_path)
        row = next(r for r in out["sleeves"] if r["strategy_id"] == sid)
        assert row["income_pnl"] == pytest.approx(15.0)
        assert row["realized_pnl"] == 0.0 and row["closed_trades"] == 0

    def test_dividend_is_not_a_trade(self):
        from transactions_store import TransactionsStore

        store = _store()
        _open(store)
        with session_scope(store.Session) as s:
            n_orders = s.query(PaperOrder).count()
        store.accrue_dividend("X", EX, 1.0, None)
        store.pay_due_dividends(EX)
        with session_scope(store.Session) as s:
            assert s.query(PaperOrder).count() == n_orders
            assert s.query(PaperClosedTrade).count() == 0
        assert store.count_closed_trades("main_pipeline") == 0
        ts = TransactionsStore(db_url=str(store.engine.url))
        with store.engine.connect() as c:
            has_trades = store._has_table("trades")
            n = c.execute(text("SELECT COUNT(*) FROM trades")).scalar() if has_trades else 0
        assert n == 0 and ts is not None

    def test_fmp_dividends_unavailable_applies_nothing_and_retries(self):
        from data.fmp_client import FMPUnavailable

        store = _store()
        _open(store)
        cash = store.get_account().cash

        def down(sym):
            raise FMPUnavailable("503")

        r = run_paper_corporate_actions(store, now=NOW_EX, fetch_dividends=down)
        assert "dividend:X" in r.fetch_failed and r.dividends == []
        assert store.get_account().cash == cash
        assert store.corporate_action_checked_symbols("2026-03-02", "dividend") == set()
        assert store.corporate_action_checked_symbols("2026-03-02", "split") == {"X"}
        r2 = run_paper_corporate_actions(store, now=NOW_EX, fetch_dividends=lambda s: _divs_payload(pay=None))
        assert [d["status"] for d in r2.dividends] == ["applied"]

    def test_split_fetch_failure_holds_back_dividends(self):
        store = _store()
        _open(store)

        def down(sym):
            raise RuntimeError("boom")

        r = run_paper_corporate_actions(store, now=NOW_EX, fetch_splits=down,
                                        fetch_dividends=lambda s: pytest.fail("fetched dividends"))
        assert r.dividends == []

    def test_paid_after_position_closed(self):
        store = _store()
        _open(store)
        store.accrue_dividend("X", EX, 1.0, "2026-03-20")
        assert store.apply_fill("c", "X", "sell", 100.0, 99.0, 0.0, strategy_id="main_pipeline")
        cash = store.get_account().cash
        run_paper_corporate_actions(store, now=datetime(2026, 3, 20, 14, tzinfo=timezone.utc))
        assert store.get_account().cash == pytest.approx(cash + 100.0)

    def test_holding_closed_after_ex_date_still_earns_the_dividend(self):
        """Held 100 at the prior close, sold the day after the ex-date, the
        dividend booked only later (FMP was down): it is still owed."""
        store = _store()
        _open(store)
        assert store.apply_fill("c", "X", "sell", 100.0, 99.0, 0.0, strategy_id="main_pipeline")
        with session_scope(store.Session) as s:
            s.query(PaperOrder).filter_by(client_order_id="c").update({"timestamp": datetime(2026, 3, 3, 15)})
        r = store.accrue_dividend("X", EX, 1.0, None)
        assert r["accrued"] == [{"strategy_id": "main_pipeline", "eligible_qty": pytest.approx(100.0),
                                 "amount": pytest.approx(100.0)}]

    def test_unknown_entry_ts_dividend_read_from_orders(self):
        store = _store()
        _open(store, when=None)
        r = store.accrue_dividend("X", EX, 0.5, None)
        assert r["accrued"][0]["eligible_qty"] == pytest.approx(100.0) and r["skipped"] == []


class TestPipelineStep:
    def _ctx(self, synthetic=False, force=False):
        from pipeline.context import RunContext

        ctx = RunContext(
            force_account=force, started_at=datetime.now(), watchlist_file="watchlist.txt",
            fetch_account_snapshot_fn=lambda *a, **k: None, build_macro_dto_fn=lambda: None,
            get_provider_fn=lambda: None, fetch_bars_fn=lambda *a: {},
            build_context_extras_fn=lambda *a: {}, advisory_evaluate_fn=lambda *a, **k: None,
        )
        ctx.context_extras["data_is_synthetic"] = synthetic
        return ctx

    @pytest.mark.parametrize("synthetic,force", [(True, False), (False, True)])
    def test_skips_synthetic_and_dry_run(self, monkeypatch, synthetic, force):
        import asyncio

        from pipeline.production_steps import PaperCorporateActionsStep

        monkeypatch.setattr("execution.paper_corporate_actions.run_paper_corporate_actions",
                            lambda *a, **k: pytest.fail("ran"))
        ctx = self._ctx(synthetic=synthetic, force=force)
        asyncio.run(PaperCorporateActionsStep().run(ctx))
        assert "paper_corporate_actions" not in ctx.context_extras

    def test_runs_and_never_raises(self, monkeypatch):
        import asyncio

        from pipeline.production_steps import PaperCorporateActionsStep

        def boom(*a, **k):
            raise RuntimeError("db locked")

        monkeypatch.setattr("execution.paper_corporate_actions.run_paper_corporate_actions", boom)
        ctx = self._ctx()
        asyncio.run(PaperCorporateActionsStep().run(ctx))   # logged, not raised
        assert "paper_corporate_actions" not in ctx.context_extras

    def test_disabled_setting(self, monkeypatch):
        import asyncio

        from pipeline.production_steps import PaperCorporateActionsStep

        monkeypatch.setattr("settings.settings.PAPER_CORPORATE_ACTIONS_ENABLED", False)
        monkeypatch.setattr("execution.paper_corporate_actions.run_paper_corporate_actions",
                            lambda *a, **k: pytest.fail("ran"))
        asyncio.run(PaperCorporateActionsStep().run(self._ctx()))

    def test_step_runs_before_any_paper_mark_or_order(self):
        import inspect as _inspect

        import main_orchestrator

        src = _inspect.getsource(main_orchestrator)
        i_fetch = src.index("            AsyncDataFetchStep(),\n            PaperCorporateActionsStep(),")
        assert i_fetch < src.index("            RunPipelineStep(),\n            AdvisoryOverlayStep(),")

    def test_runs_with_should_persist_and_records_report(self, monkeypatch):
        import asyncio

        from execution.paper_corporate_actions import CorporateActionsReport
        from pipeline.production_steps import PaperCorporateActionsStep

        seen = {}

        def fake(store, *, may_persist):
            seen["may_persist"] = may_persist()
            return CorporateActionsReport(ran=True, session_date="2026-03-02")

        monkeypatch.setattr("execution.paper_corporate_actions.run_paper_corporate_actions", fake)
        ctx = self._ctx()
        asyncio.run(PaperCorporateActionsStep().run(ctx))
        assert seen == {"may_persist": True}
        assert ctx.context_extras["paper_corporate_actions"]["ran"] is True


class TestSnapshotVisibility:
    def test_summary_counts_failures_skips_and_attention(self):
        from execution.paper_corporate_actions import snapshot_summary

        store = _store()
        _open(store, symbol="AAA", coid="a")
        _open(store, symbol="BBB", coid="b", when=None)    # unknown entry_ts and no orders
        with session_scope(store.Session) as s:
            s.query(PaperOrder).filter_by(client_order_id="b").delete()

        def splits(sym):
            if sym == "AAA":
                raise RuntimeError("FMP 503")
            return []

        r = run_paper_corporate_actions(store, now=NOW_EX, fetch_splits=splits)
        summary = snapshot_summary(r.to_dict())
        assert summary["fetch_failed"] == {"split:AAA": "RuntimeError: FMP 503"}
        assert summary["unknown_entry_ts"] == ["main_pipeline/BBB"]
        assert summary["splits_applied"] == 0 and summary["attention"] == []
        assert snapshot_summary(None) is None

    def test_state_snapshot_carries_the_block(self, tmp_path, monkeypatch):
        import json as _json

        import pandas as pd

        import main_orchestrator as mo
        from settings import settings as _settings

        monkeypatch.setattr(_settings, "OUTPUT_DIR", tmp_path)
        monkeypatch.setattr(_settings, "DATABASE_URL", f"sqlite:///{tmp_path / 'r.db'}")
        df = pd.DataFrame([{"Symbol": "AAPL", "Action Signal": "BUY", "Price": 1.0}])
        block = {"session_date": "2026-03-02", "fetch_failed": {"split:X": "503"}, "attention": []}
        mo._write_state_snapshot({}, df, ["AAPL"], paper_corporate_actions=block)
        snap = _json.loads((tmp_path / "state_snapshot.json").read_text(encoding="utf-8"))
        assert snap["paper_corporate_actions"] == block
        mo._write_state_snapshot({}, df, ["AAPL"])
        snap = _json.loads((tmp_path / "state_snapshot.json").read_text(encoding="utf-8"))
        assert snap["paper_corporate_actions"] is None


# ---------------------------------------------------------------------------
# Partial fills (#1461) in the split / dividend replays (batch review 3)
# ---------------------------------------------------------------------------
class TestReplaysCountPartialFills:
    """#1461 stores capped fills as ``partially_filled``. The split rebuild and
    the dividend walk-back must count them like FILLED orders, or a late split
    books phantom shares and a late dividend pays on the wrong quantity."""

    def test_late_split_rebased_through_a_partial_add(self, monkeypatch):
        store = _store()
        _open(store, qty=100.0, price=100.0)
        assert store.apply_fill("late-partial", "X", "buy", 40.0, 25.0, 0.0,
                                status="partially_filled", strategy_id="main_pipeline")
        res = store.apply_split("X", EX, 4, 1)
        assert res["skipped"] == []
        qty, avg = _pos(store)
        # 400 split shares + 40 bought after the ex-date at $25; cost 10,000 + 1,000.
        assert qty == pytest.approx(440.0)
        assert avg == pytest.approx(11_000.0 / 440.0)
        assert _equity_at(store, monkeypatch, 25.0) == pytest.approx(100_000.0)  # no phantom gain

    def test_dividend_walks_back_a_partial_sell(self):
        store = _store()
        _open(store, qty=100.0, price=100.0)
        assert store.apply_fill("trim-partial", "X", "sell", 40.0, 99.0, 0.0,
                                status="partially_filled", strategy_id="main_pipeline")
        with session_scope(store.Session) as s:
            s.query(PaperOrder).filter_by(client_order_id="trim-partial").update(
                {"timestamp": datetime(2026, 3, 3, 15)})
        r = store.accrue_dividend("X", EX, 1.0, "2026-03-20")
        assert r["accrued"][0]["eligible_qty"] == pytest.approx(100.0)
        assert r["accrued"][0]["amount"] == pytest.approx(100.0)

    def test_dividend_walks_back_a_partial_buy(self):
        store = _store()
        _open(store, qty=100.0, price=100.0)
        assert store.apply_fill("add-partial", "X", "buy", 30.0, 99.0, 0.0,
                                status="partially_filled", strategy_id="main_pipeline")
        with session_scope(store.Session) as s:
            s.query(PaperOrder).filter_by(client_order_id="add-partial").update(
                {"timestamp": datetime(2026, 3, 3, 15)})
        r = store.accrue_dividend("X", EX, 1.0, "2026-03-20")
        assert r["accrued"][0]["eligible_qty"] == pytest.approx(100.0)


class TestSplitTypes:
    """FMP's splits feed also lists stock dividends, bonus issues, ADR ratio
    changes and spin-offs (live calendar, 2026-11-26). Only share-count
    changes are applied; a spin-off's ratio is an adjustment factor, not a
    share count, and applying it would invent shares."""

    def _run(self, store, split_type, num, den):
        payload = [{"symbol": "X", "date": EX, "numerator": num, "denominator": den,
                    "splitType": split_type}]
        return run_paper_corporate_actions(store, now=NOW_EX, fetch_splits=lambda s: payload)

    def test_spin_off_is_never_applied_and_is_flagged(self, monkeypatch):
        sent = []
        monkeypatch.setattr("alerting.notify", lambda t, m, p="default": sent.append(m) or True)
        store = _store()
        _open(store, qty=100.0, price=100.0)
        r = self._run(store, "spin-off", 1333, 200)          # CTVA 2026-10-01 in the live feed
        assert _pos(store) == (100.0, 100.0)
        assert r.splits[0]["skipped"] == [{"strategy_id": "main_pipeline", "reason": "not_a_split:spin-off"}]
        assert r.attention and r.attention[0]["reason"] == "not_a_split:spin-off"
        assert len(sent) == 1
        assert self._run(store, "spin-off", 1333, 200).splits == []   # recorded once

    @pytest.mark.parametrize("split_type,num,den", [("stock-dividend", 27, 25), ("bonus-issue", 11, 10),
                                                    ("adr-change", 4, 1)])
    def test_share_count_changes_are_applied(self, split_type, num, den):
        store = _store()
        _open(store, qty=100.0, price=100.0)
        r = self._run(store, split_type, num, den)
        assert r.splits[0]["skipped"] == [] and r.attention == []
        qty, avg = _pos(store)
        assert qty == pytest.approx(100.0 * num / den) and qty * avg == pytest.approx(10_000.0)

    def test_blank_type_is_applied_and_flagged(self):
        store = _store()
        _open(store, qty=100.0, price=10.0)
        r = self._run(store, None, 1, 8)                       # e.g. RETO 1:8 with no splitType
        assert _pos(store) == (pytest.approx(12.5), pytest.approx(80.0))
        assert r.attention and "split_type_blank" in r.attention[0]["reason"]

    def test_unrecognised_type_is_not_applied(self):
        store = _store()
        _open(store)
        r = self._run(store, "merger", 3, 2)
        assert _pos(store) == (100.0, 100.0)
        assert r.splits[0]["skipped"][0]["reason"] == "split_type_unrecognised:merger"


class TestReopenedAfterExDate:
    """Held at the prior close, closed after the ex-date and re-opened before
    the event was processed (FMP late or down). The open position's entry_ts
    is after the ex-date, but the order history shows the prior-close
    holding; the old code read only entry_ts and skipped it silently."""

    def _close_and_reopen(self, store, sell_px, buy_qty, buy_px, indicators=None):
        assert store.apply_fill("c", "X", "sell", 100.0, sell_px, 0.0, strategy_id="main_pipeline")
        assert _pos(store) is None
        kw = {} if indicators is None else dict(provenance="pipeline",
                                                key_indicators_json=json.dumps(indicators))
        assert store.apply_fill("re", "X", "buy", buy_qty, buy_px, 0.0, strategy_id="main_pipeline", **kw)
        with session_scope(store.Session) as s:
            p = s.query(PaperPosition).one()
            assert p.entry_ts >= PaperAccountStore.ex_date_start_utc(EX)
            return p.entry_snapshot_id

    def test_dividend_booked_for_the_prior_close_holding(self):
        store = _store()
        _open(store)
        self._close_and_reopen(store, 99.0, 50.0, 99.0)
        r = store.accrue_dividend("X", EX, 1.0, None)
        assert r["skipped"] == []
        assert r["accrued"] == [{"strategy_id": "main_pipeline", "eligible_qty": pytest.approx(100.0),
                                 "amount": pytest.approx(100.0)}]
        assert [e[5] for e in _effects(store)] == ["reopened_after_ex_date"]

    def test_late_split_corrects_the_close_and_reinstates_into_the_new_position(self):
        """100 @ $100, stopped out at $24 on the unadjusted mark, re-bought 50
        @ $25. Really held 400 after the 4:1: the close re-books at -$100 and
        the position is 300 reinstated + 50 bought = 350 @ $25."""
        store = _store()
        _open(store, qty=100.0, price=100.0)
        snap_id = self._close_and_reopen(store, 24.0, 50.0, 25.0,
                                         indicators={"atr_at_entry": 1.0})
        res = store.apply_split("X", EX, 4, 1)
        assert res["skipped"] == [] and len(res["applied"]) == 1
        note = res["applied"][0]["note"]
        assert "reopened_after_ex_date" in note and "entry_snapshot_post_ex_unchanged" in note
        assert _pos(store) == (pytest.approx(350.0), pytest.approx(25.0))
        with session_scope(store.Session) as s:
            t = s.query(PaperClosedTrade).one()
            assert t.entry_price == pytest.approx(25.0) and t.realized_pnl == pytest.approx(-100.0)
        # The re-opened position's snapshot was taken at a post-split price.
        snap = store.get_entry_snapshot(snap_id)
        assert snap["entry_price"] == pytest.approx(25.0)
        assert json.loads(snap["key_indicators_json"])["atr_at_entry"] == pytest.approx(1.0)

    def test_genuinely_new_position_still_untouched(self):
        store = _store()
        assert store.apply_fill("new", "X", "buy", 50.0, 25.0, 0.0, strategy_id="main_pipeline")
        assert store.apply_split("X", EX, 4, 1)["applied"] == []
        assert store.accrue_dividend("X", EX, 1.0, None)["accrued"] == []
        assert _pos(store) == (50.0, 25.0)


class TestKellyLedgerCorrection:
    """Operator decision 2026-11-26: a re-booked paper close that was already
    bridged into transactions_store (the Kelly sample) is corrected there too,
    narrowly (entry_price only) and audited (trade_corrections)."""

    @pytest.fixture(autouse=True)
    def _bridge_on(self, monkeypatch):
        monkeypatch.setattr("settings.settings.PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True,
                            raising=False)
        monkeypatch.setattr("settings.settings.KELLY_SAMPLE_START_DATE", "", raising=False)

    @staticmethod
    def _trades(store):
        with store.engine.connect() as c:
            return [dict(r._mapping) for r in c.execute(text("SELECT * FROM trades ORDER BY trade_id"))]

    @staticmethod
    def _kelly_returns(store):
        from sizing.kelly import _clean_trade_returns, _per_strategy_model_sample
        sample = _per_strategy_model_sample(store._transactions_store.closed_trades_df(), "main_pipeline")
        return list(_clean_trade_returns(sample)[1])

    def _bridged_late_split_close(self, store, monkeypatch):
        sent = []
        monkeypatch.setattr("alerting.notify", lambda t, m, p="default": sent.append((t, m, p)) or True)
        # An unrelated closed model trade that must stay byte-identical.
        _open(store, symbol="Y", qty=10.0, price=50.0, coid="open-y")
        assert store.apply_fill("close-y", "Y", "sell", 10.0, 55.0, 0.0, strategy_id="main_pipeline")
        _open(store, qty=100.0, price=100.0)
        assert store.apply_fill("cut", "X", "sell", 40.0, 25.0, 0.0, strategy_id="main_pipeline")
        with session_scope(store.Session) as s:
            t = s.query(PaperClosedTrade).filter_by(symbol="X").one()
            assert t.bridge_status == "bridged", t.bridge_error
            tid = t.bridged_trade_id
        return tid, sent

    def test_bridged_close_rebooked_and_kelly_reads_the_new_return(self, monkeypatch):
        store = _store()
        tid, sent = self._bridged_late_split_close(store, monkeypatch)
        before = self._trades(store)
        x_before = next(r for r in before if r["trade_id"] == tid)
        assert x_before["entry_price"] == pytest.approx(100.0) and x_before["exit_price"] == pytest.approx(25.0)
        assert sorted(self._kelly_returns(store)) == [pytest.approx(-0.75), pytest.approx(0.10)]

        r = run_paper_corporate_actions(store, now=NOW_EX, fetch_splits=lambda s: _splits_payload())

        fixed = r.splits[0]["closed_trades_corrected"][0]
        assert fixed["kelly_row_corrected"] == tid and fixed["kelly_row_correction_failed"] is None
        assert "kelly_ledger_rows_corrected=1" in r.splits[0]["applied"][0]["note"]
        assert r.attention == [] and sent == []
        after = self._trades(store)
        # Only entry_price of the bridged row changed; every other field and row is identical.
        x_after = next(r for r in after if r["trade_id"] == tid)
        assert x_after["entry_price"] == pytest.approx(25.0)
        assert {k: v for k, v in x_after.items() if k != "entry_price"} == \
            {k: v for k, v in x_before.items() if k != "entry_price"}
        assert [r for r in after if r["trade_id"] != tid] == [r for r in before if r["trade_id"] != tid]
        # Kelly's sample reads the corrected return (0%, not -75%).
        assert sorted(self._kelly_returns(store)) == [pytest.approx(0.0), pytest.approx(0.10)]
        with store.engine.connect() as c:
            audit = [dict(a._mapping) for a in c.execute(text("SELECT * FROM trade_corrections"))]
        assert len(audit) == 1 and audit[0]["trade_id"] == tid and audit[0]["field"] == "entry_price"
        assert audit[0]["old_value"] == pytest.approx(100.0) and audit[0]["new_value"] == pytest.approx(25.0)
        assert "late stock split X" in audit[0]["reason"]

    def test_mismatched_row_is_refused_and_flagged(self, monkeypatch):
        """The bridged row no longer matches what the paper close bridged
        (here its entry_price was changed): nothing in trades is written."""
        store = _store()
        tid, sent = self._bridged_late_split_close(store, monkeypatch)
        with store.engine.begin() as c:
            c.execute(text("UPDATE trades SET entry_price = 99.0 WHERE trade_id = :t"), {"t": tid})
        before = self._trades(store)
        r = run_paper_corporate_actions(store, now=NOW_EX, fetch_splits=lambda s: _splits_payload())
        fixed = r.splits[0]["closed_trades_corrected"][0]
        assert fixed["kelly_row_correction_failed"] == tid and "entry_price is 99" in fixed["kelly_row_correction_error"]
        assert self._trades(store) == before
        with store.engine.connect() as c:
            assert c.execute(text("SELECT COUNT(*) FROM trade_corrections")).scalar() == 0
        with session_scope(store.Session) as s:   # the paper correction stands
            assert s.query(PaperClosedTrade).filter_by(symbol="X").one().realized_pnl == pytest.approx(0.0)
        assert r.attention and "kelly_ledger_rows_correction_failed=1" in r.attention[0]["reason"]
        assert len(sent) == 1

    def test_correction_runs_once(self, monkeypatch):
        store = _store()
        tid, _sent = self._bridged_late_split_close(store, monkeypatch)
        run_paper_corporate_actions(store, now=NOW_EX, fetch_splits=lambda s: _splits_payload())
        snap = self._trades(store)
        store.apply_split("X", EX, 4, 1)   # already applied: a no-op
        assert self._trades(store) == snap
        with store.engine.connect() as c:
            assert c.execute(text("SELECT COUNT(*) FROM trade_corrections")).scalar() == 1



class TestReplayReview4:
    """Batch review #4 (2026-11-26): four defects in the late-split /
    dividend replay. Each test is the reviewer's scenario."""

    @pytest.fixture(autouse=True)
    def _bridge_on(self, monkeypatch):
        monkeypatch.setattr("settings.settings.PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True,
                            raising=False)
        monkeypatch.setattr("settings.settings.KELLY_SAMPLE_START_DATE", "", raising=False)
        monkeypatch.setattr("alerting.notify", lambda *a, **k: True)

    @staticmethod
    def _closes(store):
        with session_scope(store.Session) as s:
            return [(float(t.qty), float(t.entry_price), float(t.realized_pnl), t.bridged_trade_id)
                    for t in s.query(PaperClosedTrade).order_by(PaperClosedTrade.exit_ts,
                                                                PaperClosedTrade.trade_id)]

    @staticmethod
    def _trade_row(store, tid):
        with store.engine.connect() as c:
            return dict(c.execute(text("SELECT * FROM trades WHERE trade_id = :t"), {"t": tid}).one()._mapping)

    # -- 1. a re-opened holding that sold anything ---------------------------
    def test_reopened_holding_with_a_later_sell_corrects_every_close(self):
        store = _store()
        _open(store, qty=100.0, price=100.0)
        assert store.apply_fill("stop", "X", "sell", 100.0, 24.0, 0.0, strategy_id="main_pipeline")
        assert store.apply_fill("re", "X", "buy", 50.0, 25.0, 0.0, strategy_id="main_pipeline")
        assert store.apply_fill("trim", "X", "sell", 20.0, 26.0, 0.0, strategy_id="main_pipeline")
        res = store.apply_split("X", EX, 4, 1)
        note = res["applied"][0]["note"]
        assert "closed_trades_unmatched" not in note, note
        assert _pos(store) == (pytest.approx(330.0), pytest.approx(25.0))
        (q1, e1, p1, tid1), (q2, e2, p2, _t2) = self._closes(store)
        assert (q1, e1, p1) == (100.0, pytest.approx(25.0), pytest.approx(-100.0))
        assert (q2, e2, p2) == (20.0, pytest.approx(25.0), pytest.approx(20.0))
        assert self._trade_row(store, tid1)["entry_price"] == pytest.approx(25.0)

    def test_reopened_holding_fully_closed_again_corrects_and_reinstates(self):
        store = _store()
        _open(store, qty=100.0, price=100.0)
        assert store.apply_fill("stop", "X", "sell", 100.0, 24.0, 0.0, strategy_id="main_pipeline")
        assert store.apply_fill("re", "X", "buy", 50.0, 25.0, 0.0, strategy_id="main_pipeline")
        assert store.apply_fill("out", "X", "sell", 50.0, 26.0, 0.0, strategy_id="main_pipeline")
        assert _pos(store) is None
        res = store.apply_split("X", EX, 4, 1)
        assert "closed_trades_unmatched" not in res["applied"][0]["note"]
        assert _pos(store) == (pytest.approx(300.0), pytest.approx(25.0))
        assert [c[:3] for c in self._closes(store)] == [
            (100.0, pytest.approx(25.0), pytest.approx(-100.0)),
            (50.0, pytest.approx(25.0), pytest.approx(50.0))]

    # -- 2. a dividend booked while the split was still unlisted -------------
    @pytest.mark.parametrize("short", [False, True])
    def test_dividend_booked_before_the_split_is_rebased(self, short):
        store = _store()
        _open(store, qty=100.0, price=100.0, sid="fwd/x" if short else "main_pipeline", short=short)
        sid = "fwd/x" if short else "main_pipeline"
        store.accrue_dividend("X", "2026-03-04", 0.25, "2026-03-20")
        store.apply_split("X", EX, 4, 1)
        eff = [e for e in _effects(store) if e[0] == sid]
        sign = -1.0 if short else 1.0
        eff = [e for e in eff if e[1] in ("accrued", "paid")]
        assert eff == [(sid, "accrued", pytest.approx(sign * 400.0), pytest.approx(sign * 100.0),
                        "2026-03-20", eff[0][5])]
        assert eff[0][5] and "rebased_for_split" in eff[0][5]

    def test_paid_dividend_rebased_moves_the_difference_in_cash(self):
        store = _store()
        _open(store, qty=100.0, price=100.0)
        store.accrue_dividend("X", "2026-03-04", 0.25, None)
        store.pay_due_dividends("2026-03-04")
        cash = store.get_account().cash
        store.apply_split("X", EX, 4, 1)
        assert store.get_account().cash == pytest.approx(cash + 75.0)
        (_sid, status, qty, amt, _pay, reason), = _effects(store)[:1]
        assert (status, qty, amt) == ("paid", pytest.approx(400.0), pytest.approx(100.0))

    def test_dividend_missed_after_a_stop_out_is_booked_once_split_shares_are_back(self):
        """Stop sold the ledger's 100 on 03-03, between the split (03-02)
        and the dividend (03-04): no effect row was written. The split
        reinstates 300 shares, which were held at the dividend's prior close."""
        store = _store()
        _open(store, qty=100.0, price=100.0)
        assert store.apply_fill("stop", "X", "sell", 100.0, 24.0, 0.0, strategy_id="main_pipeline")
        with session_scope(store.Session) as s:
            s.query(PaperOrder).filter_by(client_order_id="stop").update({"timestamp": datetime(2026, 3, 3, 15)})
            s.query(PaperClosedTrade).update({"exit_ts": datetime(2026, 3, 3, 15)})
        assert store.accrue_dividend("X", "2026-03-04", 0.25, None)["accrued"] == []
        store.apply_split("X", EX, 4, 1)
        assert _pos(store) == (pytest.approx(300.0), pytest.approx(25.0))
        divs = [e for e in _effects(store) if e[1] == "accrued"]
        assert [(e[0], e[2], e[3]) for e in divs] == [("main_pipeline", pytest.approx(300.0),
                                                       pytest.approx(75.0))]

    # -- 3. reinstated split shares are one round trip -----------------------
    def test_reinstated_split_shares_count_as_one_trade(self, monkeypatch):
        import main_orchestrator as mo
        from scripts.feature_freeze_status import pipeline_owned
        from sizing.kelly import _per_strategy_model_sample

        store = PaperAccountStore()   # the root conftest redirects it to a temp DB
        store.reset_account(100_000.0)
        _open(store, qty=100.0, price=100.0)
        assert store.apply_fill("stop", "X", "sell", 100.0, 24.0, 0.0, strategy_id="main_pipeline")
        store.apply_split("X", EX, 4, 1)
        assert _pos(store) == (pytest.approx(300.0), pytest.approx(25.0))
        assert store.apply_fill("exit", "X", "sell", 300.0, 30.0, 0.0, strategy_id="main_pipeline")
        counted, _excluded = pipeline_owned(store.get_full_closed_trades(limit=100))
        assert len(counted) == 1
        assert mo._model_paper_closed_count() == 1
        sample = _per_strategy_model_sample(store._transactions_store.closed_trades_df(), "main_pipeline")
        assert len(sample) == 1

    # -- 4. a missed reverse split ------------------------------------------
    def test_missed_reverse_split_oversell_is_rebooked_and_cash_clawed_back(self):
        """100 @ $10, a 1:10 reverse split missed: the ledger sold "100" @
        $100 when only 10 existed (+$9,000 booked, cash $109,000). The truth:
        10 sold @ $100 at a $100 basis, $0, cash $100,000."""
        store = _store()
        _open(store, qty=100.0, price=10.0)
        assert store.apply_fill("sell", "X", "sell", 100.0, 100.0, 0.0, strategy_id="main_pipeline")
        assert store.get_account().cash == pytest.approx(109_000.0)
        store.apply_split("X", EX, 1, 10)
        assert store.get_account().cash == pytest.approx(100_000.0)
        (q, e, p, tid), = self._closes(store)
        assert (q, e, p) == (pytest.approx(10.0), pytest.approx(100.0), pytest.approx(0.0))
        row = self._trade_row(store, tid)
        assert (row["shares"], row["entry_price"], row["exit_price"]) == \
            (pytest.approx(10.0), pytest.approx(100.0), pytest.approx(100.0))

    def test_missed_reverse_split_short_overcover_is_refunded(self):
        """Mirror of the long case: short 100 @ $10, a 1:10 missed, the
        ledger bought back "100" @ $100 when only 10 were owed."""
        store = _store()
        cash0 = store.get_account().cash
        _open(store, qty=100.0, price=10.0, sid="fwd/x", short=True)
        assert store.apply_fill("cover", "X", "buy", 100.0, 100.0, 0.0, strategy_id="fwd/x")
        assert store.get_account().cash == pytest.approx(cash0 - 9_000.0)
        res = store.apply_split("X", EX, 1, 10)
        assert "oversold_shares_removed=90" in res["applied"][0]["note"]
        assert store.get_account().cash == pytest.approx(cash0)
        (q, e, p, _tid), = self._closes(store)
        assert (q, e, p) == (pytest.approx(10.0), pytest.approx(100.0), pytest.approx(0.0))

    def test_reopened_holding_is_one_holding_with_the_original_entry_time(self):
        from scripts.feature_freeze_status import pipeline_owned

        store = _store()
        _open(store, qty=100.0, price=100.0)
        assert store.apply_fill("stop", "X", "sell", 100.0, 24.0, 0.0, strategy_id="main_pipeline")
        assert store.apply_fill("re", "X", "buy", 50.0, 25.0, 0.0, strategy_id="main_pipeline")
        assert store.apply_fill("trim", "X", "sell", 20.0, 26.0, 0.0, strategy_id="main_pipeline")
        store.apply_split("X", EX, 4, 1)
        assert store.apply_fill("exit", "X", "sell", 330.0, 30.0, 0.0, strategy_id="main_pipeline")
        with session_scope(store.Session) as s:
            assert {t.entry_ts for t in s.query(PaperClosedTrade)} == {ENTRY}
        counted, _ = pipeline_owned(store.get_full_closed_trades(limit=100))
        assert len(counted) == 1
        sample = __import__("sizing.kelly", fromlist=["x"])._per_strategy_model_sample(
            store._transactions_store.closed_trades_df(), "main_pipeline")
        assert len(sample) == 1


class TestSplitFeeRefundAndUnverified:
    """Operator decisions 2026-11-26 (.claude/paper_split_fee_refund_oversell_exclusion_*):
    (1) a missed reverse split's oversell refunds the exit fee on the phantom
    shares, pro rata; (2) a late-split close the replay cannot match is
    excluded from the track record, the probe gate and Kelly until resolved."""

    @pytest.fixture(autouse=True)
    def _bridge_on(self, monkeypatch):
        monkeypatch.setattr("settings.settings.PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True,
                            raising=False)
        monkeypatch.setattr("settings.settings.KELLY_SAMPLE_START_DATE", "", raising=False)
        monkeypatch.setattr("settings.settings.PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 0.0, raising=False)
        monkeypatch.setattr("alerting.notify", lambda *a, **k: True)

    @staticmethod
    def _open_with_fee(store, qty, price, fee, sid="main_pipeline", short=False, coid="open-x"):
        assert store.apply_fill(coid, "X", "sell" if short else "buy", qty, price, fee,
                                allow_short=short, collateral_required=qty * price if short else None,
                                strategy_id=sid)
        with session_scope(store.Session) as s:
            s.query(PaperPosition).filter_by(symbol="X", strategy_id=sid).update({"entry_ts": ENTRY})
            s.query(PaperOrder).filter_by(client_order_id=coid).update({"timestamp": ENTRY})

    @staticmethod
    def _close_row(store):
        with session_scope(store.Session) as s:
            t = s.query(PaperClosedTrade).filter_by(symbol="X").one()
            return {"qty": float(t.qty), "entry": float(t.entry_price), "pnl": float(t.realized_pnl),
                    "commission": float(t.commission), "bridged": t.bridged_trade_id}

    @staticmethod
    def _trade(store, tid):
        with store.engine.connect() as c:
            return dict(c.execute(text("SELECT * FROM trades WHERE trade_id = :t"), {"t": tid}).one()._mapping)

    # -- decision 1: prorated fee refund ------------------------------------
    def test_long_oversell_refunds_the_phantom_exit_fee(self):
        """100 @ $10 (entry fee $3), 1:10 missed, the ledger sold "100" @ $100
        with a $5 exit fee. Truth: 10 sold @ $100, exit fee 10/100 x $5 = $0.50.
        Cash $100,000 - $3 - $0.50; P&L -$3.50 (was -$8 with the full $5 kept)."""
        store = _store()
        self._open_with_fee(store, 100.0, 10.0, 3.0)
        assert store.apply_fill("sell", "X", "sell", 100.0, 100.0, 5.0, strategy_id="main_pipeline")
        assert store.get_account().cash == pytest.approx(108_992.0)
        res = store.apply_split("X", EX, 1, 10)
        assert store.get_account().cash == pytest.approx(100_000.0 - 3.0 - 0.5)
        row = self._close_row(store)
        assert (row["qty"], row["entry"], row["commission"], row["pnl"]) == (
            pytest.approx(10.0), pytest.approx(100.0), pytest.approx(0.5), pytest.approx(-3.5))
        fixed = res["closed_trades_corrected"][0]
        assert (fixed["old_commission"], fixed["new_commission"], fixed["fee_refund"]) == (
            pytest.approx(5.0), pytest.approx(0.5), pytest.approx(4.5))
        assert fixed["cash_adjustment"] == pytest.approx(-9_000.0 + 4.5)
        assert "oversold_fees_refunded=4.50" in res["applied"][0]["note"]
        # Audit trail: the split event's detail carries the refund.
        with session_scope(store.Session) as s:
            ev = s.get(PaperCorporateAction, ("X", EX, "split"))
            assert json.loads(ev.detail_json)["closed_trades_corrected"][0]["fee_refund"] == pytest.approx(4.5)
        # Kelly row: net exit = entry + pnl / qty = 100 - 0.35.
        t = self._trade(store, row["bridged"])
        assert (t["shares"], t["entry_price"], t["exit_price"]) == (
            pytest.approx(10.0), pytest.approx(100.0), pytest.approx(99.65))

    def test_short_overcover_refunds_the_phantom_exit_fee(self):
        store = _store()
        cash0 = store.get_account().cash
        self._open_with_fee(store, 100.0, 10.0, 0.0, sid="fwd/x", short=True)
        assert store.apply_fill("cover", "X", "buy", 100.0, 100.0, 5.0, strategy_id="fwd/x")
        assert store.get_account().cash == pytest.approx(cash0 - 9_005.0)
        res = store.apply_split("X", EX, 1, 10)
        assert store.get_account().cash == pytest.approx(cash0 - 0.5)
        row = self._close_row(store)
        assert (row["qty"], row["commission"], row["pnl"]) == (
            pytest.approx(10.0), pytest.approx(0.5), pytest.approx(-0.5))
        assert "oversold_fees_refunded=4.50" in res["applied"][0]["note"]

    def test_unrecorded_fee_is_never_refunded(self):
        """A close whose exit fee is not a usable number (a corrupt negative
        value) gets the share clawback only: no guessed refund, flagged."""
        store = _store()
        self._open_with_fee(store, 100.0, 10.0, 0.0)
        assert store.apply_fill("sell", "X", "sell", 100.0, 100.0, 5.0, strategy_id="main_pipeline")
        with store.engine.begin() as c:
            c.execute(text("UPDATE paper_closed_trades SET commission = -1.0"))
        cash = store.get_account().cash
        res = store.apply_split("X", EX, 1, 10)
        assert store.get_account().cash == pytest.approx(cash - 9_000.0)
        fixed = res["closed_trades_corrected"][0]
        assert fixed["fee_refund"] == 0.0 and fixed["fee_refund_unrecorded"] is True
        assert "oversold_fee_unrecorded" in res["applied"][0]["note"]
        assert self._close_row(store)["commission"] == pytest.approx(-1.0)

    def test_fee_refund_happens_once(self):
        store = _store()
        self._open_with_fee(store, 100.0, 10.0, 0.0)
        assert store.apply_fill("sell", "X", "sell", 100.0, 100.0, 5.0, strategy_id="main_pipeline")
        split = lambda s: _splits_payload(num=1, den=10)  # noqa: E731
        run_paper_corporate_actions(store, now=NOW_EX, fetch_splits=split)
        cash, row = store.get_account().cash, self._close_row(store)
        assert cash == pytest.approx(100_000.0 - 0.5)
        run_paper_corporate_actions(store, now=NOW_EX, fetch_splits=split)
        assert store.apply_split("X", EX, 1, 10)["status"] == "already_applied"
        assert store.get_account().cash == pytest.approx(cash)
        assert self._close_row(store) == row

    # -- decision 2: unmatched closes are excluded until resolved -------------
    @staticmethod
    def _unmatched_oversell():
        """A pipeline winner Y, then X: 100 @ $10, 1:10 missed, sold "100" @
        $100 -- but the order history says 99 were sold, so the replay cannot
        match the close (closed_trades_unmatched)."""
        store = PaperAccountStore()   # root conftest: a temp DB every reader resolves
        store.reset_account(100_000.0)
        _open(store, symbol="Y", qty=10.0, price=50.0, coid="open-y")
        assert store.apply_fill("close-y", "Y", "sell", 10.0, 55.0, 0.0, strategy_id="main_pipeline")
        _open(store, qty=100.0, price=10.0)
        assert store.apply_fill("sell-x", "X", "sell", 100.0, 100.0, 0.0, strategy_id="main_pipeline")
        with session_scope(store.Session) as s:
            s.query(PaperOrder).filter_by(client_order_id="sell-x").update({"filled_qty": 99.0, "qty": 99.0})
        return store

    @staticmethod
    def _counts(store):
        import main_orchestrator as mo
        from pilots.paper_outcomes import compute_paper_outcomes
        from scripts.feature_freeze_status import summarize
        from sizing.kelly import _per_strategy_model_sample

        s = summarize(store.get_full_closed_trades(limit=100), [])
        url = store.engine.url.render_as_string(hide_password=False)
        row = next(r for r in compute_paper_outcomes(db_url=url, include_kelly_pace=False)["strategies"]
                   if r["strategy_id"] == "main_pipeline")
        kelly = _per_strategy_model_sample(store._transactions_store.closed_trades_df(), "main_pipeline")
        return s, row, mo._model_paper_closed_count(), len(kelly)

    def test_unmatched_close_is_excluded_everywhere_then_counts_once_resolved(self):
        store = self._unmatched_oversell()
        s, row, probe, kelly = self._counts(store)
        assert (s["closed_pipeline_trades"], row["n_closed"], probe, kelly) == (2, 2, 2, 2)

        res = store.apply_split("X", EX, 1, 10)
        note = res["applied"][0]["note"]
        assert "closed_trades_unmatched=1" in note and "unverified_closes_excluded=1" in note
        x_id = next(t["trade_id"] for t in store.get_full_closed_trades(limit=10) if t["symbol"] == "X")
        [marker] = store.unverified_closes()
        assert marker["trade_id"] == x_id and "oversell" in marker["reason"]

        s, row, probe, kelly = self._counts(store)
        assert (s["closed_pipeline_trades"], row["n_closed"], probe, kelly) == (1, 1, 1, 1)
        [ex] = s["excluded_pipeline_trades"]
        assert ex["trade_id"] == x_id and ex["reason"].startswith("unverified close: late split X")
        assert row["excluded"] == 1 and s["exclusions_unreadable"] is False
        # The close itself is untouched (nothing corrected) and still flagged for review.
        assert self._close_row(store)["qty"] == pytest.approx(100.0)
        assert any("closed_trades_unmatched" in (a.get("reason") or "")
                   for a in store.corporate_action_attention())

        with pytest.raises(ValueError):
            store.resolve_unverified_close(x_id, "  ")
        assert store.resolve_unverified_close(x_id, "operator checked the broker statement")
        assert store.resolve_unverified_close(x_id, "again") is False
        s, row, probe, kelly = self._counts(store)
        assert (s["closed_pipeline_trades"], row["n_closed"], probe, kelly) == (2, 2, 2, 2)
        [kept] = store.unverified_closes(include_resolved=True)
        assert kept["resolution"] == "operator checked the broker statement"

    def test_unreadable_markers_fail_closed_for_sizing_and_are_disclosed_in_reports(self):
        import main_orchestrator as mo
        from execution.model_trade_policy import UNVERIFIED_MARKERS_UNREADABLE, UnverifiedMarkersUnreadable
        from pilots.paper_outcomes import compute_paper_outcomes
        from scripts.feature_freeze_status import summarize
        from sizing.kelly import _per_strategy_model_sample

        store = self._unmatched_oversell()
        store.apply_split("X", EX, 1, 10)
        with store.engine.begin() as c:   # a table that exists but cannot be read as markers
            c.execute(text("DROP TABLE paper_trade_exclusions"))
            c.execute(text("CREATE TABLE paper_trade_exclusions (x INTEGER)"))
        s = summarize(store.get_full_closed_trades(limit=100), [])
        assert s["exclusions_unreadable"] is True and s["closed_pipeline_trades"] == 2
        url = store.engine.url.render_as_string(hide_password=False)
        assert compute_paper_outcomes(db_url=url, include_kelly_pace=False)["exclusions_unreadable"] is True
        with pytest.raises(UnverifiedMarkersUnreadable):
            mo._model_paper_closed_count()
        df = store._transactions_store.closed_trades_df()
        assert set(df["unverified_reason"]) == {UNVERIFIED_MARKERS_UNREADABLE}
        assert len(_per_strategy_model_sample(df, "main_pipeline")) == 0

    def test_no_marker_table_reads_as_no_markers(self):
        import main_orchestrator as mo

        store = self._unmatched_oversell()
        store.apply_split("X", EX, 1, 10)
        with store.engine.begin() as c:
            c.execute(text("DROP TABLE paper_trade_exclusions"))
        assert "unverified_reason" not in store._transactions_store.closed_trades_df().columns
        assert mo._model_paper_closed_count() == 2
        assert not any("unverified_markers_unreadable" in t for t in store.get_full_closed_trades(limit=10))


class TestLabLedgerCorporateActions:
    """2026-11-26 (operator): the paper-lab ledger gets the same splits and
    dividends as the main ledger (lab_README.md phase 2 prerequisite, before
    the lab trades from 2027-01-04)."""

    def _ctx(self):
        return TestPipelineStep()._ctx()

    def _record_ledgers(self, monkeypatch, fail_on=None):
        from execution.paper_corporate_actions import CorporateActionsReport

        seen = []

        def fake(store, *, may_persist):
            seen.append(store.ledger)
            if store.ledger == fail_on:
                raise RuntimeError(f"{fail_on} db locked")
            return CorporateActionsReport(ran=True, session_date="2026-03-02")

        monkeypatch.setattr("execution.paper_corporate_actions.run_paper_corporate_actions", fake)
        return seen

    def test_runs_on_the_lab_ledger_once_it_exists(self, monkeypatch):
        import asyncio

        import execution.paper_lab_ledger as pll
        from pipeline.production_steps import PaperCorporateActionsStep

        assert pll.ensure_lab_ledger()  # conftest: a private temp lab DB
        seen = self._record_ledgers(monkeypatch)
        ctx = self._ctx()
        asyncio.run(PaperCorporateActionsStep().run(ctx))
        assert seen == ["main", "lab"]
        assert ctx.context_extras["paper_corporate_actions_lab"]["ran"] is True
        assert ctx.context_extras["paper_corporate_actions"]["ran"] is True

    def test_never_creates_the_lab_ledger(self, monkeypatch):
        import asyncio

        import execution.paper_lab_ledger as pll
        from db_config import sqlite_file_path
        from pipeline.production_steps import PaperCorporateActionsStep

        url, _ = pll.lab_ledger_url()
        path = sqlite_file_path(url)
        assert path is not None and not os.path.exists(path)
        seen = self._record_ledgers(monkeypatch)
        ctx = self._ctx()
        asyncio.run(PaperCorporateActionsStep().run(ctx))
        assert seen == ["main"] and not os.path.exists(path)
        assert "paper_corporate_actions_lab" not in ctx.context_extras

    @pytest.mark.parametrize("fail_on,kept", [("main", "paper_corporate_actions_lab"),
                                              ("lab", "paper_corporate_actions")])
    def test_one_ledger_failing_never_skips_the_other(self, monkeypatch, fail_on, kept):
        import asyncio

        import execution.paper_lab_ledger as pll
        from pipeline.production_steps import PaperCorporateActionsStep

        assert pll.ensure_lab_ledger()
        seen = self._record_ledgers(monkeypatch, fail_on=fail_on)
        ctx = self._ctx()
        asyncio.run(PaperCorporateActionsStep().run(ctx))  # logged, never raised
        assert seen == ["main", "lab"]
        assert ctx.context_extras[kept]["ran"] is True

    def test_lab_split_is_applied_to_a_lab_position(self, monkeypatch):
        """End to end on the real lab store (the step's own lab open): a lab
        sleeve holding through a 4-for-1 split has its quantity x4 and its
        basis /4, exactly as the main ledger's would."""
        import asyncio

        import execution.paper_lab_ledger as pll
        from pipeline.production_steps import PaperCorporateActionsStep

        assert pll.ensure_lab_ledger()
        lab = pll.open_lab_store()
        _open(lab, symbol="X", sid="lab/control/a")
        lab.release()
        monkeypatch.setattr("execution.paper_corporate_actions._default_fetch_splits",
                            lambda s: _splits_payload())
        monkeypatch.setattr("execution.paper_corporate_actions._default_fetch_dividends",
                            lambda s: [])
        monkeypatch.setattr("execution.paper_corporate_actions.et_session_date",
                            lambda now=None: EX)
        ctx = self._ctx()
        asyncio.run(PaperCorporateActionsStep().run(ctx))
        rep = ctx.context_extras["paper_corporate_actions_lab"]
        lab = pll.open_lab_store(readonly=True)
        try:
            assert _pos(lab, "X", "lab/control/a") == (pytest.approx(400.0), pytest.approx(25.0)), rep
        finally:
            lab.release()


def test_split_ex_dates_lists_recorded_splits_per_symbol_only():
    """Batch review 16 br013: the lab marks read which splits a ledger recorded."""
    store = _store()
    assert store.split_ex_dates(["X"]) == {}          # nothing recorded yet
    assert store.split_ex_dates([]) == {}
    with session_scope(store.Session) as s:
        s.add(PaperCorporateAction(symbol="X", ex_date="2026-03-02", action_type="split",
                                   numerator=2.0, denominator=1.0, ratio=2.0, applied_at=ENTRY))
        s.add(PaperCorporateAction(symbol="X", ex_date="2025-06-02", action_type="split",
                                   numerator=3.0, denominator=1.0, ratio=3.0, applied_at=ENTRY))
        s.add(PaperCorporateAction(symbol="X", ex_date="2026-02-10", action_type="dividend",
                                   amount_per_share=0.5, applied_at=ENTRY))
        s.add(PaperCorporateAction(symbol="Y", ex_date="2026-01-05", action_type="split",
                                   numerator=1.0, denominator=4.0, ratio=0.25, applied_at=ENTRY))
    assert store.split_ex_dates(["x", "Z"]) == {"X": ["2025-06-02", "2026-03-02"]}
    assert store.split_ex_dates(["X", "Y"]) == {"X": ["2025-06-02", "2026-03-02"], "Y": ["2026-01-05"]}


# ---------------------------------------------------------------------------
# Lab split calendar gate (2026-12-03): the lab ledger skips per-symbol /splits
# calls the day's /splits-calendar makes redundant. Main and sleeves never do.
# ---------------------------------------------------------------------------
class TestSplitCalendarGate:
    """Fixture dates are illustrative. ``WED``/``THU`` are ET sessions on a
    Wednesday/Thursday (weekly phase days 2 and 3); symbols are chosen so
    their phase is not the day under test unless a test says so."""

    WED = datetime(2026, 3, 4, 15, 0, tzinfo=timezone.utc)
    THU = datetime(2026, 3, 5, 15, 0, tzinfo=timezone.utc)
    WED_D = "2026-03-04"
    RECORD_DAY = "2026-03-02"          # a full check inside the 7-day window

    @pytest.fixture(autouse=True)
    def _window(self, monkeypatch):
        monkeypatch.setattr("settings.settings.FUNDAMENTALS_STATIC_TTL_SECONDS", 259_200)
        monkeypatch.setattr("settings.settings.FUNDAMENTALS_STALE_FALLBACK_MAX_DAYS", 4)

    @staticmethod
    def _phase(sym):
        from execution.paper_corporate_actions import _phase_day

        return _phase_day(sym)

    def _sym(self, phase_not_in=(), phase=None, prefix="Q"):
        for i in range(500):
            s = f"{prefix}{i}"
            if phase is not None and self._phase(s) == phase:
                return s
            if phase is None and self._phase(s) not in phase_not_in:
                return s
        raise AssertionError("no symbol")

    @staticmethod
    def _lab_store():
        url = "sqlite:///" + os.path.join(tempfile.mkdtemp(prefix="paper_ca_lab_"), "lab.db")
        store = PaperAccountStore(db_url=url, ledger="lab")
        store.reset_account(100_000.0)
        return store

    def _lab(self, syms, record=True):
        store = self._lab_store()
        for s in syms:
            _open(store, symbol=s, sid="lab/control/a", coid=f"o-{s}")
            if record:
                store.mark_split_full_check(s, self.RECORD_DAY, ENTRY)
        return store

    @staticmethod
    def _cal(rows):
        from data import split_calendar as sc
        from execution.paper_corporate_actions import SplitCalendarView

        return lambda today: SplitCalendarView(sc.window_start(today), rows)

    @staticmethod
    def _row(sym, ex="2026-03-03", ratio=4.0):
        return {"symbol": sym, "date": ex, "ratio": ratio}

    def _run(self, store, *, now=None, rows=(), calendar="known", splits=None, memo_holds=None,
             div_calls=None):
        calls = []

        def fetch(sym):
            calls.append(sym)
            if isinstance(splits, Exception):
                raise splits
            return (splits(sym) if callable(splits) else (splits or []))

        def divs(sym):
            if div_calls is not None:
                div_calls.append(sym)
            return []

        cal = self._cal(list(rows)) if calendar == "known" else (lambda today: None)
        rep = _run_ca(store, now=now or self.WED, fetch_splits=fetch, fetch_dividends=divs,
                      split_calendar=cal, memo_holds_splits=memo_holds)
        return rep, calls

    def _marked(self, store, day=None):
        return store.corporate_action_checked_symbols(day or self.WED_D, "split")

    # 1
    def test_lab_known_calendar_no_row_skips_the_call_and_still_runs_dividends(self):
        a, b = self._sym((2, 5, 6)), self._sym((2, 5, 6), prefix="R")
        store = self._lab([a, b])
        divs: list = []
        rep, calls = self._run(store, div_calls=divs)
        assert calls == [] and self._marked(store) == {a, b}
        assert sorted(rep.split_calendar_skipped) == sorted([a, b])
        assert sorted(divs) == sorted([a, b])               # dividends exactly as today
        assert rep.fetch_failed == {}

    # 2
    @pytest.mark.parametrize("ledger", ["main", "sleeves"])
    def test_main_and_sleeves_ledgers_never_use_the_gate(self, ledger):
        sym = self._sym((2,))
        if ledger == "main":
            store = _store()
            _open(store, symbol=sym)
        else:
            url = "sqlite:///" + os.path.join(tempfile.mkdtemp(prefix="paper_ca_sl_"), "s.db")
            store = PaperAccountStore(db_url=url, ledger="sleeves")
            store.reset_account(100_000.0)
            _open(store, symbol=sym, sid="module/momentum", coid="o-sl")
        store.mark_split_full_check(sym, self.RECORD_DAY, ENTRY)
        rep, calls = self._run(store)
        assert store.ledger == ledger
        assert calls == [sym] and rep.split_calendar_skipped == []

    def test_setting_off_means_per_symbol(self, monkeypatch):
        monkeypatch.setattr("settings.settings.PAPER_CA_SPLIT_CALENDAR_ENABLED", False)
        sym = self._sym((2,))
        store = self._lab([sym])
        _, calls = self._run(store)
        assert calls == [sym]

    # 3
    def test_calendar_row_triggers_one_call_and_applies_once(self):
        sym = self._sym((2, 3, 4))
        store = self._lab([sym])
        row = self._row(sym)
        rep, calls = self._run(store, rows=[row], splits=lambda s: _splits_payload(s, "2026-03-03"))
        assert calls == [sym] and rep.split_calendar_skipped == []
        assert _pos(store, sym, "lab/control/a") == (pytest.approx(400.0), pytest.approx(25.0))
        # a second cycle the same day, and the next day: no call, no re-apply
        _, calls2 = self._run(store, rows=[row], splits=lambda s: _splits_payload(s, "2026-03-03"))
        _, calls3 = self._run(store, now=self.THU, rows=[row],
                              splits=lambda s: _splits_payload(s, "2026-03-03"))
        assert calls2 == [] and calls3 == []
        assert _pos(store, sym, "lab/control/a") == (pytest.approx(400.0), pytest.approx(25.0))

    # 4
    def test_unknown_calendar_checks_every_symbol(self):
        syms = [self._sym((2,)), self._sym((2,), prefix="R")]
        store = self._lab(syms)
        rep, calls = self._run(store, calendar="unknown")
        assert sorted(calls) == sorted(syms) and rep.split_calendar_skipped == []

    # 5
    def test_no_record_or_an_earlier_anchor_checks_per_symbol(self):
        a, b = self._sym((2,)), self._sym((2,), prefix="R")
        store = self._lab([a], record=True)
        _open(store, symbol=b, sid="lab/control/a", coid=f"o-{b}")      # never fully checked
        rep, calls = self._run(store)
        assert calls == [b] and rep.split_calendar_skipped == [a]
        # an anchor earlier than the recorded one
        c = self._sym((2,), prefix="S")
        store2 = self._lab([c], record=False)
        store2.mark_split_full_check(c, self.RECORD_DAY, ENTRY + timedelta(days=5))
        _, calls2 = self._run(store2)
        assert calls2 == [c]

    # 6
    def test_full_check_older_than_the_window_checks_per_symbol(self):
        sym = self._sym((2,))
        store = self._lab([sym], record=False)
        store.mark_split_full_check(sym, "2026-02-24", ENTRY)           # window starts 2026-02-25
        _, calls = self._run(store)
        assert calls == [sym]

    # 7
    def test_weekly_phase_day_checks_per_symbol(self):
        on, off = self._sym(phase=2), self._sym((2,), prefix="R")
        store = self._lab([on, off])
        rep, calls = self._run(store)                                    # Wednesday = phase 2
        assert calls == [on] and rep.split_calendar_skipped == [off]

    # 8
    def test_late_listing_is_applied_once_on_the_phase_day(self):
        sym = self._sym(phase=3)                                         # Thursday
        store = self._lab([sym])
        late = lambda s: _splits_payload(s, "2026-02-22")                # 10 days before WED, never in the calendar
        _, calls = self._run(store, splits=late)                         # Wednesday: calendar path
        assert calls == [] and _pos(store, sym, "lab/control/a")[0] == pytest.approx(100.0)
        store.mark_split_full_check(sym, self.WED_D, ENTRY)
        _, calls = self._run(store, now=self.THU, splits=late)           # phase day: full check
        assert calls == [sym]
        assert _pos(store, sym, "lab/control/a")[0] == pytest.approx(400.0)
        nxt = datetime(2026, 3, 12, 15, 0, tzinfo=timezone.utc)          # next phase day
        _, calls = self._run(store, now=nxt, splits=late)
        assert calls == [sym] and _pos(store, sym, "lab/control/a")[0] == pytest.approx(400.0)

    # 9
    def test_disagreement_applies_nothing_warns_marks_and_triggers_again(self, caplog):
        sym = self._sym((2, 3, 4))
        store = self._lab([sym])
        row = self._row(sym)
        with caplog.at_level("WARNING"):
            rep, calls = self._run(store, rows=[row], splits=[])
        assert calls == [sym] and len(rep.calendar_disagreements) == 1
        assert any("split calendar lists" in r.getMessage() for r in caplog.records)
        assert _pos(store, sym, "lab/control/a")[0] == pytest.approx(100.0)   # never from a calendar row
        assert sym in self._marked(store) and store.split_ex_dates([sym]) == {}
        _, calls2 = self._run(store, now=self.THU, rows=[row], splits=[])
        assert calls2 == [sym]                                           # still unapplied: triggers again

    # br004
    def test_same_disagreement_warns_once_but_is_reported_every_run(self, caplog):
        sym = self._sym((2, 3, 4))
        store = self._lab([sym])
        row = self._row(sym)
        with caplog.at_level("DEBUG"):
            rep1, _ = self._run(store, rows=[row], splits=[])
            rep2, _ = self._run(store, now=self.THU, rows=[row], splits=[])
        warns = [r for r in caplog.records
                 if r.levelname == "WARNING" and "split calendar lists" in r.getMessage()]
        assert len(warns) == 1
        assert len(rep1.calendar_disagreements) == 1 and len(rep2.calendar_disagreements) == 1

    # 10
    def test_dotted_held_symbol_matches_the_dashed_calendar_row(self):
        assert self._phase("BRK.B") != 2
        store = self._lab(["BRK.B"])
        rep, calls = self._run(store, rows=[self._row("BRK-B")],
                               splits=lambda s: _splits_payload(s, "2026-03-03"))
        assert calls == ["BRK.B"] and rep.split_calendar_skipped == []

    # 11
    def test_failed_full_check_writes_no_marker_and_no_record(self):
        sym = self._sym((2,))
        store = self._lab([sym], record=False)
        rep, calls = self._run(store, splits=RuntimeError("fmp down"))
        assert calls == [sym] and f"split:{sym}" in rep.fetch_failed
        assert self._marked(store) == set()
        assert store.split_full_checks([sym]) == {}

    # 12
    def test_memo_already_holding_the_splits_is_used_for_a_free_full_check(self):
        from execution.paper_corporate_actions import FetchMemo

        sym = self._sym((2,))
        store = self._lab([sym])
        memo = FetchMemo(fetch_splits=lambda s: [], fetch_dividends=lambda s: [])
        memo.splits(sym)                                                 # fetched for main this cycle
        rep = _run_ca(store, now=self.WED, fetch_splits=memo.splits, fetch_dividends=memo.dividends,
                      split_calendar=self._cal([]), memo_holds_splits=memo.holds_splits)
        assert memo.calls["split"] == 1                                  # no extra call
        assert rep.split_calendar_skipped == [] and rep.symbols_fetched["split"] == [sym]
        assert store.split_full_checks([sym])[sym][0] == self.WED_D      # and it counts as a full check

    # 13 + ledger identification through the real step
    def test_step_gates_only_the_lab_ledger_and_one_split_call_per_symbol(self, monkeypatch):
        import asyncio

        import execution.paper_lab_ledger as pll
        import execution.paper_sleeves_ledger as psl
        from pipeline.production_steps import PaperCorporateActionsStep

        both = self._sym((2,))
        assert pll.ensure_lab_ledger() and psl.ensure_sleeves_ledger()
        main = PaperAccountStore()
        _open(main, symbol=both)
        lab = pll.open_lab_store()
        _open(lab, symbol=both, sid="lab/control/a", coid="o-lab")
        lab.mark_split_full_check(both, self.RECORD_DAY, ENTRY)
        lab.release()
        sl = psl.open_sleeves_store()
        _open(sl, symbol=both, sid="module/momentum", coid="o-sl")
        sl.release()
        calls = []
        monkeypatch.setattr("execution.paper_corporate_actions._default_fetch_splits",
                            lambda s: calls.append(s) or [])
        monkeypatch.setattr("execution.paper_corporate_actions._default_fetch_dividends", lambda s: [])
        monkeypatch.setattr("execution.paper_corporate_actions.et_session_date",
                            lambda now=None: self.WED_D)
        monkeypatch.setattr("data.split_calendar.day_rows",
                            lambda today, allow_fetch=True: (date(2026, 2, 25), []))
        asyncio.run(PaperCorporateActionsStep().run(TestPipelineStep()._ctx()))
        assert calls == [both]                       # main fetched; sleeves and lab used the memo
        lab = pll.open_lab_store(readonly=True)
        try:
            assert both in lab.corporate_action_checked_symbols(self.WED_D, "split")
        finally:
            lab.release()

    def test_step_passes_the_calendar_to_the_lab_run_only(self, monkeypatch):
        import asyncio

        import execution.paper_lab_ledger as pll
        import execution.paper_sleeves_ledger as psl
        from execution.paper_corporate_actions import CorporateActionsReport
        from pipeline.production_steps import PaperCorporateActionsStep

        assert pll.ensure_lab_ledger() and psl.ensure_sleeves_ledger()
        got = {}

        def fake(store, *, may_persist, fetch_splits=None, fetch_dividends=None,
                 split_calendar=None, memo_holds_splits=None):
            got[store.ledger] = split_calendar is not None and memo_holds_splits is not None
            return CorporateActionsReport(ran=True, session_date="2026-03-04")

        monkeypatch.setattr("execution.paper_corporate_actions.run_paper_corporate_actions", fake)
        asyncio.run(PaperCorporateActionsStep().run(TestPipelineStep()._ctx()))
        assert got == {"main": False, "sleeves": False, "lab": True}

    def test_a_non_lab_store_ignores_a_supplied_calendar(self):
        """Defence in depth: even handed a calendar, the runner gates by the store's own ledger."""
        sym = self._sym((2,))
        store = _store()
        _open(store, symbol=sym)
        store.mark_split_full_check(sym, self.RECORD_DAY, ENTRY)
        _, calls = self._run(store)
        assert calls == [sym]


# ---------------------------------------------------------------------------
# Lab dividend calendar gate (2026-12-04): the lab ledger skips per-symbol
# /dividends calls the day's /dividends-calendar makes redundant. Main and
# sleeves never do, and nothing is ever booked from a calendar row.
# ---------------------------------------------------------------------------
class TestDividendCalendarGate:
    """``WED``/``THU``/``FRI`` are ET sessions on 2026-03-04/05/06 (weekly phase days 2/3/4).
    The calendar window is 8 days (starts 2026-02-24) and a full check is stale before
    ``today - 7`` (2026-02-25 on WED). Symbols are chosen so their phase is not the day under
    test unless a test says so. Splits are fetched per symbol (no split calendar passed)."""

    WED = datetime(2026, 3, 4, 15, 0, tzinfo=timezone.utc)
    THU = datetime(2026, 3, 5, 15, 0, tzinfo=timezone.utc)
    FRI = datetime(2026, 3, 6, 15, 0, tzinfo=timezone.utc)
    MON = datetime(2026, 3, 9, 15, 0, tzinfo=timezone.utc)
    WED_D = "2026-03-04"
    RECORD_DAY = "2026-03-02"          # a full check 2 days old
    LISTED_EX = "2026-03-03"           # after ENTRY, before WED

    @staticmethod
    def _phase(sym):
        from execution.paper_corporate_actions import _phase_day

        return _phase_day(sym)

    def _sym(self, phase_not_in=(), phase=None, prefix="Q"):
        for i in range(500):
            s = f"{prefix}{i}"
            if phase is not None and self._phase(s) == phase:
                return s
            if phase is None and self._phase(s) not in phase_not_in:
                return s
        raise AssertionError("no symbol")

    @staticmethod
    def _lab_store():
        url = "sqlite:///" + os.path.join(tempfile.mkdtemp(prefix="paper_ca_divlab_"), "lab.db")
        store = PaperAccountStore(db_url=url, ledger="lab")
        store.reset_account(100_000.0)
        return store

    def _lab(self, syms, record=True):
        store = self._lab_store()
        for s in syms:
            _open(store, symbol=s, sid="lab/control/a", coid=f"o-{s}")
            if record:
                store.mark_corporate_action_full_check(s, self.RECORD_DAY, ENTRY, "dividend")
        return store

    @staticmethod
    def _cal(rows):
        from data import dividend_calendar as dc
        from execution.paper_corporate_actions import DividendCalendarView

        return lambda today: DividendCalendarView(dc.window_start(today), rows)

    @staticmethod
    def _row(sym, ex="2026-03-03"):
        # the measured /dividends-calendar row shape (2026-12-03); the gate reads symbol and date only
        return {"symbol": sym, "date": ex, "recordDate": ex, "paymentDate": "2026-03-20",
                "declarationDate": "2026-02-10", "adjDividend": 1.0, "dividend": 1.0,
                "yield": 1.2, "frequency": "Quarterly"}

    def _run(self, store, *, now=None, rows=(), calendar="known", divs=None, memo_holds=None,
             splits=None, memo_divs=None, **kw):
        calls = []

        def fetch(sym):
            calls.append(sym)
            if isinstance(divs, Exception):
                raise divs
            return divs(sym) if callable(divs) else (divs if divs is not None else [])

        if calendar == "known":
            from data import dividend_calendar as dc

            # an 8-day window is never empty (an empty answer is unknown, br-22 C1): the
            # default "no listing" calendar carries one unrelated row
            cal = self._cal(dc.parse_rows(list(rows) or [self._row("ZZFILLER", "2026-03-03")]))
        elif calendar == "raises":
            def cal(today):
                raise RuntimeError("calendar view exploded")
        else:
            cal = lambda today: None
        if calendar is None:
            cal = None
        rep = _run_ca(store, now=now or self.WED, fetch_splits=splits or (lambda s: []),
                      fetch_dividends=memo_divs or fetch, dividend_calendar=cal,
                      memo_holds_dividends=memo_holds, **kw)
        return rep, calls

    def _marked(self, store, day=None):
        return store.corporate_action_checked_symbols(day or self.WED_D, "dividend")

    @staticmethod
    def _booked(store, sym, ex="2026-03-03"):
        return store.corporate_action_applied(sym, ex, "dividend")

    @staticmethod
    def _n_actions(store, sym):
        with session_scope(store.Session) as s:
            return s.query(PaperCorporateAction).filter_by(symbol=sym, action_type="dividend").count()

    # T1
    def test_known_calendar_no_row_skips_the_call_and_writes_the_marker(self):
        a, b = self._sym((2, 5, 6)), self._sym((2, 5, 6), prefix="R")
        store = self._lab([a, b])
        rep, calls = self._run(store)
        assert calls == [] and self._marked(store) == {a, b}
        assert sorted(rep.dividend_calendar_skipped) == sorted([a, b])
        assert rep.dividends == [] and rep.fetch_failed == {}
        assert not self._booked(store, a)

    # T2
    @pytest.mark.parametrize("ledger", ["main", "sleeves"])
    def test_main_and_sleeves_ledgers_never_use_the_gate(self, ledger):
        sym = self._sym((2,))
        if ledger == "main":
            store = _store()
            _open(store, symbol=sym)
        else:
            url = "sqlite:///" + os.path.join(tempfile.mkdtemp(prefix="paper_ca_divsl_"), "s.db")
            store = PaperAccountStore(db_url=url, ledger="sleeves")
            store.reset_account(100_000.0)
            _open(store, symbol=sym, sid="module/momentum", coid="o-sl")
        store.mark_corporate_action_full_check(sym, self.RECORD_DAY, ENTRY, "dividend")
        rep, calls = self._run(store)
        assert store.ledger == ledger
        assert calls == [sym] and rep.dividend_calendar_skipped == []

    # T3
    def test_setting_off_means_per_symbol(self, monkeypatch):
        monkeypatch.setattr("settings.settings.PAPER_CA_DIVIDEND_CALENDAR_ENABLED", False)
        sym = self._sym((2,))
        store = self._lab([sym])
        rep, calls = self._run(store)
        assert calls == [sym] and rep.dividend_calendar_skipped == []

    def test_no_provider_means_per_symbol(self):
        sym = self._sym((2,))
        store = self._lab([sym])
        _, calls = self._run(store, calendar=None)
        assert calls == [sym]

    # T4
    @pytest.mark.parametrize("calendar", ["unknown", "raises"])
    def test_unknown_calendar_checks_every_symbol_like_a_no_calendar_run(self, calendar):
        syms = [self._sym((2,)), self._sym((2,), prefix="R")]
        store = self._lab(syms)
        rep, calls = self._run(store, calendar=calendar)
        assert sorted(calls) == sorted(syms) and rep.dividend_calendar_skipped == []
        base_store = self._lab(syms)
        base, base_calls = self._run(base_store, calendar=None)
        assert sorted(base_calls) == sorted(calls)
        a, b = rep.to_dict(), base.to_dict()
        for k in ("symbols_fetched", "fetch_failed", "dividends", "payments",
                  "dividend_calendar_skipped", "dividend_calendar_disagreements"):
            assert a[k] == b[k], k

    # T5
    def test_no_record_is_a_full_check_and_writes_the_record(self):
        sym = self._sym((2,))
        store = self._lab([sym], record=False)
        rep, calls = self._run(store)
        assert calls == [sym] and rep.dividend_calendar_skipped == []
        assert store.corporate_action_full_checks([sym], "dividend") == {sym: (self.WED_D, ENTRY)}
        # the split records are a separate key: untouched by the dividend check
        assert store.split_full_checks([sym]) == {}

    # T6
    def test_an_earlier_anchor_than_the_recorded_one_is_a_full_check(self):
        sym = self._sym((2,))
        store = self._lab([sym], record=False)
        store.mark_corporate_action_full_check(sym, self.RECORD_DAY, ENTRY + timedelta(days=5), "dividend")
        _, calls = self._run(store)
        assert calls == [sym]

    # T7
    @pytest.mark.parametrize("record_day,full", [
        ("2026-02-25", False),     # exactly 7 days old: still trusted
        ("2026-02-24", True),      # 8 days old: stale, also the window's first day
        ("2026-02-10", True),      # long before the window
        ("2026-03-05", True),      # dated after today
        ("not-a-date", True),
    ])
    def test_stale_or_odd_record_dates(self, record_day, full):
        sym = self._sym((2,))
        store = self._lab([sym], record=False)
        store.mark_corporate_action_full_check(sym, record_day, ENTRY, "dividend")
        rep, calls = self._run(store)
        assert (calls == [sym]) is full
        assert (rep.dividend_calendar_skipped == [sym]) is (not full)

    # T8
    def test_weekly_phase_day_is_a_full_check(self):
        on, off = self._sym(phase=2), self._sym((2,), prefix="R")
        store = self._lab([on, off])
        rep, calls = self._run(store)                                    # Wednesday = phase 2
        assert calls == [on] and rep.dividend_calendar_skipped == [off]

    # T9
    def test_a_listed_unbooked_ex_date_triggers_one_call_and_books_once(self):
        sym = self._sym((2, 3, 4))
        store = self._lab([sym])
        pay = lambda s: _divs_payload(s, self.LISTED_EX, 1.0, "2026-03-20")
        rep, calls = self._run(store, rows=[self._row(sym)], divs=pay)
        assert calls == [sym] and rep.dividend_calendar_skipped == []
        assert self._booked(store, sym) and self._n_actions(store, sym) == 1
        # a second cycle the same day: marker present, no call
        _, calls2 = self._run(store, rows=[self._row(sym)], divs=pay)
        # the next day the row is still in the window but booked: calendar path
        rep3, calls3 = self._run(store, now=self.THU, rows=[self._row(sym)], divs=pay)
        assert calls2 == [] and calls3 == [] and rep3.dividend_calendar_skipped == [sym]
        assert self._n_actions(store, sym) == 1

    # T10
    def test_rows_before_the_anchor_or_after_today_do_not_trigger(self):
        sym = self._sym((2,))
        store = self._lab([sym])
        rows = [self._row(sym, "2026-01-05"), self._row(sym, "2026-01-02"), self._row(sym, "2026-03-05")]
        rep, calls = self._run(store, rows=rows)
        assert calls == [] and rep.dividend_calendar_skipped == [sym]

    def test_the_calendar_amount_is_never_read(self):
        """A zero or blank amount on a calendar row is not evidence of no dividend."""
        sym = self._sym((2, 3, 4))
        store = self._lab([sym])
        row = self._row(sym)
        row["dividend"], row["adjDividend"] = 0, None
        _, calls = self._run(store, rows=[row])
        assert calls == [sym]

    # T11
    def test_a_dividend_the_calendar_misses_is_booked_once_on_the_phase_day_and_paid(self):
        sym = self._sym(phase=3)                                         # Thursday
        store = self._lab([sym])
        cash = store.get_account().cash
        late = lambda s: _divs_payload(s, self.LISTED_EX, 1.0, "2026-03-04")   # never in the calendar
        rep, calls = self._run(store, divs=late)                         # Wednesday: calendar path
        assert calls == [] and not self._booked(store, sym) and rep.dividend_calendar_skipped == [sym]
        rep2, calls2 = self._run(store, now=self.THU, divs=late)         # phase day: full check
        assert calls2 == [sym] and self._booked(store, sym)
        assert [p["amount"] for p in rep2.payments] == [pytest.approx(100.0)]   # past pay date: same cycle
        assert store.get_account().cash == pytest.approx(cash + 100.0)
        nxt = datetime(2026, 3, 12, 15, 0, tzinfo=timezone.utc)          # next phase day
        rep3, calls3 = self._run(store, now=nxt, divs=late)
        assert calls3 == [sym] and self._n_actions(store, sym) == 1 and rep3.payments == []

    # T12
    def test_payments_never_depend_on_a_fetch(self):
        sym = self._sym(phase=1)                                         # Tuesday: no test day below
        store = self._lab([sym])
        cash = store.get_account().cash
        pay = lambda s: _divs_payload(s, self.LISTED_EX, 1.0, "2026-03-06")
        rep1, calls1 = self._run(store, rows=[self._row(sym)], divs=pay)          # WED: trigger, books
        assert calls1 == [sym] and rep1.payments == []
        rep2, calls2 = self._run(store, now=self.THU, rows=[self._row(sym)], divs=pay)
        assert calls2 == [] and rep2.payments == []
        rep3, calls3 = self._run(store, now=self.FRI, rows=[self._row(sym)], divs=pay)
        assert calls3 == [] and rep3.dividend_calendar_skipped == [sym]           # calendar path ...
        assert [p["amount"] for p in rep3.payments] == [pytest.approx(100.0)]     # ... and it is paid
        assert store.get_account().cash == pytest.approx(cash + 100.0)
        assert _effects(store)[0][1] == "paid"
        rep4, calls4 = self._run(store, now=self.MON, rows=[self._row(sym)], divs=pay)
        assert calls4 == [] and rep4.payments == []
        assert store.get_account().cash == pytest.approx(cash + 100.0)

    def test_payments_still_run_on_the_no_open_positions_path(self):
        sym = self._sym((2,))
        store = self._lab([sym])
        cash = store.get_account().cash
        store.accrue_dividend(sym, self.LISTED_EX, 1.0, "2026-03-04", source="fmp")
        with session_scope(store.Session) as s:
            s.query(PaperPosition).delete()
        rep, calls = self._run(store, divs=lambda s: [])
        assert rep.reason == "no_open_stock_positions" and calls == []
        assert [p["amount"] for p in rep.payments] == [pytest.approx(100.0)]
        assert store.get_account().cash == pytest.approx(cash + 100.0)

    # T13
    def test_disagreement_books_nothing_warns_once_marks_and_triggers_again(self, caplog):
        sym = self._sym((2, 3, 4))
        store = self._lab([sym])
        row = self._row(sym)
        with caplog.at_level("DEBUG"):
            rep, calls = self._run(store, rows=[row], divs=[])
            first_record = store.corporate_action_full_checks([sym], "dividend")[sym][0]
            rep2, calls2 = self._run(store, now=self.THU, rows=[row], divs=[])
        assert first_record == self.WED_D
        assert calls == [sym] and len(rep.dividend_calendar_disagreements) == 1
        assert rep.dividend_calendar_disagreements == [f"{sym} {self.LISTED_EX}"]
        warns = [r for r in caplog.records
                 if r.levelname == "WARNING" and "dividend calendar lists" in r.getMessage()]
        assert len(warns) == 1                                           # DEBUG the second time
        assert not self._booked(store, sym) and rep.dividends == []      # never from a calendar row
        assert sym in self._marked(store)
        assert calls2 == [sym] and len(rep2.dividend_calendar_disagreements) == 1   # triggers again

    # T14
    def test_dotted_held_symbol_matches_the_dashed_calendar_row(self):
        assert self._phase("BRK.B") != 2
        store = self._lab(["BRK.B"])
        rep, calls = self._run(store, rows=[self._row("BRK-B")],
                               divs=lambda s: _divs_payload(s, self.LISTED_EX))
        assert calls == ["BRK.B"] and rep.dividend_calendar_skipped == []

    # T15
    def test_an_unreadable_date_row_triggers_that_symbol_only(self):
        a, b = self._sym((2,)), self._sym((2,), prefix="R")
        store = self._lab([a, b])
        bad = self._row(a)
        bad["date"] = "soon"
        rep, calls = self._run(store, rows=[bad, {"date": "2026-03-03", "dividend": 1.0}])
        assert calls == [a] and rep.dividend_calendar_skipped == [b]
        assert rep.dividend_calendar_disagreements == []                  # no date to compare

    # T16
    @pytest.mark.parametrize("failure", [RuntimeError("fmp down"), "not a list"])
    def test_a_failed_full_fetch_writes_no_marker_or_record_and_retries(self, failure):
        sym = self._sym((2,))
        store = self._lab([sym], record=False)
        div_fn = failure if isinstance(failure, Exception) else (lambda s: failure)
        rep, calls = self._run(store, divs=div_fn)
        assert calls == [sym] and f"dividend:{sym}" in rep.fetch_failed
        assert self._marked(store) == set()
        assert store.corporate_action_full_checks([sym], "dividend") == {}
        _, calls2 = self._run(store, divs=lambda s: [])                  # next cycle: a full call again
        assert calls2 == [sym]

    # T17
    def test_a_memo_already_holding_the_dividends_is_a_free_full_check(self):
        from execution.paper_corporate_actions import FetchMemo

        sym = self._sym((2,))
        store = self._lab([sym])
        memo = FetchMemo(fetch_splits=lambda s: [], fetch_dividends=lambda s: [])
        memo.dividends(sym)                                              # fetched for main this cycle
        rep, _ = self._run(store, memo_divs=memo.dividends, memo_holds=memo.holds_dividends)
        assert memo.calls["dividend"] == 1                               # no extra call
        assert rep.dividend_calendar_skipped == [] and rep.symbols_fetched["dividend"] == [sym]
        assert store.corporate_action_full_checks([sym], "dividend")[sym][0] == self.WED_D

    def test_a_narrower_memo_payload_does_not_count_as_held(self):
        from execution.paper_corporate_actions import FetchMemo

        def narrow(sym, limit=None):
            return [{"symbol": sym, "date": f"2026-02-{10 + i:02d}", "dividend": 1.0}
                    for i in range(limit or 0)]
        narrow.supports_limit = True
        sym = self._sym((2,))
        store = self._lab([sym])
        memo = FetchMemo(fetch_splits=lambda s: [], fetch_dividends=narrow)
        memo.dividends(sym, limit=2)
        assert memo.holds_dividends(sym, 2) is True
        assert memo.holds_dividends(sym, 6) is False and memo.holds_dividends("OTHER", 1) is False
        rep, _ = self._run(store, memo_divs=memo.dividends, memo_holds=memo.holds_dividends)
        assert rep.dividend_calendar_skipped == [sym] and memo.calls["dividend"] == 1

    def test_a_memoised_full_history_failure_counts_as_held(self):
        from execution.paper_corporate_actions import FetchMemo

        def boom(sym):
            raise RuntimeError("down")
        memo = FetchMemo(fetch_splits=lambda s: [], fetch_dividends=boom)
        with pytest.raises(RuntimeError):
            memo.dividends("Z")
        assert memo.holds_dividends("z", 99) is True

    # T18
    def test_a_failed_split_fetch_holds_back_dividends_and_is_not_counted_as_skipped(self):
        sym = self._sym((2,))
        store = self._lab([sym])

        def bad_splits(s):
            raise RuntimeError("splits down")
        rep, calls = self._run(store, splits=bad_splits)
        assert calls == [] and f"split:{sym}" in rep.fetch_failed
        assert rep.dividend_calendar_skipped == [] and self._marked(store) == set()

    # T20
    def test_unreadable_full_check_records_make_every_symbol_a_full_check(self, monkeypatch):
        syms = [self._sym((2,)), self._sym((2,), prefix="R")]
        store = self._lab(syms)
        monkeypatch.setattr(store, "corporate_action_full_checks", lambda *a, **k: {})
        rep, calls = self._run(store)
        assert sorted(calls) == sorted(syms) and rep.dividend_calendar_skipped == []

    # step level
    def test_step_passes_the_dividend_calendar_to_the_lab_run_only(self, monkeypatch):
        import asyncio

        import execution.paper_lab_ledger as pll
        import execution.paper_sleeves_ledger as psl
        from execution.paper_corporate_actions import CorporateActionsReport
        from pipeline.production_steps import PaperCorporateActionsStep

        assert pll.ensure_lab_ledger() and psl.ensure_sleeves_ledger()
        got = {}

        def fake(store, *, may_persist, fetch_splits=None, fetch_dividends=None,
                 split_calendar=None, memo_holds_splits=None,
                 dividend_calendar=None, memo_holds_dividends=None):
            got[store.ledger] = (dividend_calendar is not None) and (memo_holds_dividends is not None)
            return CorporateActionsReport(ran=True, session_date="2026-03-04")

        monkeypatch.setattr("execution.paper_corporate_actions.run_paper_corporate_actions", fake)
        asyncio.run(PaperCorporateActionsStep().run(TestPipelineStep()._ctx()))
        assert got == {"main": False, "sleeves": False, "lab": True}

    def test_step_three_ledgers_one_memo_one_calendar_fetch_and_no_extra_dividend_calls(self, monkeypatch):
        import asyncio

        import execution.paper_lab_ledger as pll
        import execution.paper_sleeves_ledger as psl
        from pipeline.production_steps import PaperCorporateActionsStep

        both, solo = self._sym((2,)), self._sym((2,), prefix="R")
        assert pll.ensure_lab_ledger() and psl.ensure_sleeves_ledger()
        main = PaperAccountStore()
        _open(main, symbol=both)
        lab = pll.open_lab_store()
        _open(lab, symbol=both, sid="lab/control/a", coid="o-lab")
        _open(lab, symbol=solo, sid="lab/control/a", coid="o-lab-solo")
        for s in (both, solo):
            lab.mark_corporate_action_full_check(s, self.RECORD_DAY, ENTRY, "dividend")
        lab.release()
        sl = psl.open_sleeves_store()
        _open(sl, symbol=both, sid="module/momentum", coid="o-sl")
        sl.release()
        div_calls, cal_calls = [], []
        monkeypatch.setattr("execution.paper_corporate_actions._default_fetch_splits", lambda s: [])
        monkeypatch.setattr("execution.paper_corporate_actions._default_fetch_dividends",
                            lambda s: div_calls.append(s) or [])
        monkeypatch.setattr("execution.paper_corporate_actions.et_session_date",
                            lambda now=None: self.WED_D)
        monkeypatch.setattr("data.dividend_calendar.day_rows",
                            lambda today, allow_fetch=True: cal_calls.append(today) or (date(2026, 2, 24), []))
        asyncio.run(PaperCorporateActionsStep().run(TestPipelineStep()._ctx()))
        assert div_calls == [both]                   # main fetched; sleeves and lab reuse the memo; solo skipped
        assert len(cal_calls) == 1                   # the lab run asked once (memoised per cycle)
        lab = pll.open_lab_store(readonly=True)
        try:
            assert {both, solo} <= lab.corporate_action_checked_symbols(self.WED_D, "dividend")
        finally:
            lab.release()

    def test_a_page_that_does_not_reach_the_anchor_is_widened_and_logged_at_info(self, caplog):
        from execution.paper_corporate_actions import _dividends_rows_needed

        store = _store()
        _open(store, symbol="ITUB")
        n = _dividends_rows_needed(ENTRY, "2026-03-04")

        def fetch(sym, limit=None):
            if limit is not None and limit <= n:
                return [{"symbol": sym, "date": f"2026-03-{3 - i % 3:02d}", "dividend": 0.1}
                        for i in range(limit)][:limit]
            return _divs_payload(sym, "2026-02-01", 1.0)
        fetch.supports_limit = True
        calls = []

        def counting(sym, limit=None):
            calls.append(limit)
            return fetch(sym, limit)
        counting.supports_limit = True
        with caplog.at_level("INFO"):
            _run_ca(store, now=self.WED, fetch_splits=lambda s: [], fetch_dividends=counting)
        assert calls[0] == n and len(calls) >= 2
        assert any("did not reach the anchor" in r.getMessage() and r.levelname == "INFO"
                   for r in caplog.records)


class _RecordingTelemetry:
    """Stand-in for ``main_orchestrator.telemetry``: records each rendered line as (level, text)."""

    def __init__(self, raise_on=None):
        self.lines = []
        self._raise_on = raise_on

    def _rec(self, level, msg, *args):
        text = msg % args if args else msg
        if self._raise_on is not None and self._raise_on in text:
            raise RuntimeError("telemetry sink down")
        self.lines.append((level, text))

    def info(self, msg, *args, **kw):
        self._rec("info", msg, *args)

    def warning(self, msg, *args, **kw):
        self._rec("warning", msg, *args)

    def error(self, msg, *args, **kw):
        self._rec("error", msg, *args)


class TestCalendarGateTelemetryLines:
    """The lab split gate's savings are logged beside the dividend gate's, so a day's /splits
    saving reads from the cycle log instead of the FMP byte ledger (2026-12-07)."""

    SPLIT = "{} split call(s) skipped by the calendar, {} calendar row(s) /splits did not list."
    DIV = "{} dividend call(s) skipped by the calendar, {} calendar row(s) /dividends did not list."

    @staticmethod
    def _report(**kw):
        from execution.paper_corporate_actions import CorporateActionsReport

        return CorporateActionsReport(ran=True, session_date="2026-12-07", **kw)

    @staticmethod
    def _log(report, which, monkeypatch, raise_on=None):
        import pipeline.production_steps as ps

        tel = _RecordingTelemetry(raise_on=raise_on)
        monkeypatch.setattr(ps, "telemetry", tel)
        ps.PaperCorporateActionsStep._log(report, which)
        return [text for _lvl, text in tel.lines]

    def test_split_line_has_the_right_counts_and_sits_next_to_the_dividend_line(self, monkeypatch):
        rep = self._report(
            split_calendar_skipped=["AAA", "BBB", "CCC"],
            calendar_disagreements=["AAA 2026-12-04 (calendar ratio 2)"],
            dividend_calendar_skipped=["AAA", "BBB"],
            dividend_calendar_disagreements=[])
        out = self._log(rep, "lab ledger", monkeypatch)
        want_split = f"Paper corporate actions, lab ledger (2026-12-07): {self.SPLIT.format(3, 1)}"
        want_div = f"Paper corporate actions, lab ledger (2026-12-07): {self.DIV.format(2, 0)}"
        assert out == [want_split, want_div]          # one of each, split first, adjacent

    def test_split_line_alone_when_only_the_split_gate_saved_calls(self, monkeypatch):
        out = self._log(self._report(split_calendar_skipped=["AAA"]), "lab ledger", monkeypatch)
        assert out == [f"Paper corporate actions, lab ledger (2026-12-07): {self.SPLIT.format(1, 0)}"]

    def test_a_disagreement_with_nothing_skipped_still_logs_its_line(self, monkeypatch):
        rep = self._report(calendar_disagreements=["AAA 2026-12-04 (calendar ratio 2)"])
        out = self._log(rep, "lab ledger", monkeypatch)
        assert out == [f"Paper corporate actions, lab ledger (2026-12-07): {self.SPLIT.format(0, 1)}"]

    def test_no_split_line_when_the_gate_did_nothing(self, monkeypatch):
        assert self._log(self._report(), "main ledger", monkeypatch) == []

    def test_a_report_without_the_split_attributes_logs_no_split_line(self, monkeypatch):
        """getattr with a default, as the dividend line does: an older/stand-in report never breaks it."""
        from types import SimpleNamespace

        rep = SimpleNamespace(splits=[], dividends=[], payments=[], fetch_failed={}, new_attention=[],
                              attention=[], session_date="2026-12-07",
                              dividend_calendar_skipped=["AAA"], dividend_calendar_disagreements=[])
        out = self._log(rep, "lab ledger", monkeypatch)
        assert out == [f"Paper corporate actions, lab ledger (2026-12-07): {self.DIV.format(1, 0)}"]

    @pytest.mark.parametrize("bad", [5, object(), 3.5])
    def test_an_unreadable_split_value_never_raises(self, monkeypatch, bad):
        rep = self._report(dividend_calendar_skipped=["AAA"])
        rep.split_calendar_skipped = bad              # len() of this raises TypeError
        out = self._log(rep, "lab ledger", monkeypatch)
        assert out == [f"Paper corporate actions, lab ledger (2026-12-07): {self.DIV.format(1, 0)}"]

    def test_a_failing_telemetry_sink_never_raises_from_the_split_line(self, monkeypatch):
        rep = self._report(split_calendar_skipped=["AAA"])
        assert self._log(rep, "lab ledger", monkeypatch, raise_on="/splits did not list") == []

    def test_step_logs_the_split_line_for_the_lab_ledger_only(self, monkeypatch):
        import asyncio

        import execution.paper_lab_ledger as pll
        import execution.paper_sleeves_ledger as psl
        import pipeline.production_steps as ps

        assert pll.ensure_lab_ledger() and psl.ensure_sleeves_ledger()

        def fake(store, *, may_persist, fetch_splits=None, fetch_dividends=None,
                 split_calendar=None, memo_holds_splits=None,
                 dividend_calendar=None, memo_holds_dividends=None):
            if store.ledger == "lab":                 # only the lab run has a gate to report
                return self._report(split_calendar_skipped=["AAA", "BBB"],
                                    calendar_disagreements=["AAA 2026-12-04 (calendar ratio 2)"],
                                    dividend_calendar_skipped=["AAA"])
            return self._report()

        tel = _RecordingTelemetry()
        monkeypatch.setattr(ps, "telemetry", tel)
        monkeypatch.setattr("execution.paper_corporate_actions.run_paper_corporate_actions", fake)
        asyncio.run(ps.PaperCorporateActionsStep().run(TestPipelineStep()._ctx()))
        splits = [t for _l, t in tel.lines if "split call(s) skipped" in t]
        assert splits == [f"Paper corporate actions, lab ledger (2026-12-07): {self.SPLIT.format(2, 1)}"]
        assert len([t for _l, t in tel.lines if "dividend call(s) skipped" in t]) == 1
