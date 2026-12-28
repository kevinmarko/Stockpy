"""scripts/replay_limit_entries.py: the limit-entry replay (gating pre-read, read-only)."""
import json
import math
import sqlite3
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import text

from data.entry_decision_store import EntryDecisionRecorder, EntryDecisionStore
from data.historical_store import _PRICE_BARS_DDL
from data.paper_account_store import PaperAccountStore
from execution.cost_model import TieredCostModel
from scripts import replay_limit_entries as rle

DAYS = pd.bdate_range("2026-05-01", "2026-11-27")
TODAY = date(2026, 11, 30)
# Wednesday 2026-08-05, 11:00 ET: a regular-session decision. Its first fill
# session is Thursday 2026-08-06.
DECIDED = datetime(2026, 8, 5, 15, 0, tzinfo=timezone.utc)
D = date(2026, 8, 5)
NEXT = date(2026, 8, 6)


def _flat_bars(level=100.0, half_range=1.0):
    return pd.DataFrame({"Open": level, "High": level + half_range, "Low": level - half_range, "Close": level},
                        index=DAYS)


def _cost(mcap=None):
    return rle.CostContext(TieredCostModel(), mcap, "mid_cap")


def _sig(p0=100.0, session="regular", decided=DECIDED, symbol="AAA"):
    return rle.Signal(source="entry_decisions", ref="1", symbol=symbol, decided_at=decided, session=session, p0=p0)


def _replay(bars, sig=None, ks=(0.25, 0.75), n=1):
    return rle.replay_signal(sig or _sig(), bars, ks=ks, expiry_sessions=n, cost=_cost(), today=TODAY)


# --------------------------------------------------------------------------
# fill rule on hand-built bars
# --------------------------------------------------------------------------

class TestFillRule:
    def _bars(self, **row):
        df = _flat_bars()
        for col, v in row.items():
            df.loc[pd.Timestamp(NEXT), col] = v
        return rle.normalize_bars(df)

    def test_gap_down_open_fills_at_the_open(self):
        bars = self._bars(Open=97.0, Low=96.0, Close=97.5)
        r = rle.simulate_limit(bars, [NEXT], 98.0)
        assert r["status"] == "filled" and r["fill_kind"] == "gap_open"
        assert r["price"] == 97.0

    def test_touch_fills_at_the_limit(self):
        bars = self._bars(Open=100.0, Low=97.5, Close=99.0)
        r = rle.simulate_limit(bars, [NEXT], 98.0)
        assert r == {"status": "filled", "session": NEXT.isoformat(), "price": 98.0, "fill_kind": "at_limit"}

    def test_low_exactly_at_the_limit_fills(self):
        r = rle.simulate_limit(self._bars(Low=98.0), [NEXT], 98.0)
        assert r["status"] == "filled" and r["price"] == 98.0

    def test_no_touch_expires_to_market_at_the_expiry_close(self):
        bars = self._bars(Open=100.0, Low=99.0, Close=101.25)
        r = rle.simulate_limit(bars, [NEXT], 98.0)
        assert r["status"] == "expired" and r["fill_kind"] == "expiry_market_close"
        assert r["price"] == 101.25

    def test_first_touching_session_wins_and_expiry_is_the_last_session(self):
        later = date(2026, 8, 7)
        df = _flat_bars()
        df.loc[pd.Timestamp(later), ["Low", "Close"]] = [97.0, 99.0]
        bars = rle.normalize_bars(df)
        assert rle.simulate_limit(bars, [NEXT, later], 98.0)["session"] == later.isoformat()
        exp = rle.simulate_limit(rle.normalize_bars(_flat_bars()), [NEXT, later], 98.0)
        assert exp["status"] == "expired" and exp["session"] == later.isoformat()

    def test_end_to_end_arms_on_flat_bars(self):
        # ATR(14) on a flat 100 +/- 1 tape is 2. k=0.25 -> limit 99.5, next low 99 fills at 99.5;
        # k=0.75 -> limit 98.5 never touched, market at the next close (100).
        rec = _replay(rle.normalize_bars(_flat_bars()))
        assert rec["status"] == "ok"
        assert rec["atr0"] == pytest.approx(2.0)
        b, c = rec["arms"]["k=0.25"], rec["arms"]["k=0.75"]
        assert b["status"] == "filled" and b["price"] == pytest.approx(99.5)
        assert b["shortfall_bps"] == pytest.approx(-50.0)  # limit fill pays fees only (0 on a buy)
        assert c["status"] == "expired" and c["price"] == 100.0
        # unknown cap -> mid_cap: half-spread 1.5 + slippage 5.0 bps
        assert c["shortfall_bps"] == pytest.approx(6.5)
        assert rec["control"]["shortfall_bps"] == pytest.approx(6.5)
        assert b["shortfall_bps_half_spread"] == pytest.approx((99.5 * 1.00015 / 100 - 1) * 1e4)

    def test_pre_market_decision_counts_its_own_session(self):
        pre = datetime(2026, 8, 5, 12, 0, tzinfo=timezone.utc)  # 08:00 ET
        assert rle.derive_session(pre) == "pre"
        assert rle.fill_sessions(D, "pre", 1) == [D, NEXT]
        assert rle.fill_sessions(D, "regular", 1) == [NEXT]
        assert rle.fill_sessions(D, "post", 2) == [NEXT, date(2026, 8, 7)]


