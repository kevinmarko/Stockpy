"""Rule-study shadow ledger in the paper extended sessions: legs that mirror
main_pipeline exit on main_pipeline's OWN decision-time bids
(``main_orchestrator._execute_broker_orders(ext_quotes_out=)``), never a later
quote of the shared book, so arm A cannot diverge from main_pipeline (a stop
main_pipeline did not take, a hold where it sold) and ``shadow_agreement``
measures the rule, not quote timing.

Offline: a real ExtendedQuoteBook over an injected fetch, the shadow store and
paper store are the slices tests/test_paper_extended_sessions_sleeves.py uses.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pandas as pd
import pytest

from tests.test_paper_extended_sessions_sleeves import _Paper, _Store, _book, _leg, _payload, _study

POST = datetime(2026, 11, 25, 22, 0, tzinfo=timezone.utc)  # Wed 17:00 ET


@pytest.fixture(autouse=True)
def _unpaused(monkeypatch):
    monkeypatch.setattr("execution.rule_studies.pause_reason", lambda *a, **k: None)


def _hold_row(sym, price=99.0):
    return {"Symbol": sym, "Action Signal": "HOLD", "Price": price, "ATR": 1.0}


def _shadow(store, dash, book, main_ext=None, session="post"):
    import execution.rule_shadow as rs

    kw = {} if main_ext is None else {"main_ext_quotes": main_ext}
    return rs.run_rule_shadow(dashboard_df=pd.DataFrame(dash), store=store, paper_store=_Paper(),
                              now=POST, may_persist=lambda: True, market_open=False,
                              studies=[_study()], paper_session=session, quote_book=book, **kw)


def _main(bids=None, reasons=None, not_sent=None, session="post"):
    bids = dict(bids or {})
    if reasons is None:
        reasons = {s: None for s in bids}
    return {"session": session, "bids": bids, "reasons": dict(reasons), "not_sent": dict(not_sent or {})}


def test_arm_a_does_not_stop_on_a_later_book_quote_main_did_not_see():
    """Entry 100, entry ATR 1, arm multiple 2 -> stop level 98. main_pipeline
    decided on bid 100 (no stop); the book later holds 95 (a stop). The
    mirrored leg is priced at main's 100: it stays open, and the book is
    never asked again for main's name."""
    store = _Store([_leg(1, "AAA")])
    book = _book({"AAA": _payload(95.0, 95.05, POST)}, POST)
    out = _shadow(store, [_hold_row("AAA")], book, main_ext=_main(bids={"AAA": 100.0}))
    assert store.closed == []
    assert book.calls == [], "no refetch of a main_pipeline-held name"
    assert out["ext_main_priced"] == ["AAA"] and out["ext_unpriced"] == []
    assert store.seen and store.seen[0][1] == pytest.approx(100.0), "marked at main's bid"


def test_without_main_quotes_the_book_quote_decides():
    # The control: same leg and book, no hand-off -> the book's 95 stops it.
    store = _Store([_leg(1, "AAA")])
    book = _book({"AAA": _payload(95.0, 95.05, POST)}, POST)
    _shadow(store, [_hold_row("AAA")], book)
    assert [c[0] for c in store.closed] == [1]
    assert store.closed[0][1]["close_reason"] == "stop_atr"
    assert store.closed[0][1]["exit_price"] == pytest.approx(95.0)


def test_main_signal_exit_closes_the_mirrored_leg_at_mains_bid():
    store = _Store([_leg(1, "AAA")])
    book = _book({"AAA": _payload(90.0, 90.05, POST)}, POST)
    _shadow(store, [{"Symbol": "AAA", "Action Signal": "SELL", "Price": 105.0, "ATR": 1.0}], book,
            main_ext=_main(bids={"AAA": 101.0}))
    assert [c[0] for c in store.closed] == [1]
    assert store.closed[0][1]["exit_price"] == pytest.approx(101.0), "main's bid, not the book's later 90"
    assert book.calls == []


def test_exit_main_could_not_send_holds_the_leg():
    """main_pipeline's SELL was not sent (no usable bid at submission) or was
    not marketable: main_pipeline still holds the name, so the leg holds."""
    store = _Store([_leg(1, "AAA"), _leg(2, "BBB")])
    book = _book({}, POST)
    out = _shadow(
        store,
        [{"Symbol": s, "Action Signal": "SELL", "Price": 105.0, "ATR": 1.0} for s in ("AAA", "BBB")],
        book,
        main_ext=_main(bids={"AAA": 101.0, "BBB": 50.0},
                       not_sent={"AAA": "ext_stale_quote", "BBB": "ext_not_marketable"}),
    )
    assert store.closed == []
    assert out["ext_unpriced"] == ["AAA", "BBB"]


