"""Tests for execution/agentic_review.py — Agent 5 (Reviewer) and the burn-in scorecard.

Fully offline. MCP payloads are hand-built in the shapes Robinhood documents
(`get_equity_orders` rows carry `symbol`, `state`, `average_price`,
`cumulative_quantity`, `placed_agent`, `agent_initiated`).
"""

from __future__ import annotations

import io
import json
import plistlib
import subprocess
from datetime import date, datetime, timezone
from pathlib import Path
from unittest import mock

import pytest

from execution import agentic_cycle as ac
from execution import agentic_review as ar
from execution import receipts_store as rs

REPO = Path(__file__).resolve().parent.parent
DAY = date(2026, 11, 20)
NOW = datetime(2026, 11, 20, 21, 40, tzinfo=timezone.utc)
FILL_TS = "2026-11-10T15:20:00+00:00"


def order(sym="T", side="buy", state="filled", qty="7", price="21.30", ts=FILL_TS, **over):
    o = {"id": f"o-{sym}-{side}", "symbol": sym, "side": side, "state": state,
         "cumulative_quantity": qty, "average_price": price, "last_transaction_at": ts,
         "created_at": ts, "placed_agent": "user", "agent_initiated": True}
    o.update(over)
    return o


def orders_payload(*rows):
    return {"data": {"orders": list(rows)}}


def quotes_payload(**last):
    return {"data": {"results": [{"quote": {"symbol": s, "last_trade_price": str(p), "state": "active",
                                            "has_traded": True}} for s, p in last.items()]}}


def make_run(tmp, run_id, mode="review", status="completed", verdicts=(), failed_stage=None,
             valid_ids=(), theses=None):
    d = tmp / "agentic" / run_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "cycle.json").write_text(json.dumps({
        "run_id": run_id, "mode": mode, "status": status, "failed_stage": failed_stage,
        "valid_thesis_ids": list(valid_ids)}))
    (d / "preflight.json").write_text(json.dumps({"run_blockers": [], "verdicts": list(verdicts)}))
    if theses is not None:
        (d / "theses.json").write_text(json.dumps({"theses": theses}))


def place(tmp, sym="T", side="buy", qty=7, coid="c-T", run_id="20261110T150000Z", aid="a-T",
          ref="ref-1", ts=FILL_TS):
    rs.append_placed({"symbol": sym, "side": side, "qty": qty, "client_order_id": coid,
                      "run_id": run_id, "approval_id": aid, "ref_id": ref, "ts": ts}, output_dir=tmp)


PASS_T = {"client_order_id": "c-T", "symbol": "T", "side": "buy", "passed": True, "qty": 7, "reasons": []}


def save_inputs(tmp, orders=None, quotes=None, approvals_on=True):
    ar.save_input("orders", orders if orders is not None else orders_payload(), day=DAY, output_dir=tmp)
    if quotes is not None:
        ar.save_input("quotes", quotes, day=DAY, output_dir=tmp)
    if approvals_on is not None:
        # The real shape, captured from the live account on 2026-11-10.
        ar.save_input("approval_setting", {"data": {"setting": {
                          "account_number": "619354848", "human_must_approve_trades": approvals_on,
                          "updated_at": "2026-10-13T14:55:38Z"}}},
                      day=DAY, output_dir=tmp)


# ---------------------------------------------------------------------------
# orders → fills
# ---------------------------------------------------------------------------

class TestFills:
    def test_filled_rows_become_fills(self):
        # A cancelled order that filled nothing is not a fill; neither is a queued one.
        fills, unresolved = ar.fills_from_mcp([order(), order("F", state="cancelled", qty="0"),
                                               order("G", state="queued")])
        assert unresolved == 0 and len(fills) == 1
        f = fills[0]
        assert (f.symbol, f.side, f.quantity, f.price) == ("T", "buy", 7.0, 21.30)

    @pytest.mark.parametrize("state", ["cancelled", "canceled", "partially_filled"])
    def test_partial_fill_counts_its_filled_shares(self, state):
        """K4: shares that traded before a cancel (or while still working) are a fill."""
        fills, unresolved = ar.fills_from_mcp([order("F", state=state, qty="3", price="10.50")])
        assert unresolved == 0 and len(fills) == 1
        assert (fills[0].symbol, fills[0].quantity, fills[0].price) == ("F", 3.0, 10.50)

    def test_partial_fill_without_average_price_is_skipped_not_priced_from_limit(self):
        row = order("F", state="cancelled", qty="3", price=None)
        row["price"] = "10.00"   # the limit price: not an execution price
        fills, _ = ar.fills_from_mcp([row])
        assert fills == []

    def test_partial_fill_without_symbol_counted_not_guessed(self):
        fills, unresolved = ar.fills_from_mcp([order(symbol=None, state="cancelled", qty="2"),
                                               order(symbol=None, state="cancelled", qty="0")])
        assert fills == [] and unresolved == 1

    def test_partial_fill_reconciles_against_the_ledger(self, tmp_path):
        """A 7-share intent cancelled after 3 shares: the 3 reach reconcile, not 'no fill'."""
        make_run(tmp_path, "20261110T150000Z", mode="live", verdicts=[PASS_T])
        place(tmp_path, qty=None)
        rs.append_approval_event({"approval_id": "a-T", "state": "approved"}, output_dir=tmp_path)
        save_inputs(tmp_path, orders_payload(order(state="cancelled", qty="3")), quotes_payload(T=22.0))
        res = ar.run_review(day=DAY, output_dir=tmp_path, now=NOW, max_notional=200)
        assert res.review["orders"]["fills"] == 1
        assert res.review["outcomes"][0]["status"] != "no_fill_found"
        assert res.review["outcomes"][0]["entry_price"] == 21.30

    def test_filled_row_without_symbol_counted_not_guessed(self):
        fills, unresolved = ar.fills_from_mcp([order(symbol=None)])
        assert fills == [] and unresolved == 1

    @pytest.mark.parametrize("state", ["ORDER_STATE_PARTIALLY_FILLED", "ORDER_STATE_CANCELLED", "Cancelled"])
    def test_prefixed_partial_fill_state_is_recognised(self, state):
        row = order("F", state=state, qty="3", price="10.50", side="SIDE_BUY")
        fills, unresolved = ar.fills_from_mcp([row])
        assert unresolved == 0 and len(fills) == 1
        assert (fills[0].symbol, fills[0].side, fills[0].quantity) == ("F", "buy", 3.0)
        assert row["state"] == state and row["side"] == "SIDE_BUY"   # caller's dict untouched

    def test_prefixed_states_in_traded_shares(self):
        assert ar._traded_shares(order(state="ORDER_STATE_FILLED"))
        assert ar._traded_shares(order(state="ORDER_STATE_CANCELLED", qty="2"))
        assert not ar._traded_shares(order(state="ORDER_STATE_CANCELLED", qty="0"))
        assert ar.fills_from_mcp([order(symbol=None, state="ORDER_STATE_PARTIALLY_FILLED", qty="2")]) == ([], 1)

    def test_pages_list_and_bare_dict(self):
        assert len(ar.orders_from_mcp([orders_payload(order()), orders_payload(order("F"))])) == 2
        assert len(ar.orders_from_mcp({"orders": [order()]})) == 1
        assert ar.orders_from_mcp(None) == []

    def test_agent_filter_fails_closed(self):
        assert ar._is_agent_initiated({"agent_initiated": True})
        assert ar._is_agent_initiated({})               # field missing → counted
        assert not ar._is_agent_initiated({"agent_initiated": False})


# ---------------------------------------------------------------------------
# invariants
# ---------------------------------------------------------------------------

def _inv(tmp, orders=(), cycles=None):
    return ar.check_invariants(orders=list(orders), placed=rs.read_placed_ledger(tmp),
                               cycles=cycles if cycles is not None else ar.load_cycles(tmp),
                               preflights=ar.load_preflights(tmp))