# --------------------------------------------------------------------------
# shortfall arithmetic
# --------------------------------------------------------------------------

class TestShortfall:
    def test_formula(self):
        assert rle.shortfall_bps(98.0, 100.0, 0.0) == pytest.approx(-200.0)
        assert rle.shortfall_bps(100.0, 100.0, 6.5) == pytest.approx(6.5)
        assert rle.shortfall_bps(101.0, 100.0, 5.0) == pytest.approx((101.0 * 1.0005 / 100.0 - 1.0) * 1e4)

    def test_cost_styles(self):
        cost = _cost(mcap=50e9)  # large cap: spread 1 bp -> half 0.5
        assert cost.bps(100.0, style="market") == pytest.approx(5.5)
        assert cost.bps(100.0, style="limit") == 0.0
        assert cost.bps(100.0, style="limit_half_spread") == pytest.approx(0.5)

    def test_decomposition_adds_up(self):
        bars = rle.normalize_bars(_flat_bars())
        recs = [_replay(bars), _replay(bars, _sig(decided=datetime(2026, 8, 12, 15, 0, tzinfo=timezone.utc)))]
        s = rle.summarize(recs, ks=(0.25, 0.75), grid=(0.5,), n_boot=200, seed=1)
        for a in s["arms"].values():
            d = a["decomposition"]
            assert d["filled_part_bps"] + d["expired_part_bps"] == pytest.approx(a["mean_bps"])
        assert s["arms"]["k=0.25"]["fill_rate"] == 1.0
        assert s["arms"]["k=0.75"]["fill_rate"] == 0.0
        assert s["arms"]["k=0.25"]["diff_vs_control_mean_bps"] == pytest.approx(-56.5)

    def test_bootstrap_ci_needs_two_weeks_and_is_seeded(self):
        one = rle.cluster_bootstrap_ci([1.0, 2.0], ["2026-W01", "2026-W01"], n_boot=200, seed=1)
        assert one["lo"] is None and "fewer than 2" in one["reason"]
        vals, wk = [1.0, 2.0, 3.0, 10.0], ["a", "a", "b", "c"]
        a = rle.cluster_bootstrap_ci(vals, wk, n_boot=500, seed=7)
        assert a == rle.cluster_bootstrap_ci(vals, wk, n_boot=500, seed=7)
        assert a["lo"] <= np.mean(vals) <= a["hi"]


# --------------------------------------------------------------------------
# lookahead
# --------------------------------------------------------------------------