def test_main_held_name_without_a_usable_bid_holds_and_is_not_refetched():
    store = _Store([_leg(1, "AAA")])
    book = _book({"AAA": _payload(101.0, 101.05, POST)}, POST)
    out = _shadow(store, [{"Symbol": "AAA", "Action Signal": "SELL", "Price": 105.0, "ATR": 1.0}],
                  book, main_ext=_main(reasons={"AAA": "ext_fetch_failed"}))
    assert store.closed == [] and out["ext_unpriced"] == ["AAA"]
    assert book.calls == []


def test_symbols_main_does_not_hold_still_read_the_book():
    store = _Store([_leg(1, "AAA"), _leg(2, "ZZZ")])
    book = _book({"ZZZ": _payload(95.0, 95.05, POST), "AAA": _payload(95.0, 95.05, POST)}, POST)
    _shadow(store, [_hold_row("AAA"), _hold_row("ZZZ")], book, main_ext=_main(bids={"AAA": 100.0}))
    assert book.calls == ["ZZZ"]
    assert [c[0] for c in store.closed] == [2], "ZZZ stops at the book's 95; AAA holds at main's 100"


def test_main_quotes_from_another_session_are_ignored():
    store = _Store([_leg(1, "AAA")])
    book = _book({"AAA": _payload(95.0, 95.05, POST)}, POST)
    out = _shadow(store, [_hold_row("AAA")], book, main_ext=_main(bids={"AAA": 100.0}, session="pre"))
    assert book.calls == ["AAA"] and [c[0] for c in store.closed] == [1]
    assert "ext_main_priced" not in out


def test_shadow_prefetch_is_capped_by_the_cycle_budget():
    from execution.extended_quotes import ExtendedQuoteBook

    t = {"v": 0.0}
    calls: list = []

    def fetch(sym):
        calls.append(sym)
        return _payload(95.0, 95.05, POST)

    book = ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=75, fetch=fetch, clock=lambda: POST,
                             monotonic=lambda: t["v"], cycle_budget_seconds=10.0)
    t["v"] = 11.0  # the cycle's quote budget is already spent
    store = _Store([_leg(1, "ZZZ")])
    out = _shadow(store, [_hold_row("ZZZ")], book)
    assert calls == [] and store.closed == [] and out["ext_unpriced"] == ["ZZZ"]


# -- RuleShadowStep hands main_pipeline's quotes over ------------------------

def test_step_passes_main_ext_quotes_in_an_extended_session(monkeypatch):
    import execution.rule_shadow as rs
    from pipeline import production_steps as ps
    from settings import settings
    from tests.test_rule_shadow_step import _ctx, _dash

    calls: list = []

    def fake_run(*, dashboard_df, store, paper_store, now, may_persist, market_open,
                 entry_candidates=None, paper_session="unset", quote_book=None, main_ext_quotes=None):
        calls.append({"paper_session": paper_session, "quote_book": quote_book,
                      "main_ext_quotes": main_ext_quotes})
        return {"opened": 0, "closed": 0}

    monkeypatch.setattr(rs, "run_rule_shadow", fake_run)
    monkeypatch.setattr(settings, "RULE_STUDIES_ENABLED", True)
    from execution.extended_quotes import CTX_BOOK_KEY

    book = _book({}, POST)
    main_ext = _main(bids={"AAPL": 100.0})
    ctx = _ctx(dashboard_df=_dash(["AAPL"]))
    ctx.context_extras[ps._BROKER_MARKET_CLOCK_KEY] = {"at": POST, "open": False, "session": "post"}
    ctx.context_extras[CTX_BOOK_KEY] = book
    ctx.context_extras[ps._MAIN_EXT_QUOTES_KEY] = main_ext
    asyncio.run(ps.RuleShadowStep().run(ctx))
    assert calls == [{"paper_session": "post", "quote_book": book, "main_ext_quotes": main_ext}]

    calls.clear()
    ctx2 = _ctx(dashboard_df=_dash(["AAPL"]))
    ctx2.context_extras[ps._BROKER_MARKET_CLOCK_KEY] = {"at": POST, "open": True, "session": "regular"}
    ctx2.context_extras[ps._MAIN_EXT_QUOTES_KEY] = main_ext
    asyncio.run(ps.RuleShadowStep().run(ctx2))
    assert calls[0]["main_ext_quotes"] is None, "regular session: nothing extended handed over"
