"""
tests/test_fundamentals_first_cycle_fallback.py
===============================================
Fundamentals on the day's first cycle (2026-12-03): a timed-out fundamentals
batch fills the symbols that did not finish from a last-known-good copy at
most ``FUNDAMENTALS_STALE_FALLBACK_MAX_DAYS`` (4) ET days old, and the static
fundamentals TTL is 3 days.

Covers (docs/known_issues/fundamentals_first_cycle_timeout_2026_12.md):
  - 70% fresh + disk-cache fills -> batch kept, coverage >= floor, fills tagged
  - a fill older than the limit is not used; the batch is discarded below the floor
  - a filled payload carries no price key; decision Price == Price_Tech
  - price-dependent fields restamped to today's close, or NaN (split / no close)
  - fresh beats stale; a complete batch is untouched; a no-data symbol is not filled
  - no disk cache -> fundamentals_history fallback, its dividends string dropped,
    point-in-time (edgar) rows skipped
  - FUNDAMENTALS_STALE_FALLBACK_MAX_DAYS=0 -> the exact pre-fill behavior
  - AsyncDataFetchStep discloses salvaged and discarded fundamentals batches
  - defaults pinned (static TTL 259200 s, fallback 4 days)
  - the fill is read-only (no cache file, no DB row written)
"""
from __future__ import annotations

import asyncio
import json
import math
import time
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

import main_orchestrator as mo
from data import fundamentals_fallback as ff
from data import market_data as md
from data.historical_store import HistoricalStore


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _bars(close: float = 100.0, rows: int = 3) -> pd.DataFrame:
    dates = pd.date_range("2026-11-28", periods=rows)
    return pd.DataFrame(
        {"Open": [close] * rows, "High": [close] * rows, "Low": [close] * rows,
         "Close": [close] * rows, "Volume": [1] * rows},
        index=dates,
    )


def _payload(sym: str, *, price: float = 100.0) -> dict:
    """A provider-shaped fundamentals info dict, as the disk cache holds it."""
    return {
        "currentPrice": price,
        "previousClose": price,
        "regularMarketPrice": price,
        "shortName": f"{sym} Inc",
        "sector": "Technology",
        "trailingEps": 5.0,
        "trailingPE": price / 5.0,
        "bookValue": 20.0,
        "priceToBook": price / 20.0,
        "dividendYield": 2.0 / price,
        "payoutRatio": 0.4,
        "marketCap": price * 1e9,
        "beta": 1.1,
        "returnOnEquity": 0.25,
        "debtToEquity": 50.0,
        "grossMargins": 0.6,
        "operatingMargins": 0.3,
        "currentRatio": 1.5,
        "_source": "fmp",
        "_dividends_series": pd.Series(
            [0.5, 0.5], index=pd.DatetimeIndex(["2026-05-01", "2026-08-01"]), dtype="float64",
        ),
    }


def _write_disk(sym: str, payload: dict, saved_at: float) -> None:
    """Write a disk-cache entry with an explicit ``saved_at`` (the real writer
    always stamps ``time.time()``)."""
    path = md._fund_disk_file(sym)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(
        {"saved_at": saved_at, "symbol": sym.upper(), "payload": payload},
        default=md._fund_disk_encode,
    ))


class _Engine:
    """Fundamentals finish ``finish_fund`` then stall until the sink closes;
    technical bars finish every ``tech_closes`` symbol and return normally."""

    def __init__(self, finish_fund, tech_closes, *, complete_fund=None):
        self.finish_fund = list(finish_fund)
        self.tech_closes = dict(tech_closes)
        self.complete_fund = complete_fund

    def fetch_macro_raw(self):
        return {"T10Y2Y": 0.5}

    def fetch_fundamentals_raw(self, tickers, sink=None):
        if self.complete_fund is not None:
            return dict(self.complete_fund)
        for sym in self.finish_fund:
            if sink is not None:
                sink.put(sym, {"info": {"fresh": True, "currentPrice": 999.0},
                               "dividends": pd.Series(dtype="float64")})
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if sink is not None and sink.closed:
                break
            time.sleep(0.005)
        return {}

    def fetch_technical_raw_cached(self, tickers, sink=None):
        return {s: _bars(c) for s, c in self.tech_closes.items()}