class TestNoLookahead:
    def _rng_bars(self):
        rng = np.random.default_rng(3)
        close = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, len(DAYS))))
        opn = close * (1 + rng.normal(0, 0.003, len(DAYS)))
        high = np.maximum(opn, close) * (1 + rng.uniform(0, 0.01, len(DAYS)))
        low = np.minimum(opn, close) * (1 - rng.uniform(0, 0.01, len(DAYS)))
        return rle.normalize_bars(pd.DataFrame({"Open": opn, "High": high, "Low": low, "Close": close}, index=DAYS))

    def test_bars_on_or_after_the_decision_day_never_move_atr0_or_the_limit(self):
        bars = self._rng_bars()
        p0 = float(bars.loc[pd.Timestamp(D), "Close"])
        atr = rle.atr_before(bars, D)
        lims = [rle.limit_price(p0, atr, k) for k in (0.25, 0.75)]
        mutated = bars.copy()
        future = mutated.index >= pd.Timestamp(D)
        rng = np.random.default_rng(11)
        mutated.loc[future] = mutated.loc[future].to_numpy() * rng.uniform(0.5, 1.5, (int(future.sum()), 4))
        mutated.loc[mutated.index > pd.Timestamp(NEXT), "Low"] = np.nan
        atr2 = rle.atr_before(mutated, D)
        assert atr2 == atr  # bit-identical
        assert [rle.limit_price(p0, atr2, k) for k in (0.25, 0.75)] == lims
        # the test can fail: a pre-decision bar does move ATR0
        past = bars.copy()
        past.loc[pd.Timestamp(date(2026, 8, 4)), "High"] *= 1.05
        assert rle.atr_before(past, D) != atr

    def test_the_decision_sessions_low_never_decides_a_fill(self):
        bars = rle.normalize_bars(_flat_bars())
        base = _replay(bars)
        crashed = bars.copy()
        crashed.loc[pd.Timestamp(D), "Low"] = 50.0  # a low far under both limits, on the decision day
        again = _replay(crashed)
        assert again["arms"] == base["arms"]
        assert again["arms"]["k=0.75"]["status"] == "expired"
        assert again["atr0"] == base["atr0"]


# --------------------------------------------------------------------------
# honest gaps
# --------------------------------------------------------------------------

class TestGaps:
    def test_missing_fill_session_bar_is_a_gap_not_zero(self):
        bars = rle.normalize_bars(_flat_bars()).drop(pd.Timestamp(NEXT))
        rec = _replay(bars)
        assert rec["status"] == "excluded" and rec["reason"] == "missing_bar"
        assert "arms" not in rec and "control" not in rec
        assert rle.simulate_limit(bars, [NEXT], 99.0) == {"status": "gap", "reason": f"missing_bar:{NEXT.isoformat()}"}

    def test_no_bars_short_history_and_open_window(self):
        assert _replay(pd.DataFrame())["reason"] == "no_stored_bars"
        short = rle.normalize_bars(_flat_bars()).loc["2026-07-28":]
        assert _replay(short)["reason"] == "atr_unmeasurable"
        recent = _sig(decided=datetime(2026, 11, 27, 15, 0, tzinfo=timezone.utc))
        assert _replay(rle.normalize_bars(_flat_bars()), recent)["reason"] == "window_not_complete"

    def test_level_mismatch_is_dropped_not_rescaled(self):
        rec = _replay(rle.normalize_bars(_flat_bars()), _sig(p0=50.0))  # e.g. a 2:1 split after the decision
        assert rec["status"] == "excluded" and rec["reason"] == "level_mismatch"

    def test_missing_forward_bar_is_none_with_reason(self):
        bars = rle.normalize_bars(_flat_bars())
        fwd5 = date(2026, 8, 12)  # base 2026-08-05 + 5 sessions
        rec = _replay(bars.drop(pd.Timestamp(fwd5)))
        assert rec["fwd"]["fwd_5"] is None and rec["fwd"]["fwd_5_reason"] == f"missing_bar:{fwd5.isoformat()}"
        assert rec["fwd"]["fwd_20"] == pytest.approx(0.0)

    def test_summary_with_no_signals_says_why(self):
        s = rle.summarize([], ks=(0.25,), grid=(0.25,), n_boot=200, seed=1)
        assert s["n_replayed"] == 0 and s["reason"] == "no signals"
        s = rle.summarize([{"status": "excluded", "reason": "missing_bar"}], ks=(0.25,), grid=(), n_boot=200, seed=1)
        assert s["excluded"] == {"missing_bar": 1} and "excluded" in s["reason"]