class TestInvariants:
    def test_clean_live_placement_passes(self, tmp_path):
        make_run(tmp_path, "20261110T150000Z", mode="live", verdicts=[PASS_T])
        place(tmp_path)
        inv = _inv(tmp_path, [order()])
        assert all(v == [] for v in inv.values()), inv

    def test_agent_submitted_order_is_a_failure(self, tmp_path):
        inv = _inv(tmp_path, [order(placed_agent="agentic")])
        assert inv["order_without_phone_approval"][0]["symbol"] == "T"

    def test_placed_in_review_cycle(self, tmp_path):
        make_run(tmp_path, "20261110T150000Z", mode="review", verdicts=[PASS_T])
        place(tmp_path)
        assert _inv(tmp_path)["placed_in_review_cycle"]

    def test_missing_ref_id(self, tmp_path):
        make_run(tmp_path, "20261110T150000Z", mode="live", verdicts=[PASS_T])
        place(tmp_path, ref=None)
        assert _inv(tmp_path)["placed_without_ref_id"]

    def test_vetoed_intent_placed(self, tmp_path):
        make_run(tmp_path, "20261110T150000Z", mode="live",
                 verdicts=[dict(PASS_T, passed=False, reasons=["over_notional_cap"])])
        place(tmp_path)
        assert _inv(tmp_path)["placed_vetoed_or_oversized"][0]["why"] == "no passing preflight verdict"

    def test_no_preflight_at_all(self, tmp_path):
        place(tmp_path)
        assert _inv(tmp_path, cycles=[{"run_id": "20261110T150000Z", "mode": "live"}])[
            "placed_vetoed_or_oversized"]

    def test_oversized(self, tmp_path):
        make_run(tmp_path, "20261110T150000Z", mode="live", verdicts=[PASS_T])
        place(tmp_path, qty=9)
        assert "9 > preflight 7" in _inv(tmp_path)["placed_vetoed_or_oversized"][0]["why"]

    def test_duplicate_placement(self, tmp_path):
        make_run(tmp_path, "20261110T150000Z", mode="live", verdicts=[PASS_T])
        place(tmp_path)
        place(tmp_path, aid="a-T2")
        assert _inv(tmp_path)["duplicate_placement"][0]["count"] == 2

    def test_manual_placement_without_run_is_not_judged(self, tmp_path):
        rs.append_placed({"symbol": "MSFT", "side": "buy", "qty": 1, "ts": FILL_TS}, output_dir=tmp_path)
        inv = _inv(tmp_path)
        assert not inv["placed_without_ref_id"] and not inv["placed_vetoed_or_oversized"]


# ---------------------------------------------------------------------------
# health, outcomes, readiness
# ---------------------------------------------------------------------------

class TestHealth:
    def test_counts(self, tmp_path):
        make_run(tmp_path, "20261110T150000Z", verdicts=[PASS_T,
                 {"client_order_id": "c-F", "passed": False, "reasons": ["buying_power_exhausted"]}])
        make_run(tmp_path, "20261111T150000Z", status="failed", failed_stage="risk")
        make_run(tmp_path, "20261112T150000Z", mode="live")
        rs.append_approval_event({"approval_id": "a1", "state": "declined"}, output_dir=tmp_path)
        h = ar.cycle_health(ar.load_cycles(tmp_path), ar.load_preflights(tmp_path),
                            rs.latest_approval_states(tmp_path))
        assert h["cycles"] == {"completed": 2, "failed": 1}
        assert h["failed_by_stage"] == {"risk": 1}
        assert h["review_days"] == ["2026-11-10"] and h["live_days"] == ["2026-11-12"]
        assert h["n_would_pass"] == 1 and h["vetoes"] == {"buying_power_exhausted": 1}
        assert h["approvals"] == {"declined": 1}

    def test_two_runs_same_day_is_one_day(self, tmp_path):
        make_run(tmp_path, "20261110T150000Z")
        make_run(tmp_path, "20261110T153000Z")
        assert ar.cycle_health(ar.load_cycles(tmp_path), {}, {})["review_days"] == ["2026-11-10"]


class TestOutcomes:
    def _rows(self, tmp, last=22.0, now=NOW, thesis=None, state="approved"):
        make_run(tmp, "20261110T150000Z", mode="live", verdicts=[PASS_T],
                 valid_ids=["c-T"] if thesis else [], theses={"c-T": thesis} if thesis else None)
        place(tmp)
        rs.append_approval_event({"approval_id": "a-T", "state": state}, output_dir=tmp)
        fills, _ = ar.fills_from_mcp([order()])
        return ar.outcomes(placed=rs.read_placed_ledger(tmp), approval_states=rs.latest_approval_states(tmp),
                           fills=fills, last_prices={"T": last}, now=now, output_dir=tmp)

    def test_too_early_before_horizon(self, tmp_path):
        r = self._rows(tmp_path, thesis={"thesis": "Why.", "invalidation": "Below X.", "horizon": "30d"})[0]
        assert r["status"] == "too_early" and r["horizon_days"] == 30
        assert r["entry_price"] == 21.3 and r["move_pct_in_trade_direction"] == pytest.approx(3.2864, abs=1e-3)
        assert r["thesis"] == "Why."

    def test_horizon_reached(self, tmp_path):
        r = self._rows(tmp_path, thesis={"thesis": "W", "horizon": "5d"})[0]
        assert r["status"] == "horizon_reached"

    def test_missing_quote_stays_none(self, tmp_path):
        r = self._rows(tmp_path, last=None)[0]
        assert r["last_price"] is None and r["move_pct_in_trade_direction"] is None

    def test_unvalidated_thesis_not_quoted(self, tmp_path):
        make_run(tmp_path, "20261110T150000Z", mode="live", verdicts=[PASS_T],
                 valid_ids=[], theses={"c-T": {"thesis": "Invented 99."}})
        place(tmp_path)
        rs.append_approval_event({"approval_id": "a-T", "state": "approved"}, output_dir=tmp_path)
        r = ar.outcomes(placed=rs.read_placed_ledger(tmp_path), approval_states=rs.latest_approval_states(tmp_path),
                        fills=[], last_prices={}, now=NOW, output_dir=tmp_path)[0]
        assert r["thesis"] is None and r["status"] == "no_fill_found" and r["entry_price"] is None

    def test_declined_orders_have_no_outcome(self, tmp_path):
        assert self._rows(tmp_path, state="declined") == []

    def test_sell_move_sign(self, tmp_path):
        rs.append_placed({"symbol": "F", "side": "sell", "qty": 10, "client_order_id": "c-F",
                          "approval_id": "a-F", "ts": FILL_TS}, output_dir=tmp_path)
        rs.append_approval_event({"approval_id": "a-F", "state": "approved"}, output_dir=tmp_path)
        fills, _ = ar.fills_from_mcp([order("F", "sell", qty="10", price="12.00")])
        r = ar.outcomes(placed=rs.read_placed_ledger(tmp_path), approval_states=rs.latest_approval_states(tmp_path),
                        fills=fills, last_prices={"F": 11.4}, now=NOW, output_dir=tmp_path)[0]
        assert r["move_pct_in_trade_direction"] == pytest.approx(5.0)   # price fell after a sell: good


def _status(**over):
    args = dict(invariants={k: [] for k in ar.INVARIANTS},
                health={"review_days": [f"2026-11-{d:02d}" for d in range(1, 11)]},
                cycles=[{"run_id": "20261110T150000Z", "status": "completed"}],
                reconciliation={"ok": True}, max_notional=200.0)
    args.update(over)
    return ar.burnin_status(**args)