TICKERS = [f"S{i:02d}" for i in range(10)]


@pytest.fixture
def flag_on(monkeypatch):
    monkeypatch.setattr(mo.settings, "DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT", True, raising=False)
    monkeypatch.setattr(mo.settings, "DATA_FETCH_PARTIAL_MIN_COVERAGE", 0.8, raising=False)
    monkeypatch.setattr(mo.settings, "DATA_FETCH_TASK_TIMEOUT_SECONDS", 0.3, raising=False)
    monkeypatch.setattr(mo.settings, "FUNDAMENTALS_STALE_FALLBACK_MAX_DAYS", 4, raising=False)


def _run(engine, report=None):
    return asyncio.run(mo.fetch_all_data_async(engine, list(TICKERS), partial_report=report))


# --------------------------------------------------------------------------- #
# orchestrator: salvage with fills
# --------------------------------------------------------------------------- #
class TestSalvageWithFills:
    def test_seventy_percent_fresh_plus_fills_is_kept_and_tagged(self, flag_on):
        for sym in TICKERS[7:]:
            _write_disk(sym, _payload(sym, price=100.0), time.time() - 3600)
        report: dict = {}
        engine = _Engine(TICKERS[:7], {s: 110.0 for s in TICKERS})
        _macro, fund, _tech = _run(engine, report)

        assert set(fund) == set(TICKERS)
        entry = report["Fundamentals"]
        assert entry["salvaged"] is True
        assert entry["kept"] == 7 and entry["filled"] == 3 and entry["absent"] == 0
        assert entry["coverage"] == 1.0 and entry["fresh_coverage"] == 0.7
        assert entry["filled_sources"] == {"disk_cache": 3}
        assert entry["filled_oldest_as_of"] is not None
        for sym in TICKERS[7:]:
            info = fund[sym]["info"]
            assert info["_stale_source"] == "disk_cache"
            assert info["_stale_price_basis"] == "restamped"
            assert isinstance(info["_stale_as_of"], str)
            # the disk cache's real dividend history travels with the fill
            assert len(fund[sym]["dividends"]) == 2

    def test_fill_older_than_limit_is_not_used_and_batch_discarded(self, flag_on):
        old = time.time() - 6 * 86400
        for sym in TICKERS[7:]:
            _write_disk(sym, _payload(sym), old)
        report: dict = {}
        _m, fund, _t = _run(_Engine(TICKERS[:7], {s: 100.0 for s in TICKERS}), report)
        assert fund == {}
        entry = report["Fundamentals"]
        assert entry["filled"] == 0 and entry["salvaged"] is False
        assert entry["absent"] == 3

    def test_partial_fill_below_floor_discards_everything(self, flag_on):
        _write_disk("S07", _payload("S07"), time.time() - 60)  # 8/10 needed, 7 fresh + 1 = 80%
        _write_disk("S08", _payload("S08"), time.time() - 9 * 86400)
        report: dict = {}
        _m, fund, _t = _run(_Engine(TICKERS[:6], {s: 100.0 for s in TICKERS}), report)
        # 6 fresh + 1 fill = 70% < 80%: discarded, fill included
        assert fund == {}
        assert report["Fundamentals"]["filled"] == 1
        assert report["Fundamentals"]["salvaged"] is False

    def test_fresh_beats_stale_for_the_same_symbol(self, flag_on):
        for sym in TICKERS:
            _write_disk(sym, _payload(sym), time.time() - 60)
        report: dict = {}
        _m, fund, _t = _run(_Engine(TICKERS[:7], {s: 100.0 for s in TICKERS}), report)
        for sym in TICKERS[:7]:
            assert fund[sym]["info"].get("fresh") is True
            assert "_stale_source" not in fund[sym]["info"]
        assert report["Fundamentals"]["filled"] == 3

    def test_complete_batch_is_untouched(self, flag_on):
        for sym in TICKERS:
            _write_disk(sym, _payload(sym), time.time() - 60)
        complete = {s: {"info": {"fresh": True}, "dividends": None} for s in TICKERS}
        report: dict = {}
        _m, fund, _t = _run(_Engine([], {s: 100.0 for s in TICKERS}, complete_fund=complete), report)
        assert fund == complete
        assert "Fundamentals" not in report

    def test_symbol_that_finished_with_no_data_is_not_filled(self, flag_on):
        sink_engine = _Engine(TICKERS[:8], {s: 100.0 for s in TICKERS})
        orig = sink_engine.fetch_fundamentals_raw

        def _fetch(tickers, sink=None):
            if sink is not None:
                sink.mark_no_data("S08")
            return orig(tickers, sink=sink)

        sink_engine.fetch_fundamentals_raw = _fetch
        for sym in ("S08", "S09"):
            _write_disk(sym, _payload(sym), time.time() - 60)
        report: dict = {}
        _m, fund, _t = _run(sink_engine, report)
        assert "S08" not in fund  # finished empty: drops out as in a complete batch
        assert fund["S09"]["info"]["_stale_source"] == "disk_cache"
        assert report["Fundamentals"]["filled"] == 1

    def test_zero_days_keeps_pre_fill_behavior_exactly(self, flag_on, monkeypatch):
        monkeypatch.setattr(mo.settings, "FUNDAMENTALS_STALE_FALLBACK_MAX_DAYS", 0, raising=False)
        for sym in TICKERS[7:]:
            _write_disk(sym, _payload(sym), time.time() - 60)
        report: dict = {}
        _m, fund, _t = _run(_Engine(TICKERS[:7], {s: 100.0 for s in TICKERS}), report)
        assert fund == {}
        assert set(report["Fundamentals"]) == {
            "kept", "requested", "coverage", "missing_required", "required_no_data", "salvaged",
        }
        assert report["Fundamentals"]["coverage"] == 0.7