# --------------------------------------------------------------------------
# end to end on a tmp database, read-only
# --------------------------------------------------------------------------

def _dump(path):
    con = sqlite3.connect(path)
    try:
        return "\n".join(con.iterdump())
    finally:
        con.close()


@pytest.fixture
def db(tmp_path, monkeypatch):
    # run(today=TODAY) sizes the bar lookback from TODAY, but the store counts it
    # back from its own clock seam: pin that to the same day.
    now_et = datetime(TODAY.year, TODAY.month, TODAY.day, 12, 0, tzinfo=ZoneInfo("America/New_York"))
    monkeypatch.setattr("data.historical_store._now_et", lambda: now_et)
    path = tmp_path / "replay.db"
    url = f"sqlite:///{path}"
    store = PaperAccountStore(db_url=url)
    eds = EntryDecisionStore(db_url=url)
    rec = EntryDecisionRecorder("cycle-1", DECIDED)
    rec.record(symbol="AAA", outcome="taken", reason="submitted", fill_price=100.0, decision_price=100.0,
               session="regular")
    rec.record(symbol="BBB", outcome="skipped", reason="rule_caps", decision_price=100.0, session="regular")
    eds.write_cycle(rec)
    rec2 = EntryDecisionRecorder("cycle-2", datetime(2026, 8, 12, 15, 0, tzinfo=timezone.utc))
    rec2.record(symbol="CCC", outcome="taken", reason="submitted", fill_price=None, session="regular")
    eds.write_cycle(rec2)
    with store.engine.begin() as conn:
        conn.execute(text(_PRICE_BARS_DDL))
        for sym in ("AAA", "BBB"):
            for d, r in _flat_bars().iterrows():
                conn.execute(text("INSERT INTO price_bars (symbol, date, open, high, low, close, adj_close, volume, "
                                  "source, fetched_at) VALUES (:s, :d, :o, :h, :l, :c, :c, 1000, 'test', 'x')"),
                             {"s": sym, "d": d.date().isoformat(), "o": r.Open, "h": r.High, "l": r.Low, "c": r.Close})
        conn.execute(text("INSERT INTO paper_orders (client_order_id, symbol, side, qty, filled_qty, filled_avg_price, "
                          "status, strategy_id, timestamp) VALUES ('o1', 'AAA', 'buy', 10, 10, 100.0, 'filled', "
                          "'main_pipeline', :t)"), {"t": DECIDED.replace(tzinfo=None)})
        conn.execute(text("INSERT INTO paper_orders (client_order_id, symbol, side, qty, filled_qty, filled_avg_price, "
                          "status, strategy_id, timestamp) VALUES ('o2', 'AAA', 'sell', 10, 10, 101.0, 'filled', "
                          "'main_pipeline', :t)"), {"t": datetime(2026, 9, 1, 15, 0)})
        conn.execute(text("INSERT INTO paper_orders (client_order_id, symbol, side, qty, filled_qty, filled_avg_price, "
                          "status, strategy_id, timestamp) VALUES ('o3', 'ZZZ', 'buy', 10, 10, 10.0, 'filled', "
                          "'module/x', :t)"), {"t": DECIDED.replace(tzinfo=None)})
    store.engine.dispose()
    eds.engine.dispose()
    return path, url