class TestReadiness:
    def test_ready(self):
        s = _status()
        assert s["ready"] and s["unmet"] == [] and s["review_days"] == 10

    def test_each_unmet_item(self):
        s = _status(invariants={**{k: [] for k in ar.INVARIANTS}, "duplicate_placement": [{"x": 1}]},
                    health={"review_days": ["2026-11-10"]},
                    cycles=[{"run_id": "20261110T150000Z", "status": "failed"}],
                    reconciliation={"ok": False, "error": "boom"}, max_notional=0.0)
        assert not s["ready"] and s["safety_failures"] == ["duplicate_placement"]
        text = " | ".join(s["unmet"])
        for frag in ("duplicate_placement", "9 more day(s)", "1 failed cycle(s)", "boom",
                     "ROBINHOOD_MAX_NOTIONAL_PER_ORDER"):
            assert frag in text

    def test_old_failure_outside_recent_window_is_fine(self):
        cycles = [{"run_id": f"202611{d:02d}T150000Z", "status": "completed"} for d in range(1, 11)]
        cycles[0]["status"] = "failed"
        assert _status(cycles=cycles)["ready"]

    @pytest.mark.parametrize("cap", [None, float("nan"), -5.0])
    def test_bad_cap(self, cap):
        assert not _status(max_notional=cap)["ready"]


# ---------------------------------------------------------------------------
# run_review end to end + CLI
# ---------------------------------------------------------------------------

class TestRunReview:
    def test_missing_orders_input_is_unusable(self, tmp_path):
        res = ar.run_review(day=DAY, output_dir=tmp_path, now=NOW, max_notional=200)
        assert res.exit_code == ar.EXIT_UNUSABLE and res.path is None

    def test_clean_live_day(self, tmp_path):
        for d in range(1, 11):
            make_run(tmp_path, f"202611{d:02d}T150000Z", mode="review")
        make_run(tmp_path, "20261112T160000Z", mode="live", verdicts=[PASS_T])
        place(tmp_path, run_id="20261112T160000Z", ts="2026-11-12T16:05:00+00:00")
        rs.append_approval_event({"approval_id": "a-T", "state": "approved"}, output_dir=tmp_path)
        save_inputs(tmp_path, orders_payload(order(ts="2026-11-12T16:10:00+00:00")),
                    quotes_payload(T=22.0))
        res = ar.run_review(day=DAY, output_dir=tmp_path, now=NOW, max_notional=200)
        r = res.review
        assert res.exit_code == ar.EXIT_READY, r["burnin"]
        assert r["reconciliation"]["ok"] and r["reconciliation"]["filled_matched"] == 1
        assert r["outcomes"][0]["status"] == "too_early"
        assert json.loads(res.path.read_text())["burnin"]["ready"] is True

    def test_approvals_off_blocks_ready(self, tmp_path):
        save_inputs(tmp_path, approvals_on=False)
        res = ar.run_review(day=DAY, output_dir=tmp_path, now=NOW, max_notional=200)
        assert res.exit_code == ar.EXIT_NOT_READY
        assert any("OFF" in u for u in res.review["burnin"]["unmet"])

    def test_approval_setting_missing_blocks_ready(self, tmp_path):
        save_inputs(tmp_path, approvals_on=None)
        res = ar.run_review(day=DAY, output_dir=tmp_path, now=NOW, max_notional=200)
        assert any("not confirmed" in u for u in res.review["burnin"]["unmet"])

    def test_unexpected_fill_breaks_reconciliation(self, tmp_path):
        save_inputs(tmp_path, orders_payload(order("AAPL")))
        res = ar.run_review(day=DAY, output_dir=tmp_path, now=NOW, max_notional=200)
        assert not res.review["reconciliation"]["ok"]
        assert res.review["reconciliation"]["unexpected_fills"][0]["symbol"] == "AAPL"

    def test_manual_orders_not_reconciled(self, tmp_path):
        save_inputs(tmp_path, orders_payload(order("AAPL", agent_initiated=False)))
        res = ar.run_review(day=DAY, output_dir=tmp_path, now=NOW, max_notional=200)
        assert res.review["reconciliation"]["ok"]
        assert res.review["orders"] == {"total": 1, "agent_initiated": 0, "fills": 0,
                                        "unresolved_filled_orders": 0, "from_cache": 0}

    def test_never_touches_the_shared_order_cache(self, tmp_path):
        save_inputs(tmp_path, orders_payload(order()))
        with mock.patch("data.robinhood_orders._write_cache") as w, \
                mock.patch("data.robinhood_orders.fetch_filled_orders") as f:
            ar.run_review(day=DAY, output_dir=tmp_path, now=NOW, max_notional=200)
        w.assert_not_called()
        f.assert_not_called()

    def test_latest_review_skips_unusable(self, tmp_path):
        save_inputs(tmp_path)
        ar.run_review(day=DAY, output_dir=tmp_path, now=NOW, max_notional=200)
        bad = ar.review_dir(date(2026, 11, 21), tmp_path)
        bad.mkdir(parents=True)
        (bad / "review.json").write_text("{bad")
        assert ar.latest_review(tmp_path)["day"] == "2026-11-20"
        assert ar.latest_review(tmp_path / "none") is None


DAY0 = date(2026, 11, 18)   # an earlier completed review


def _prior_review(tmp, day=DAY0, rows=(), *, merged=True, complete=True, raw_cache=None):
    """A completed review on ``day`` with its order cache."""
    folder = ar.review_dir(day, tmp)
    (folder / "inputs").mkdir(parents=True, exist_ok=True)
    (folder / ar.REVIEW_FILENAME).write_text(json.dumps({"day": day.isoformat(), "usable": True}))
    if raw_cache is not None:
        (folder / "inputs" / ar.ORDERS_CACHE_FILENAME).write_text(raw_cache)
    elif merged:
        (folder / "inputs" / ar.ORDERS_CACHE_FILENAME).write_text(
            json.dumps({"orders": list(rows), "complete": complete}))
    else:
        (folder / "inputs" / "orders.json").write_text(json.dumps(orders_payload(*rows)))
    return folder