# --------------------------------------------------------------------------- #
# per-field handling of a filled payload
# --------------------------------------------------------------------------- #
class TestFilledPayloadFields:
    def _fill(self, close, *, as_of_price=100.0, tech=True, age_days=0):
        _write_disk("AAA", _payload("AAA", price=as_of_price), time.time() - 60 - age_days * 86400)
        tech_raw = {"AAA": _bars(close)} if tech else {}
        return ff.last_known_good_fills(["AAA"], max_age_days=4, tech_raw=tech_raw)["AAA"]

    def test_no_price_key_survives(self):
        info = self._fill(110.0)["info"]
        for key in ff.PRICE_KEYS:
            assert key not in info
        assert "_dividends_series" not in info

    def test_price_dependent_fields_restamped_to_todays_close(self):
        info = self._fill(110.0)["info"]
        assert info["trailingPE"] == pytest.approx(22.0)       # 20 * 1.1
        assert info["priceToBook"] == pytest.approx(5.5)       # 5 * 1.1
        assert info["marketCap"] == pytest.approx(110e9)
        assert info["dividendYield"] == pytest.approx(0.02 / 1.1)
        # filing-driven fields kept as of the copy
        assert info["trailingEps"] == 5.0 and info["bookValue"] == 20.0
        assert info["returnOnEquity"] == 0.25 and info["sector"] == "Technology"

    @pytest.mark.parametrize("close,tech", [(60.0, True), (100.0, False)])
    def test_split_sized_move_or_no_close_drops_price_dependent_fields(self, close, tech):
        info = self._fill(close, tech=tech)["info"]
        assert info["_stale_price_basis"] == "dropped"
        for key in ("trailingPE", "priceToBook", "marketCap", "dividendYield"):
            assert key in info and math.isnan(info[key])  # NaN blocks the store overlay
        # br17-007: per-share fields are on the copy's basis too, so they go with the price fields.
        for key in ("trailingEps", "bookValue"):
            assert key in info and math.isnan(info[key])
        assert info["returnOnEquity"] == 0.25 and info["payoutRatio"] == 0.4   # ratios stay

    # ---- br009: a basis change under the 25% bound ------------------------------------------
    @staticmethod
    def _seed_calendar(rows):
        """Store today's split calendar the way the live path does (disk copy, read without a fetch)."""
        from zoneinfo import ZoneInfo

        from data import split_calendar as sc

        today = datetime.now(ZoneInfo("America/New_York")).date()
        sc._write_disk(today, sc.window_start(today), rows)
        return today

    @staticmethod
    def _row(today, days_ago):
        return {"symbol": "AAA", "date": (today - timedelta(days=days_ago)).isoformat(), "ratio": 1.25}

    def _assert_dropped(self, fill):
        info = fill["info"]
        assert info["_stale_price_basis"] == "dropped"
        for key in ("trailingPE", "priceToBook", "marketCap", "dividendYield", "trailingEps", "bookValue"):
            assert math.isnan(info[key]), key

    def test_br009_5_4_split_since_the_copy_was_priced_is_dropped(self):
        today = self._seed_calendar([])
        self._seed_calendar([self._row(today, 1)])
        self._assert_dropped(self._fill(80.0, age_days=3))        # -20%: inside the old bound

    def test_br009_known_empty_calendar_still_restamps_a_twenty_percent_fall(self):
        self._seed_calendar([])
        info = self._fill(80.0, age_days=3)["info"]
        assert info["_stale_price_basis"] == "restamped"
        assert info["trailingPE"] == pytest.approx(16.0)

    def test_br009_ex_date_before_the_copy_was_priced_is_ignored(self):
        today = self._seed_calendar([])
        self._seed_calendar([self._row(today, 5)])
        assert self._fill(80.0, age_days=3)["info"]["_stale_price_basis"] == "restamped"

    def test_br009_unknown_calendar_drops_a_fall_but_restamps_a_rise(self):
        self._assert_dropped(self._fill(90.0, age_days=3))
        info = self._fill(110.0, age_days=3)["info"]
        assert info["_stale_price_basis"] == "restamped" and info["trailingPE"] == pytest.approx(22.0)

    def test_br009_the_fill_never_fetches_the_calendar(self, monkeypatch):
        from data import fmp_client

        calls = []
        monkeypatch.setattr(fmp_client, "splits_calendar", lambda a, b: calls.append((a, b)) or [], raising=False)
        self._assert_dropped(self._fill(90.0, age_days=3))        # unknown calendar: dropped, not fetched
        assert calls == []

    def test_br17_007_split_fill_has_nan_per_share_fields_and_graham_awards_nothing(self, disable_historical_store):
        """Batch review 17 br007: after a 2:1 split the price halves but the copy's EPS/book are on the
        old per-share basis. The restamp gave up (basis dropped) yet kept them, so graham_value scored old
        EPS/book against the new price and could award "undervalued". They are NaN now."""
        from dto_models import FundamentalDataDTO
        from processing_engine import ProcessingEngine

        payload = _payload("AAA", price=100.0)
        payload.update({"trailingEps": 10.0, "bookValue": 40.0, "forwardEps": 11.0, "dividendRate": 2.0,
                        "trailingAnnualDividendRate": 2.0, "lastDividendValue": 0.5})
        _write_disk("AAA", payload, time.time() - 60)
        fill = ff.last_known_good_fills(["AAA"], max_age_days=4, tech_raw={"AAA": _bars(50.0)})["AAA"]
        info = fill["info"]
        assert info["_stale_price_basis"] == "dropped"
        for key in ("trailingEps", "bookValue", "forwardEps", "dividendRate",
                    "trailingAnnualDividendRate", "lastDividendValue"):
            assert key in info and math.isnan(info[key]), key      # present-as-NaN: the overlay cannot refill
        # A per-share key the copy never had is not invented.
        payload2 = _payload("BBB", price=100.0)
        _write_disk("BBB", payload2, time.time() - 60)
        info2 = ff.last_known_good_fills(["BBB"], max_age_days=4, tech_raw={"BBB": _bars(50.0)})["BBB"]["info"]
        assert "forwardEps" not in info2 and "dividendRate" not in info2
        # Per-share dividend history is on an unknown basis too.
        assert isinstance(fill["dividends"], pd.Series) and fill["dividends"].empty
        # The graham path: old EPS 10 / book 40 -> Graham number ~94.9 > the new price 50 (undervalued)
        # before the fix; unmeasurable now, so no +10 and a NaN "Graham Num".
        dto = FundamentalDataDTO.from_raw_dict("AAA", info, dividends=fill["dividends"])
        pe = ProcessingEngine()
        metrics = pe.calculate_fundamental_metrics({"AAA": dto})["AAA"]
        assert "Graham Num" in metrics and math.isnan(metrics["Graham Num"])

    def test_br17_007_restamped_fill_keeps_per_share_fields_and_dividend_history(self):
        fill = self._fill(110.0)
        assert fill["info"]["_stale_price_basis"] == "restamped"
        assert fill["info"]["trailingEps"] == 5.0 and fill["info"]["bookValue"] == 20.0
        assert len(fill["dividends"]) == 2

    def test_decision_price_is_todays_technical_close(self, disable_historical_store):
        from dto_models import FundamentalDataDTO
        from processing_engine import ProcessingEngine

        fill = self._fill(110.0)
        dto = FundamentalDataDTO.from_raw_dict("AAA", fill["info"], dividends=fill["dividends"])
        assert dto.price is None or not (dto.price > 0)
        pe = ProcessingEngine()
        fund_metrics = pe.calculate_fundamental_metrics({"AAA": dto})
        assert math.isnan(fund_metrics["AAA"]["Price_Fund"])
        dash = pe.compile_dashboard({"AAA": {"Price_Tech": 110.0}}, fund_metrics, {})
        assert float(dash.loc[dash["Symbol"] == "AAA", "Price"].iloc[0]) == 110.0

    def test_age_limit_is_et_calendar_days(self):
        now = datetime(2026, 12, 3, 9, 0, tzinfo=timezone.utc)  # 04:00 ET Dec 3
        # 4 ET days back (Nov 29 ET) accepted, 5 (Nov 28 ET) not
        ok = datetime(2026, 11, 29, 23, 0, tzinfo=timezone.utc).timestamp()   # 18:00 ET Nov 29
        too_old = datetime(2026, 11, 29, 3, 0, tzinfo=timezone.utc).timestamp()  # 22:00 ET Nov 28
        _write_disk("OK1", _payload("OK1"), ok)
        _write_disk("OLD", _payload("OLD"), too_old)
        out = ff.last_known_good_fills(["OK1", "OLD"], max_age_days=4, now_utc=now)
        assert set(out) == {"OK1"}

    def test_zero_or_negative_days_returns_nothing(self):
        _write_disk("AAA", _payload("AAA"), time.time() - 60)
        assert ff.last_known_good_fills(["AAA"], max_age_days=0) == {}