class TestEndToEnd:
    def test_run_replays_taken_and_candidates_separately(self, db):
        _, url = db
        rep = rle.run(db_url=url, today=TODAY, n_boot=200)
        assert rep["status"] == "ok"
        cov = {c["source"]: c for c in rep["coverage"]}
        assert cov["entry_decisions"]["usable_signals"] == 1
        assert cov["entry_decisions"]["dropped"] == {"no_decision_price": 1}
        assert cov["paper_orders"]["usable_signals"] == 1 and cov["paper_orders"]["dropped"] == {"not_buy": 1}
        assert cov["candidates"]["usable_signals"] == 1
        assert rep["chosen_source"] == "entry_decisions"  # tie -> the decision log
        assert set(rep["results"]) == {"entry_decisions", "candidates"}  # never pooled
        res = rep["results"]["entry_decisions"]
        assert res["n_replayed"] == 1 and res["arms"]["k=0.25"]["fill_rate"] == 1.0
        assert rep["results"]["candidates"]["n_replayed"] == 1
        assert rep["intraday_bars"]["stored"] is False
        assert rep["database_file"].endswith("replay.db")
        md = rle.format_markdown(rep)
        assert "Chosen source: **entry_decisions**" in md and "skipped BUY candidates, separate" in md
        json.dumps(rle._clean(rep), default=rle._json_default)

    def test_symbol_without_bars_is_reported(self, db):
        path, url = db
        con = sqlite3.connect(path)
        con.execute("INSERT INTO paper_orders (client_order_id, symbol, side, qty, filled_qty, filled_avg_price, "
                    "status, strategy_id, timestamp) VALUES ('o4', 'DDD', 'buy', 1, 1, 20.0, 'filled', "
                    "'main_pipeline', '2026-08-12 15:00:00')")
        con.commit()
        con.close()
        rep = rle.run(db_url=url, today=TODAY, n_boot=200, source="paper_orders", since=date(2026, 1, 1))
        assert rep["chosen_source"] == "paper_orders"
        res = rep["results"]["paper_orders"]
        assert res["n_replayed"] == 1 and res["excluded"] == {"no_stored_bars": 1}
        assert rep["symbols_without_stored_bars"] == ["DDD"]

    def test_writes_nothing_to_the_database(self, db):
        path, url = db
        before = _dump(path)
        rle.run(db_url=url, today=TODAY, n_boot=200)
        rle.run(db_url=url, today=TODAY, n_boot=200, source="candidates", sessions="all")
        assert _dump(path) == before

    def test_empty_database_reports_no_signals_with_a_reason(self, tmp_path):
        path = tmp_path / "empty.db"
        sqlite3.connect(path).close()
        rep = rle.run(db_url=f"sqlite:///{path}", today=TODAY, n_boot=200)
        assert rep["status"] == "no_signals" and rep["reason"]
        assert "No signals" in rle.format_markdown(rep)

    def test_cli_json_and_files(self, db, monkeypatch, capsys, tmp_path):
        from settings import settings

        _, url = db
        monkeypatch.setattr(settings, "DATABASE_URL", url)
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path / "out")
        assert rle.main(["--json", "--bootstrap", "200", "--k", "0.25"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["params"]["k"] == [0.25] and out["params"]["offline"] is True
        written = [p for p in (tmp_path / "out" / "research" / "limit_entry_replay").iterdir()]
        assert sorted(p.suffix for p in written) == [".json", ".md"]

    def test_cli_rejects_bad_args(self):
        with pytest.raises(SystemExit):
            rle.main(["--k", "-1", "--no-write"])
        with pytest.raises(SystemExit):
            rle.main(["--expiry-sessions", "0", "--no-write"])


def test_no_nan_survives_into_json():
    assert rle._clean({"a": float("nan"), "b": [math.inf, 1.0]}) == {"a": None, "b": [None, 1.0]}


def test_no_offline_fills_only_missing_dates_in_memory(monkeypatch):
    import data.market_data as md

    full = _flat_bars()
    stored = rle.normalize_bars(full).drop(pd.Timestamp(NEXT))
    served = full.copy()
    served["Close"] = 123.0  # a stored date must keep the stored value

    class _Provider:
        def get_intraday_bars(self, symbol, lookback_days=252):
            return served

    monkeypatch.setattr(md, "get_provider", lambda: _Provider())
    bars = {"AAA": stored}
    notes = rle.fetch_missing_bars(bars, {"AAA": (date(2026, 6, 1), date(2026, 9, 1))}, TODAY)
    assert notes["AAA"].startswith("fetched 1 missing bars")
    assert bars["AAA"].loc[pd.Timestamp(NEXT), "Close"] == 123.0
    assert bars["AAA"].loc[pd.Timestamp(D), "Close"] == 100.0