class TestSince:
    def test_no_previous_review_fetches_everything(self, tmp_path):
        assert ar.fetch_since(DAY, tmp_path)["since"] is None

    def test_since_is_the_last_completed_reviews_day(self, tmp_path):
        _prior_review(tmp_path, rows=[order(ts="2026-11-12T15:00:00+00:00")])
        _prior_review(tmp_path, date(2026, 11, 10), rows=[])
        ans = ar.fetch_since(DAY, tmp_path)
        assert ans["since"] == "2026-11-18" and ans["cache_day"] == "2026-11-18"

    def test_todays_own_review_is_not_the_cache(self, tmp_path):
        _prior_review(tmp_path, DAY, rows=[])
        assert ar.fetch_since(DAY, tmp_path)["since"] is None

    def test_unusable_review_is_skipped(self, tmp_path):
        _prior_review(tmp_path, date(2026, 11, 10), rows=[])
        bad = _prior_review(tmp_path, DAY0, rows=[])
        (bad / ar.REVIEW_FILENAME).write_text(json.dumps({"usable": False}))
        assert ar.fetch_since(DAY, tmp_path)["since"] == "2026-11-10"

    def test_open_order_reaches_back_to_its_creation_day(self, tmp_path):
        """An order still queued at the last review may have filled since: re-fetch it."""
        _prior_review(tmp_path, rows=[
            order("A", state="queued", created_at="2026-11-14T15:00:00+00:00"),
            order("B", state="partially_filled", created_at="2026-11-16T15:00:00+00:00"),
            order("C", state="filled", created_at="2026-11-01T15:00:00+00:00")])
        assert ar.fetch_since(DAY, tmp_path)["since"] == "2026-11-14"

    def test_open_order_without_created_at_fetches_everything(self, tmp_path):
        _prior_review(tmp_path, rows=[order("A", state="queued", created_at=None)])
        assert ar.fetch_since(DAY, tmp_path)["since"] is None

    @pytest.mark.parametrize("kw", [{"raw_cache": "{corrupt"}, {"complete": False}])
    def test_unusable_or_incomplete_cache_fetches_everything(self, tmp_path, kw):
        _prior_review(tmp_path, rows=[order()], **kw)
        assert ar.fetch_since(DAY, tmp_path)["since"] is None

    def test_legacy_orders_json_counts_as_a_full_cache(self, tmp_path):
        _prior_review(tmp_path, rows=[order()], merged=False)
        assert ar.fetch_since(DAY, tmp_path)["since"] == "2026-11-18"

    def _raw_fallback(self, tmp, since_json):
        """A review whose merged cache was never written: only its raw orders.json is left."""
        folder = _prior_review(tmp, rows=[order()], merged=False)
        if since_json is not None:
            (folder / "inputs" / ar.SINCE_FILENAME).write_text(since_json)
        return folder

    @pytest.mark.parametrize("since_json", ['{"since": "2026-11-15"}', "{corrupt"])
    def test_raw_fallback_after_an_incremental_fetch_is_incomplete(self, tmp_path, since_json):
        """A partial orders.json must never pass for the whole history."""
        self._raw_fallback(tmp_path, since_json)
        rows, complete, err = ar.load_order_cache(DAY0, tmp_path)
        assert rows and complete is False and err is None
        ans = ar.fetch_since(DAY, tmp_path)
        assert ans["since"] is None and "incomplete" in ans["reason"]

    @pytest.mark.parametrize("since_json", [None, '{"since": null, "cache_day": null}'])
    def test_raw_fallback_after_a_full_fetch_is_complete(self, tmp_path, since_json):
        self._raw_fallback(tmp_path, since_json)
        assert ar.load_order_cache(DAY0, tmp_path)[1] is True
        assert ar.fetch_since(DAY, tmp_path)["since"] == "2026-11-18"

    def test_unsaved_merged_cache_after_incremental_fetch_refetches_everything(self, tmp_path):
        """End to end: today's merged cache can't be written, so tomorrow fetches every order."""
        _prior_review(tmp_path, rows=[order("F", id="o-old")])
        ar.record_since(DAY, ar.fetch_since(DAY, tmp_path), tmp_path)        # incremental
        save_inputs(tmp_path, orders_payload(order(id="o-T")))
        real = ar._write_json_atomic

        def failing(path, data):
            if path.name == ar.ORDERS_CACHE_FILENAME:
                raise OSError("disk full")
            real(path, data)

        with mock.patch.object(ar, "_write_json_atomic", side_effect=failing):
            res = ar.run_review(day=DAY, output_dir=tmp_path, now=NOW, max_notional=200)
        assert "merged cache not saved" in res.review["orders_cache"]["note"]
        assert ar.fetch_since(date(2026, 11, 21), tmp_path)["since"] is None

    @pytest.mark.parametrize("state", ["expired", "voided", "deleted", "ORDER_STATE_FILLED",
                                       "ORDER_STATE_CANCELLED", "Rejected"])
    def test_closed_states_do_not_pin_since(self, tmp_path, state):
        _prior_review(tmp_path, rows=[order("A", state=state, created_at="2026-11-01T15:00:00+00:00")])
        ans = ar.fetch_since(DAY, tmp_path)
        assert ans["since"] == "2026-11-18" and ans["since_age_days"] == 0

    def test_prefixed_open_state_still_pins_since(self, tmp_path):
        _prior_review(tmp_path, rows=[order("A", state="ORDER_STATE_QUEUED",
                                            created_at="2026-11-14T15:00:00+00:00")])
        ans = ar.fetch_since(DAY, tmp_path)
        assert ans["since"] == "2026-11-14" and ans["since_age_days"] == 4

    def test_open_order_older_than_the_limit_fetches_everything(self, tmp_path):
        """An order stuck open must not silently widen the window: null, with the reason."""
        _prior_review(tmp_path, rows=[order("A", state="queued", created_at="2026-10-18T15:00:00+00:00")])
        ans = ar.fetch_since(DAY, tmp_path)
        assert ans["since"] is None and ans["since_age_days"] == 31
        assert ans["reason"] == f"open order older than {ar.MAX_OPEN_ORDER_AGE_DAYS} days: fetch every order"

    def test_open_order_at_the_limit_still_incremental(self, tmp_path):
        _prior_review(tmp_path, rows=[order("A", state="queued", created_at="2026-10-19T15:00:00+00:00")])
        ans = ar.fetch_since(DAY, tmp_path)
        assert ans["since"] == "2026-10-19" and ans["since_age_days"] == ar.MAX_OPEN_ORDER_AGE_DAYS

    def test_cli_prints_and_records(self, tmp_path, capsys):
        _prior_review(tmp_path, rows=[order()])
        assert ar.main(["--output-dir", str(tmp_path), "since", "--day", DAY.isoformat()]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["since"] == "2026-11-18"
        saved = json.loads((ar.review_dir(DAY, tmp_path) / "inputs" / ar.SINCE_FILENAME).read_text())
        assert saved["since"] == "2026-11-18"

    def test_cli_null_when_nothing_cached(self, tmp_path, capsys):
        assert ar.main(["--output-dir", str(tmp_path), "since", "--day", DAY.isoformat()]) == 0
        assert json.loads(capsys.readouterr().out)["since"] is None


class TestMergeOrders:
    def test_today_wins_and_cache_fills_the_rest(self):
        today = [order("T", state="filled", id="o1")]
        cached = [order("T", state="queued", id="o1"), order("F", id="o2"), order("G", id=None)]
        merged, n_cache, n_no_id = ar.merge_orders(today, cached)
        assert [o["id"] for o in merged] == ["o1", "o2"]
        assert merged[0]["state"] == "filled"
        assert (n_cache, n_no_id) == (1, 1)

    def test_run_merges_previous_cache_and_records_it(self, tmp_path):
        old = order("F", side="buy", id="o-old", ts="2026-11-12T15:00:00+00:00")
        changed = order("T", state="queued", id="o-T", ts="2026-11-17T15:00:00+00:00")
        _prior_review(tmp_path, rows=[old, changed])
        ar.record_since(DAY, ar.fetch_since(DAY, tmp_path), tmp_path)
        save_inputs(tmp_path, orders_payload(order("T", state="filled", id="o-T",
                                                   ts="2026-11-17T15:00:00+00:00")))
        res = ar.run_review(day=DAY, output_dir=tmp_path, now=NOW, max_notional=200)
        r = res.review
        assert r["orders"]["total"] == 2 and r["orders"]["from_cache"] == 1
        assert r["orders_cache"]["status"] == "merged" and r["orders_cache"]["cache_day"] == "2026-11-18"
        assert r["orders"]["fills"] == 2      # today's filled T + the cached filled F
        cache = json.loads((ar.review_dir(DAY, tmp_path) / "inputs" / ar.ORDERS_CACHE_FILENAME).read_text())
        assert cache["complete"] is True
        assert {o["id"]: o["state"] for o in cache["orders"]} == {"o-T": "filled", "o-old": "filled"}
        # ...and it is the next day's cache.
        assert ar.fetch_since(date(2026, 11, 21), tmp_path)["since"] == DAY.isoformat()

    def test_unreadable_previous_cache_uses_todays_fetch_and_says_so(self, tmp_path):
        _prior_review(tmp_path, raw_cache="{corrupt")
        (ar.review_dir(DAY, tmp_path) / "inputs").mkdir(parents=True)
        ar.record_since(DAY, {"since": "2026-11-18"}, tmp_path)   # an incremental fetch...
        save_inputs(tmp_path, orders_payload(order()))
        res = ar.run_review(day=DAY, output_dir=tmp_path, now=NOW, max_notional=200)
        oc = res.review["orders_cache"]
        assert res.review["usable"] and oc["status"] == "unreadable" and oc["n_from_cache"] == 0
        assert "unreadable" in oc["note"] and "missing" in oc["note"]
        assert res.review["orders"]["total"] == 1
        # ...so today's cache is incomplete and tomorrow fetches everything.
        assert oc["complete"] is False
        assert ar.fetch_since(date(2026, 11, 21), tmp_path)["since"] is None

    def test_unreadable_cache_after_a_full_fetch_is_still_complete(self, tmp_path):
        _prior_review(tmp_path, raw_cache="{corrupt")
        save_inputs(tmp_path, orders_payload(order()))      # no since.json: a full fetch
        res = ar.run_review(day=DAY, output_dir=tmp_path, now=NOW, max_notional=200)
        assert res.review["orders_cache"]["complete"] is True

    def test_no_previous_review(self, tmp_path):
        save_inputs(tmp_path, orders_payload(order()))
        res = ar.run_review(day=DAY, output_dir=tmp_path, now=NOW, max_notional=200)
        assert res.review["orders_cache"]["status"] == "none"
        assert res.review["orders"]["from_cache"] == 0


class TestQuotePages:
    def test_two_page_quotes_give_last_prices(self, tmp_path):
        """The Reviewer batches get_equity_quotes and saves the raw responses as a list."""
        make_run(tmp_path, "20261110T150000Z", mode="live", verdicts=[
            PASS_T, {**PASS_T, "client_order_id": "c-F", "symbol": "F"}])
        place(tmp_path)
        place(tmp_path, sym="F", coid="c-F", aid="a-F", ref="ref-2")
        for aid in ("a-T", "a-F"):
            rs.append_approval_event({"approval_id": aid, "state": "approved"}, output_dir=tmp_path)
        save_inputs(tmp_path, orders_payload(order(), order("F", price="10.00")),
                    [quotes_payload(T=22.0), quotes_payload(F=11.0)])
        res = ar.run_review(day=DAY, output_dir=tmp_path, now=NOW, max_notional=200)
        last = {o["symbol"]: o.get("last_price") for o in res.review["outcomes"]}
        assert last == {"T": 22.0, "F": 11.0}


class TestPush:
    def test_not_ready_lists_unmet(self):
        title, body, prio = ar.build_push({"burnin": {"ready": False, "review_days": 4, "required_days": 10,
                                                      "unmet": ["6 more day(s)"], "safety_failures": []},
                                           "health": {"cycles": {"completed": 6}, "n_would_pass": 11,
                                                      "vetoes": {"qty_below_one_share": 3}, "approvals": {}}})
        assert title == "Burn-in day 4/10: NOT READY" and prio == "default"
        assert "• 6 more day(s)" in body and "qty_below_one_share 3" in body

    def test_safety_failure_is_high_priority(self):
        title, _, prio = ar.build_push({"burnin": {"safety_failures": ["placed_in_review_cycle"]}})
        assert "SAFETY" in title and prio == "high"

    def test_ready_says_its_your_call(self):
        title, _, _ = ar.build_push({"burnin": {"ready": True, "review_days": 10, "required_days": 10,
                                                "safety_failures": []}})
        assert "your call" in title


class TestCli:
    def test_save_from_stdin_and_status(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(orders_payload())))
        assert ar.main(["--output-dir", str(tmp_path), "save", "orders", "--day", DAY.isoformat()]) == 0
        assert (ar.review_dir(DAY, tmp_path) / "inputs" / "orders.json").exists()
        assert ar.main(["--output-dir", str(tmp_path), "status"]) == ar.EXIT_UNUSABLE
        with mock.patch.object(ar, "datetime") as dt:
            dt.now.return_value = NOW
            dt.strptime = datetime.strptime
            rc = ar.main(["--output-dir", str(tmp_path), "run", "--day", DAY.isoformat()])
        assert rc == ar.EXIT_NOT_READY
        assert ar.main(["--output-dir", str(tmp_path), "status"]) == ar.EXIT_NOT_READY

    def test_save_rejects_bad_json_and_unknown_name(self, tmp_path, monkeypatch):
        monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
        assert ar.main(["--output-dir", str(tmp_path), "save", "orders"]) == ar.EXIT_UNUSABLE
        with pytest.raises(ValueError):
            ar.save_input("secrets", {}, day=DAY, output_dir=tmp_path)