# --------------------------------------------------------------------------- #
# fundamentals_history fallback
# --------------------------------------------------------------------------- #
class TestHistoryFallback:
    def _seed(self, sym, *, source="fmp", days_ago=1):
        store = HistoricalStore()
        raw = _payload(sym)
        store._upsert_fundamentals(sym, {"pe_ratio": 20.0}, raw, source=source)
        fetched = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
        with store._lock:
            conn = store._get_conn()
            conn.execute(
                "UPDATE fundamentals_history SET fetched_at = ? WHERE symbol = ?", (fetched, sym),
            )
            conn.commit()
        return store

    def test_disk_missing_falls_back_to_history_and_drops_dividends_string(self):
        self._seed("HHH")
        out = ff.last_known_good_fills(["HHH"], max_age_days=4, tech_raw={"HHH": _bars(100.0)})
        fill = out["HHH"]
        assert fill["source"] == "fundamentals_history"
        assert fill["info"]["_stale_source"] == "fundamentals_history"
        assert "_dividends_series" not in fill["info"]
        assert isinstance(fill["dividends"], pd.Series) and fill["dividends"].empty
        assert "currentPrice" not in fill["info"]
        assert fill["info"]["trailingPE"] == pytest.approx(20.0)

    def test_history_row_too_old_or_point_in_time_is_skipped(self):
        self._seed("OLD", days_ago=8)
        self._seed("PIT", source="edgar", days_ago=0)
        assert ff.last_known_good_fills(["OLD", "PIT"], max_age_days=4) == {}

    def test_fill_writes_nothing(self):
        store = self._seed("HHH")
        _write_disk("DDD", _payload("DDD"), time.time() - 60)
        disk_before = {p.name: p.stat().st_mtime_ns for p in md._fund_disk_dir().glob("*.json")}
        with store._lock:
            rows_before = store._get_conn().execute(
                "SELECT COUNT(*) FROM fundamentals_history").fetchone()[0]
        out = ff.last_known_good_fills(["HHH", "DDD"], max_age_days=4)
        assert set(out) == {"HHH", "DDD"}
        disk_after = {p.name: p.stat().st_mtime_ns for p in md._fund_disk_dir().glob("*.json")}
        with store._lock:
            rows_after = store._get_conn().execute(
                "SELECT COUNT(*) FROM fundamentals_history").fetchone()[0]
        assert disk_after == disk_before and rows_after == rows_before