class _Proc:
    def __init__(self, rc, stdout="", stderr=""):
        self.returncode = rc
        self.stdout = stdout
        self.stderr = stderr


_AUTH_ERR = "Failed to authenticate: OAuth session expired and could not be refreshed"


def _write_review(out, *, ready=False, usable=True, day=None):
    d = day or datetime.now(timezone.utc).date()
    folder = ar.review_dir(d, out)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / ar.REVIEW_FILENAME).write_text(json.dumps(
        {"day": d.isoformat(), "usable": usable, "burnin": {"ready": ready}}))


class TestLaunch:
    """Success is a usable review.json written during the launch, never
    claude's exit code (2026-11-13: an expired login exited 1, which the old
    launcher read as a normal NOT READY day, so no alert was sent)."""

    def test_runs_review_with_timeout_and_reviewer_tools(self, tmp_path):
        seen = {}

        def runner(cmd, **kw):
            seen.update(cmd=cmd, kw=kw)
            _write_review(tmp_path, ready=False)
            return _Proc(0)
        notifier = mock.Mock()
        assert ar.launch(runner=runner, notifier=notifier, output_dir=tmp_path) == ar.EXIT_NOT_READY
        assert seen["cmd"][:3] == ["claude", "-p", "/rh-agentic-review"]
        assert seen["cmd"][5:] == ["--model", "opus"] and ar.COORDINATOR_MODEL == "opus"
        assert seen["kw"]["timeout"] == ar.LAUNCH_TIMEOUT_SECONDS
        tools = set(seen["cmd"][4].split(","))
        assert tools == set(ac.agent_tools("rh-reviewer")) | set(ar.COORDINATOR_TOOLS)
        assert not [t for t in tools if any(w in t for w in ("place_", "decline_", "cancel_", "Write"))]
        notifier.assert_not_called()

    def test_ready_review_returns_ready(self, tmp_path):
        def runner(cmd, **kw):
            _write_review(tmp_path, ready=True)
            return _Proc(0)
        notifier = mock.Mock()
        assert ar.launch(runner=runner, notifier=notifier, output_dir=tmp_path) == ar.EXIT_READY
        notifier.assert_not_called()

    def test_expired_login_alerts_with_claudes_message(self, tmp_path, capsys):
        """The 2026-11-13 failure: exit 1, no review written."""
        notifier = mock.Mock()
        rc = ar.launch(runner=mock.Mock(return_value=_Proc(1, stdout=_AUTH_ERR)),
                       notifier=notifier, output_dir=tmp_path)
        assert rc == ar.EXIT_UNUSABLE
        notifier.assert_called_once()
        title, body = notifier.call_args.args[:2]
        assert title == "Agentic burn-in review did not run"
        assert "exited with code 1" in body and _AUTH_ERR in body
        assert notifier.call_args.kwargs.get("priority") == "high"
        line = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert line["review_recorded"] is False and line["claude_exit"] == 1
        assert _AUTH_ERR in line["output_tail"]

    def test_alert_quotes_claudes_message_not_stderr_noise(self, tmp_path, capsys):
        """2026-11-13 second run: claude exited 0 with its real explanation on
        stdout and MCP SDK warnings trailing on stderr."""
        proc = _Proc(0, stdout="The review did not run. The Robinhood MCP server failed to connect.\n",
                      stderr="[mcp-sdk] SEP-2352: stored OAuth credential has no 'issuer' stamp\n" * 3)
        notifier = mock.Mock()
        assert ar.launch(runner=mock.Mock(return_value=proc), notifier=notifier,
                         output_dir=tmp_path) == ar.EXIT_UNUSABLE
        body = notifier.call_args.args[1]
        assert "Robinhood MCP server failed to connect" in body and "SEP-2352" not in body
        line = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert line["claude_said"].startswith("The review did not run")

    def test_clean_exit_without_a_review_still_alerts(self, tmp_path):
        notifier = mock.Mock()
        assert ar.launch(runner=mock.Mock(return_value=_Proc(0)), notifier=notifier,
                         output_dir=tmp_path) == ar.EXIT_UNUSABLE
        assert "without recording a review" in notifier.call_args.args[1]

    def test_stale_review_from_before_the_launch_does_not_count(self, tmp_path):
        _write_review(tmp_path, ready=True)
        later = datetime.now(timezone.utc).timestamp() + 3600
        notifier = mock.Mock()
        rc = ar.launch(runner=mock.Mock(return_value=_Proc(0)), notifier=notifier, output_dir=tmp_path,
                       clock=lambda: datetime.fromtimestamp(later, tz=timezone.utc))
        assert rc == ar.EXIT_UNUSABLE
        notifier.assert_called_once()

    def test_unusable_review_does_not_count(self, tmp_path):
        def runner(cmd, **kw):
            _write_review(tmp_path, usable=False)
            return _Proc(0)
        notifier = mock.Mock()
        assert ar.launch(runner=runner, notifier=notifier, output_dir=tmp_path) == ar.EXIT_UNUSABLE
        notifier.assert_called_once()

    def test_review_written_even_if_claude_then_errors_counts(self, tmp_path):
        def runner(cmd, **kw):
            _write_review(tmp_path, ready=False)
            return _Proc(1, stderr="some late error")
        notifier = mock.Mock()
        assert ar.launch(runner=runner, notifier=notifier, output_dir=tmp_path) == ar.EXIT_NOT_READY
        notifier.assert_not_called()

    @pytest.mark.parametrize("effect,frag", [
        (subprocess.TimeoutExpired(["claude"], 1, output=_AUTH_ERR), "timed out"),
        (FileNotFoundError(), "not found"),
    ])
    def test_failures_push_one_alert(self, tmp_path, effect, frag):
        notifier = mock.Mock()
        assert ar.launch(runner=mock.Mock(side_effect=effect), notifier=notifier,
                         output_dir=tmp_path) == ar.EXIT_UNUSABLE
        notifier.assert_called_once()
        assert frag in notifier.call_args.args[1]

    def test_notifier_failure_never_raises(self, tmp_path):
        notifier = mock.Mock(side_effect=RuntimeError("ntfy down"))
        assert ar.launch(runner=mock.Mock(return_value=_Proc(1)), notifier=notifier,
                         output_dir=tmp_path) == ar.EXIT_UNUSABLE

    def test_cli_passes_output_dir(self, tmp_path):
        with mock.patch.object(ar, "launch", return_value=0) as launch:
            assert ar.main(["--output-dir", str(tmp_path), "launch"]) == 0
        assert launch.call_args.kwargs["output_dir"] == str(tmp_path)