# --------------------------------------------------------------------------- #
# AsyncDataFetchStep disclosure
# --------------------------------------------------------------------------- #
class TestStepDisclosure:
    def _drive(self, monkeypatch, tmp_path, entry):
        from unittest import mock

        from pipeline.production_steps import AsyncDataFetchStep
        from tests.test_production_steps_universe import (
            _inactive_kill_switch, _make_ctx, _set_universe_inputs, _snapshot,
        )

        monkeypatch.setattr("settings.settings.DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT", True, raising=False)
        monkeypatch.setattr("pipeline.advisory_inputs._open_pipeline_paper_symbols", lambda: set())
        ctx = _make_ctx()
        ctx.watchlist_file = _set_universe_inputs(
            watchlist_file_tickers=["AAPL"], tmp_path=tmp_path, monkeypatch=monkeypatch,
        )

        async def _fetch(de, tickers, *, required_symbols=None, partial_report=None):
            partial_report["Fundamentals"] = dict(entry)
            return {}, {}, {t: _bars() for t in tickers}

        with mock.patch("main_orchestrator.fetch_account_snapshot", return_value=_snapshot(("MSFT",))), \
             mock.patch("main_orchestrator.fetch_all_data_async", _fetch), \
             mock.patch("main_orchestrator.GlobalKillSwitch", lambda *a, **k: _inactive_kill_switch()), \
             mock.patch("main_orchestrator._mark_data_refreshed", lambda: None):
            asyncio.run(AsyncDataFetchStep().run(ctx))
        return ctx

    def test_salvaged_batch_with_fills_is_disclosed(self, monkeypatch, tmp_path):
        entry = {"kept": 7, "requested": 10, "coverage": 1.0, "missing_required": [],
                 "required_no_data": [], "salvaged": True, "filled": 3,
                 "filled_oldest_as_of": "2026-12-02T23:00:00+00:00", "absent": 0}
        ctx = self._drive(monkeypatch, tmp_path, entry)
        out = ctx.context_extras["data_fetch_fundamentals"]
        assert out["fresh"] == 7 and out["filled"] == 3 and out["discarded"] is False
        assert out["filled_oldest_as_of"] == "2026-12-02T23:00:00+00:00"
        assert ctx.context_extras["universe_funnel"]["fundamentals_fetch"] == out

    def test_discarded_batch_is_disclosed(self, monkeypatch, tmp_path):
        entry = {"kept": 7, "requested": 10, "coverage": 0.7, "missing_required": [],
                 "required_no_data": [], "salvaged": False}
        ctx = self._drive(monkeypatch, tmp_path, entry)
        out = ctx.context_extras["universe_funnel"]["fundamentals_fetch"]
        assert out["discarded"] is True and out["fresh"] == 7 and out["filled"] == 0
        # a discarded batch is not a salvaged partial
        assert "Fundamentals" not in ctx.context_extras.get("data_fetch_partial", {})


# --------------------------------------------------------------------------- #
# defaults
# --------------------------------------------------------------------------- #
class TestDefaults:
    def test_static_ttl_default_is_three_days(self):
        from settings import Settings

        assert Settings.model_fields["FUNDAMENTALS_STATIC_TTL_SECONDS"].default == 259_200

    def test_stale_fallback_default_is_four_days(self):
        from settings import Settings

        assert Settings.model_fields["FUNDAMENTALS_STALE_FALLBACK_MAX_DAYS"].default == 4