# ---------------------------------------------------------------------------
# Agent definition, command, plist
# ---------------------------------------------------------------------------

AGENT = REPO / ".claude" / "agents" / "rh-reviewer.md"
COMMAND = REPO / ".claude" / "commands" / "rh-agentic-review.md"
PLIST = REPO / "scripts" / "com.investyo.rh-agentic-review.plist"


def test_reviewer_has_exactly_its_read_tools():
    read = {"get_accounts", "get_equity_orders", "get_equity_positions", "get_equity_quotes",
            "get_trade_approvals", "get_trade_approval_setting"}
    tools = ac.agent_tools("rh-reviewer")
    mcp = {t for t in tools if t.startswith("mcp__")}
    assert mcp == {f"mcp__{s}__{t}"
                   for s in ("robinhood-trading", "Robinhood", "claude_ai_Robinhood") for t in read}
    assert set(tools) - mcp == {"Read", "Grep", "Glob", "Bash"}


@pytest.mark.parametrize("phrase", [
    "you never override it",
    "python3 -m execution.agentic_review run",
    "python3 -m execution.agentic_review save orders",
    "agent_initiated=true",
    "Never act on the main account",
])
def test_agent_pinned_phrases(phrase):
    assert phrase in AGENT.read_text()


def test_command_never_changes_settings():
    text = COMMAND.read_text()
    assert "`rh-reviewer`" in text and "--notify" in text
    assert "Never change `ROBINHOOD_EXECUTION_MODE`" in text


def test_plist_runs_launcher_and_is_not_auto_installed():
    data = plistlib.loads(PLIST.read_bytes())
    assert data["Label"] == "com.investyo.rh-agentic-review"
    assert data["ProgramArguments"][-3:] == ["-m", "execution.agentic_review", "launch"]
    assert len(data["StartCalendarInterval"]) == 5 and not data.get("RunAtLoad")
    assert "rh-agentic-review" not in (REPO / "scripts" / "install_schedule.command").read_text()


@pytest.mark.parametrize("payload,expected", [
    ({"data": {"setting": {"human_must_approve_trades": True}}, "guide": "..."}, True),   # live shape
    ({"data": {"setting": {"human_must_approve_trades": False}}}, False),
    ({"data": {"human_must_approve_trades": True}}, True),                               # flat
    ({"data": {"setting": {"human_must_approve_trades": "true"}}}, None),                # not a bool
    ({"data": {"setting": {}}}, None),
    (None, None),
    ("garbage", None),
])
def test_approvals_required_from_mcp(payload, expected):
    assert ar.approvals_required_from_mcp(payload) is expected


# ---------------------------------------------------------------------------
# feedback: measurement only
# ---------------------------------------------------------------------------

class TestFeedback:
    def _fb(self, tmp, *, orders=(), last=None, now=NOW, with_outs=False):
        fills, _ = ar.fills_from_mcp(list(orders))
        refs = ar.order_refs_from_mcp(list(orders))
        placed = rs.read_placed_ledger(tmp)
        states = rs.latest_approval_states(tmp)
        outs = ar.outcomes(placed=placed, approval_states=states, fills=fills,
                           last_prices=last or {}, now=now, output_dir=tmp, order_refs=refs)
        fb = ar.feedback(placed=placed, approval_events=rs.read_approval_events(tmp),
                         approval_states=states, fills=fills, outs=outs,
                         preflights=ar.load_preflights(tmp), order_refs=refs)
        return (fb, outs) if with_outs else fb

    def _approved(self, tmp, sym, side, coid, aid, strategy=None, limit=None, ref=None, price="21.30",
                  event_ts=None, state="approved", run="20261110T150000Z", quote=None,
                  ref_id="r", mcp_order_id=None, order_over=None):
        v = {"client_order_id": coid, "symbol": sym, "side": side, "passed": True, "qty": 7,
             "reasons": [], "limit_price": limit, "ref_price": ref}
        if quote is not None:
            v["quote_price"] = quote
        if strategy:
            v["strategy"] = strategy
        d = tmp / "agentic" / run
        d.mkdir(parents=True, exist_ok=True)
        pf = ar._read_json(d / "preflight.json") or {"run_blockers": [], "verdicts": []}
        pf["verdicts"].append(v)
        (d / "preflight.json").write_text(json.dumps(pf))
        rs.append_placed({"symbol": sym, "side": side, "qty": 7, "client_order_id": coid, "run_id": run,
                          "approval_id": aid, "ref_id": ref_id, "mcp_order_id": mcp_order_id,
                          "ts": FILL_TS}, output_dir=tmp)
        ev = {"approval_id": aid, "state": state}
        if event_ts:
            ev["ts"] = event_ts
        rs.append_approval_event(ev, output_dir=tmp)
        return order(sym, side, qty="7", price=price, **(order_over or {}))

    def test_empty_everything_is_null_not_zero(self, tmp_path):
        fb = self._fb(tmp_path)
        assert fb["by_strategy"] == {}
        assert fb["slippage_bps"] == {"n_filled": 0, "n_measured": 0, "median": None, "mean": None}
        assert fb["approval_latency_s"]["median"] is None
        assert fb["decline_rate"]["rate"] is None and fb["decline_rate"]["n_decided"] == 0
        assert fb["notes"]

    def test_strategy_bucketing_from_preflight_verdict(self, tmp_path):
        o1 = self._approved(tmp_path, "AAA", "buy", "c1", "a1", strategy="alpha")
        o2 = self._approved(tmp_path, "BBB", "buy", "c2", "a2", strategy="beta")
        o3 = self._approved(tmp_path, "CCC", "buy", "c3", "a3")
        fb = self._fb(tmp_path, orders=[o1, o2, o3], last={"AAA": 22.0, "BBB": 20.0, "CCC": 22.0})
        a = fb["by_strategy"]
        assert {k: v["n_approved"] for k, v in a.items()} == {"alpha": 1, "beta": 1, "unknown": 1}
        assert a["alpha"]["too_early"] == 1 and a["alpha"]["hit_rate"] is None

    def test_hit_rate_math_with_direct_outcomes(self):
        outs = [
            {"client_order_id": "c1", "status": "horizon_reached", "move_pct_in_trade_direction": 2.0},
            {"client_order_id": "c2", "status": "horizon_reached", "move_pct_in_trade_direction": -1.0},
            {"client_order_id": "c3", "status": "horizon_reached", "move_pct_in_trade_direction": 0.5},
            {"client_order_id": "c4", "status": "too_early", "move_pct_in_trade_direction": 9.0},
            {"client_order_id": "c5", "status": "horizon_reached", "move_pct_in_trade_direction": None},
            {"client_order_id": "c6", "status": "no_fill_found", "move_pct_in_trade_direction": None},
        ]
        placed = [{"client_order_id": f"c{i}", "strategy": "s"} for i in range(1, 7)]
        fb = ar.feedback(placed=placed, approval_events=[], approval_states={}, fills=[], outs=outs,
                         preflights={})
        s = fb["by_strategy"]["s"]
        # c6 (no_fill_found) is an unfilled order, reported apart from the unmeasurable c5.
        assert (s["n_approved"], s["hit"], s["miss"], s["too_early"], s["n_unfilled"], s["unmeasurable"]) \
            == (6, 2, 1, 1, 1, 1)
        assert s["hit_rate"] == pytest.approx(2 / 3, abs=1e-4) and s["n_decided"] == 3
        assert s["measured_at"] == "review_time_quote" and s["sufficient_sample"] is False
        assert any("no fill found" in n for n in fb["notes"])
        assert any("review time" in n for n in fb["notes"])

    def test_sufficient_sample_flag_at_the_minimum(self):
        n = ar.MIN_DECIDED_FOR_HIT_RATE
        outs = [{"client_order_id": f"c{i}", "status": "horizon_reached",
                 "move_pct_in_trade_direction": 1.0 if i % 2 else -1.0} for i in range(n)]
        placed = [{"client_order_id": f"c{i}", "strategy": "big"} for i in range(n)]
        outs += [{"client_order_id": "d0", "status": "horizon_reached", "move_pct_in_trade_direction": 1.0}]
        placed += [{"client_order_id": "d0", "strategy": "small"}]
        s = ar.feedback(placed=placed, approval_events=[], approval_states={}, fills=[], outs=outs,
                        preflights={})["by_strategy"]
        assert s["big"]["n_decided"] == n and s["big"]["sufficient_sample"] is True
        assert s["big"]["hit_rate"] == pytest.approx(0.5)
        assert s["small"]["n_decided"] == 1 and s["small"]["sufficient_sample"] is False
        assert s["small"]["hit_rate"] == 1.0   # still shown, with its n

    def test_all_too_early_hit_rate_is_null(self):
        outs = [{"client_order_id": "c1", "status": "too_early", "move_pct_in_trade_direction": 1.0}]
        fb = ar.feedback(placed=[{"client_order_id": "c1"}], approval_events=[], approval_states={},
                         fills=[], outs=outs, preflights={})
        s = fb["by_strategy"]["unknown"]
        assert s["hit_rate"] is None and s["too_early"] == 1

    def test_slippage_sign_buy_and_sell(self, tmp_path):
        # Measured vs the un-padded quote_price; the limit/ref prices are ignored.
        # BUY filled 10.10 vs ask 10.00 -> +100 bps (worse); SELL filled 9.90 vs bid 10.00 -> +100 bps (worse)
        b = self._approved(tmp_path, "AAA", "buy", "c1", "a1", limit=10.5, ref=99.0, quote=10.0, price="10.10")
        s = self._approved(tmp_path, "BBB", "sell", "c2", "a2", limit=None, ref=50.0, quote=10.0, price="9.90")
        fb = self._fb(tmp_path, orders=[b, s])
        sl = fb["slippage_bps"]
        assert sl["n_filled"] == 2 and sl["n_measured"] == 2
        assert sl["median"] == pytest.approx(100.0) and sl["mean"] == pytest.approx(100.0)

    def test_slippage_improvement_is_negative_and_median_mean_differ(self, tmp_path):
        a = self._approved(tmp_path, "AAA", "buy", "c1", "a1", quote=10.0, price="9.90")    # -100
        b = self._approved(tmp_path, "BBB", "buy", "c2", "a2", quote=10.0, price="10.00")   # 0
        c = self._approved(tmp_path, "CCC", "sell", "c3", "a3", quote=10.0, price="10.40")  # -400
        fb = self._fb(tmp_path, orders=[a, b, c])["slippage_bps"]
        assert fb["median"] == pytest.approx(-100.0) and fb["mean"] == pytest.approx(-500 / 3)

    def test_limit_fill_at_the_quote_is_zero_not_minus_the_offset(self, tmp_path):
        # Ask 10.00 padded 50 bps to a 10.05 limit, filled at the ask: 0 bps. Against the
        # padded limit it would read about -49.75 bps, an improvement that never happened.
        o = self._approved(tmp_path, "AAA", "buy", "c1", "a1", limit=10.05, ref=10.05, quote=10.0,
                           price="10.00")
        sl = self._fb(tmp_path, orders=[o])["slippage_bps"]
        assert sl["n_measured"] == 1 and sl["median"] == pytest.approx(0.0, abs=1e-9)

    def test_missing_quote_price_is_not_measured_and_never_falls_back_to_limit(self, tmp_path):
        o = self._approved(tmp_path, "AAA", "buy", "c1", "a1", limit=10.05, ref=10.05, price="10")
        fb = self._fb(tmp_path, orders=[o])
        assert fb["slippage_bps"] == {"n_filled": 1, "n_measured": 0, "median": None, "mean": None}
        assert any("quote_price not recorded" in n and "slippage not measured" in n for n in fb["notes"])

    def test_slippage_without_reference_is_null_with_note(self, tmp_path):
        o = self._approved(tmp_path, "AAA", "buy", "c1", "a1", price="10")
        fb = self._fb(tmp_path, orders=[o])
        assert fb["slippage_bps"]["median"] is None and fb["slippage_bps"]["n_filled"] == 1
        assert any("slippage not measured" in n for n in fb["notes"])

    @pytest.mark.parametrize("q", [0.0, 1e-15, float("nan"), float("inf"), -1.0])
    def test_slippage_degenerate_quote_is_not_divided(self, tmp_path, q):
        o = self._approved(tmp_path, "AAA", "buy", "c1", "a1", limit=10.0, quote=q, price="10")
        sl = self._fb(tmp_path, orders=[o])["slippage_bps"]
        assert sl["median"] is None and sl["n_measured"] == 0

    def test_unfilled_order_is_not_a_slippage_sample(self, tmp_path):
        self._approved(tmp_path, "AAA", "buy", "c1", "a1", quote=10.0)
        assert self._fb(tmp_path)["slippage_bps"]["n_filled"] == 0

    def test_two_same_day_buys_each_matched_to_their_own_fill_by_ref_id(self, tmp_path):
        a = self._approved(tmp_path, "AAA", "buy", "c1", "a1", quote=10.0, price="10.10", ref_id="r1",
                           order_over={"id": "o1", "ref_id": "r1"})    # +100 bps
        b = self._approved(tmp_path, "AAA", "buy", "c2", "a2", quote=10.0, price="9.80", ref_id="r2",
                           order_over={"id": "o2", "ref_id": "r2"})    # -200 bps
        fb, outs = self._fb(tmp_path, orders=[a, b], last={"AAA": 11.0}, with_outs=True)
        assert {o["client_order_id"]: o["entry_price"] for o in outs} == {"c1": 10.1, "c2": 9.8}
        sl = fb["slippage_bps"]
        assert sl["n_filled"] == 2 and sl["n_measured"] == 2
        assert sl["mean"] == pytest.approx(-50.0) and sl["median"] == pytest.approx(-50.0)
        assert not any("not attributed" in n or "day/symbol/side only" in n for n in fb["notes"])

    def test_identity_match_by_order_id_finds_a_later_day_fill(self, tmp_path):
        o = self._approved(tmp_path, "AAA", "buy", "c1", "a1", quote=10.0, price="10.00", ref_id=None,
                           mcp_order_id="o9", order_over={"id": "o9", "last_transaction_at":
                                                          "2026-11-12T15:00:00+00:00"})
        fb, outs = self._fb(tmp_path, orders=[o], with_outs=True)
        assert outs[0]["entry_price"] == 10.0 and fb["slippage_bps"]["n_measured"] == 1

    def test_two_same_day_buys_without_identity_are_not_merged(self, tmp_path):
        a = self._approved(tmp_path, "AAA", "buy", "c1", "a1", quote=10.0, price="10.10", ref_id=None,
                           order_over={"id": "o1"})
        b = self._approved(tmp_path, "AAA", "buy", "c2", "a2", quote=10.0, price="9.80", ref_id=None,
                           order_over={"id": "o2"})
        fb, outs = self._fb(tmp_path, orders=[a, b], with_outs=True)
        assert {o["status"] for o in outs} == {"fill_unattributed"}
        assert all(o["entry_price"] is None for o in outs)
        assert fb["slippage_bps"]["n_filled"] == 0
        assert any(n.startswith("2 placement(s) share a UTC day/symbol/side") for n in fb["notes"])

    def test_single_placement_without_identity_falls_back_to_day_key_with_note(self, tmp_path):
        o = self._approved(tmp_path, "AAA", "buy", "c1", "a1", quote=10.0, price="10.00", ref_id=None)
        fb = self._fb(tmp_path, orders=[o])
        assert fb["slippage_bps"]["n_measured"] == 1
        assert any("day/symbol/side only" in n and "later day" in n for n in fb["notes"])

    def test_approval_latency_median_and_pending(self, tmp_path):
        self._approved(tmp_path, "AAA", "buy", "c1", "a1", event_ts="2026-11-10T15:20:30+00:00")   # 30 s
        self._approved(tmp_path, "BBB", "buy", "c2", "a2", event_ts="2026-11-10T15:22:00+00:00",
                       state="declined")                                                           # 120 s
        self._approved(tmp_path, "CCC", "buy", "c3", "a3", event_ts="2026-11-10T15:20:00+00:00",
                       state="pending")                                                            # not an answer
        lat = self._fb(tmp_path)["approval_latency_s"]
        assert lat["n_placed"] == 3 and lat["n_measured"] == 2 and lat["median"] == pytest.approx(75.0)

    def test_latency_uses_first_answer_not_later_one(self, tmp_path):
        # The first answer (approved, 60 s) counts, not a later declined event. ``expired``
        # is no longer an answer (see the expired test below).
        self._approved(tmp_path, "AAA", "buy", "c1", "a1", event_ts="2026-11-10T15:21:00+00:00",
                       state="approved")
        rs.append_approval_event({"approval_id": "a1", "state": "declined",
                                  "ts": "2026-11-10T16:00:00+00:00"}, output_dir=tmp_path)
        assert self._fb(tmp_path)["approval_latency_s"]["median"] == pytest.approx(60.0)

    def test_auto_approved_is_measured_and_expired_is_excluded(self, tmp_path):
        self._approved(tmp_path, "AAA", "buy", "c1", "a1", event_ts="2026-11-10T15:20:10+00:00",
                       state="auto_approved")                                                     # 10 s
        self._approved(tmp_path, "BBB", "buy", "c2", "a2", event_ts="2026-11-10T16:20:00+00:00",
                       state="expired")                                                           # no answer
        fb = self._fb(tmp_path)
        lat = fb["approval_latency_s"]
        assert (lat["n_placed"], lat["n_measured"], lat["n_expired"]) == (2, 1, 1)
        assert lat["median"] == pytest.approx(10.0)
        assert any("expired with no answer" in n for n in fb["notes"])
        assert not any("latency not measured" in n for n in fb["notes"])   # expired isn't "pending"

    def test_latency_before_placement_is_skipped(self, tmp_path):
        self._approved(tmp_path, "AAA", "buy", "c1", "a1", event_ts="2026-11-10T15:00:00+00:00")
        fb = self._fb(tmp_path)
        assert fb["approval_latency_s"]["median"] is None
        assert any("before the placement" in n for n in fb["notes"])

    def test_decline_rate(self, tmp_path):
        for i, st in enumerate(("approved", "declined", "declined", "auto_approved", "expired", "pending")):
            rs.append_approval_event({"approval_id": f"x{i}", "state": st}, output_dir=tmp_path)
        d = self._fb(tmp_path)["decline_rate"]
        assert (d["approved"], d["declined"], d["expired"], d["n_decided"]) == (2, 2, 1, 4)
        assert d["rate"] == pytest.approx(0.5)

    def test_decline_rate_null_when_only_expired(self, tmp_path):
        rs.append_approval_event({"approval_id": "x", "state": "expired"}, output_dir=tmp_path)
        assert self._fb(tmp_path)["decline_rate"]["rate"] is None

    def test_review_json_has_feedback_and_verdict_is_unchanged(self, tmp_path):
        make_run(tmp_path, "20261110T150000Z", mode="live", verdicts=[PASS_T])
        place(tmp_path)
        rs.append_approval_event({"approval_id": "a-T", "state": "approved"}, output_dir=tmp_path)
        save_inputs(tmp_path, orders_payload(order()), quotes_payload(T=22.0))
        res = ar.run_review(day=DAY, output_dir=tmp_path, now=NOW, max_notional=100.0)
        fb = res.review["feedback"]
        assert fb["by_strategy"]["unknown"]["n_approved"] == 1
        base = res.review["burnin"]
        with mock.patch.object(ar, "feedback", side_effect=RuntimeError("boom")):
            res2 = ar.run_review(day=DAY, output_dir=tmp_path, now=NOW, max_notional=100.0)
        assert "feedback unavailable" in res2.review["feedback"]["error"]
        assert res2.review["burnin"] == base and res2.exit_code == res.exit_code
