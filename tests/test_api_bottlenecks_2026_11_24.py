"""API-process bottleneck fixes (2026-11-24).

1. Blocking calls in ``async def`` handlers run through ``asyncio.to_thread``:
   ``GET /metrics/sentiment/{symbol}`` (bar fetch + GJR-GARCH fit) and
   ``POST /data/sync`` (account snapshot + state snapshot read).
2. ``compose_retrospectives_batch`` fetches bars once per distinct symbol and
   reuses one in-memory evaluation store, with output identical to the
   per-trade path.
3. ``shared/api_bar_cache.py``: per-(symbol, lookback, ET date) TTL cache.
4. ``pilots/observability.py``: tail-read of the risk-gate block log, one
   ``account_snapshot_history()`` per summary build, 10 s payload cache.
5. ``pilots/scoring.load_snapshot``: (path, mtime_ns, size, inode) cache.
"""
from __future__ import annotations

import asyncio
import json
import threading
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from settings import settings
from shared import api_bar_cache
from pilots import observability as obs
from pilots import scoring


@pytest.fixture(autouse=True)
def _reset_new_caches():
    api_bar_cache.reset_api_bar_cache()
    obs.reset_observability_summary_cache()
    scoring.reset_snapshot_cache()
    yield
    api_bar_cache.reset_api_bar_cache()
    obs.reset_observability_summary_cache()
    scoring.reset_snapshot_cache()


def _bars(n: int = 300, start: str = "2025-01-01") -> pd.DataFrame:
    idx = pd.date_range(start, periods=n, freq="D")
    base = pd.Series(range(n), index=idx, dtype=float)
    close = 100.0 + (base % 17) - (base % 5) * 0.7
    return pd.DataFrame(
        {
            "Open": close,
            "High": close + 2.0 + (base % 3),
            "Low": close - 2.0 - (base % 4),
            "Close": close,
            "Volume": 1000.0,
        },
        index=idx,
    )


# ---------------------------------------------------------------------------
# 1. to_thread in async handlers
# ---------------------------------------------------------------------------


class TestAsyncHandlersDoNotBlockTheLoop:
    def test_get_sentiment_fetches_bars_and_fits_garch_off_the_loop(self, monkeypatch):
        from api import metrics_api

        loop_thread = threading.get_ident()
        seen = {}

        def _fake_fetch(symbol, lookback):
            seen["bars"] = threading.get_ident()
            return _bars(260)

        class _Result:
            def __init__(self, persistence):
                self.ticker = "AAPL"
                self.date = datetime(2026, 11, 24)
                self.sentiment_score = None
                self.sentiment_intensity = None
                self.credibility_score = None
                self.volatility_persistence = persistence
                self.source = "unavailable"

        class _Engine:
            def compute_asymmetric_volatility(self, returns):
                seen["garch"] = threading.get_ident()
                return (0.1, 0.93, 0.2)

            async def get_live_sentiment(self, ticker, date, returns):
                # The real engine calls its own fit inline; it must get the
                # finished off-loop fit, not run another one on the loop.
                seen["inline_fit_thread"] = None
                _g, persistence, _v = self.compute_asymmetric_volatility(returns)
                return _Result(persistence)

        monkeypatch.setattr(metrics_api, "_fetch_bars", _fake_fetch)
        monkeypatch.setattr(metrics_api, "SentimentRiskEngine", _Engine)
        monkeypatch.setattr(
            metrics_api,
            "get_symbol_news_catalyst_details",
            lambda s: {"headlines": [], "earnings_catalyst": None, "provider_used": "none"},
        )
        monkeypatch.setattr(metrics_api, "load_snapshot", lambda: None)

        out = asyncio.run(metrics_api.get_sentiment("aapl"))

        assert seen["bars"] != loop_thread
        assert seen["garch"] != loop_thread
        assert out["volatility_persistence"] == 0.93
        assert out["ticker"] == "AAPL"

    def test_get_sentiment_garch_result_matches_inline_fit(self, monkeypatch):
        """The real engine's persistence through the off-loop path equals a
        direct inline fit on the same returns."""
        from api import metrics_api
        from sentiment_risk_engine import SentimentRiskEngine

        bars = _bars(260)
        monkeypatch.setattr(metrics_api, "_fetch_bars", lambda s, n: bars)
        monkeypatch.setattr(
            metrics_api,
            "get_symbol_news_catalyst_details",
            lambda s: {"headlines": [], "earnings_catalyst": None, "provider_used": "none"},
        )
        monkeypatch.setattr(metrics_api, "load_snapshot", lambda: None)

        async def _no_agent(ticker):
            return {}

        import engine.agent_sentiment as agent_mod

        monkeypatch.setattr(agent_mod, "analyze_sentiment", _no_agent)
        out = asyncio.run(metrics_api.get_sentiment("AAPL"))
        returns = bars["Close"].pct_change().dropna()
        _g, expected, _v = SentimentRiskEngine().compute_asymmetric_volatility(returns)
        if expected is None:
            assert out["volatility_persistence"] is None
        else:
            assert out["volatility_persistence"] == pytest.approx(expected, abs=0, rel=0)

    def test_post_data_sync_runs_snapshot_reads_off_the_loop(self, monkeypatch):
        from api import data_api

        loop_thread = threading.get_ident()
        seen = {}

        def _fake_account_snapshot(force=False, allow_live_fetch=True):
            # allow_live_fetch=False since the 2026-11 safety sweep (sw152).
            seen["account"] = (threading.get_ident(), force)
            seen["allow_live_fetch"] = allow_live_fetch
            return None

        def _fake_load_snapshot():
            seen["snapshot"] = threading.get_ident()
            return {"signals": [{"symbol": "AAPL"}]}

        class _Report:
            symbols = {"AAPL": object()}

            def to_dict(self):
                return {"symbols": ["AAPL"]}

        async def _fake_sync(snapshot, *, forecast_symbols, persist_default_tickers):
            seen["forecast_symbols"] = list(forecast_symbols)
            return _Report()

        monkeypatch.setattr(data_api, "fetch_account_snapshot", _fake_account_snapshot)
        monkeypatch.setattr(data_api, "load_snapshot", _fake_load_snapshot)
        monkeypatch.setattr(data_api, "async_sync_now", _fake_sync)

        out = asyncio.run(data_api.post_data_sync())

        assert seen["account"][0] != loop_thread
        assert seen["account"][1] is False  # never force=True
        assert seen["allow_live_fetch"] is False  # cache only, never a login
        assert seen["snapshot"] != loop_thread
        assert seen["forecast_symbols"] == ["AAPL"]
        assert out["default_tickers"] == ["AAPL"]


# ---------------------------------------------------------------------------
# 2. Retrospective batch == per-trade, one bar fetch per symbol
# ---------------------------------------------------------------------------


class _CountingHistoricalStore:
    def __init__(self, frames):
        self.frames = frames
        self.calls = []

    def get_bars(self, symbol, lookback_days=504, **kwargs):
        self.calls.append(symbol)
        return self.frames.get(symbol, pd.DataFrame()).copy()


def _seed_trades(paper_store):
    from data.paper_account_store import PaperClosedTrade, session_scope

    base = datetime(2026, 3, 2)
    specs = [
        (501, "AAPL", "BUY", 0, 4, 110.0, 112.0),
        (502, "AAPL", "BUY", 6, 9, 104.0, 103.0),
        (503, "MSFT", "BUY", 3, 8, 108.0, 111.0),
        (504, "TSLA", "SELL", 1, 5, 109.0, 105.0),
        (505, "AAPL", "BUY", 12, 15, 101.0, 106.0),
        (506, "NOBARS", "BUY", 2, 4, 50.0, 51.0),
    ]
    with session_scope(paper_store.Session) as session:
        for tid, sym, side, d0, d1, ep, xp in specs:
            session.add(PaperClosedTrade(
                trade_id=tid,
                symbol=sym,
                strategy_id="main_pipeline",
                side=side,
                qty=10.0,
                entry_ts=base + timedelta(days=d0),
                entry_price=ep,
                exit_ts=base + timedelta(days=d1),
                exit_price=xp,
                commission=0.0,
                realized_pnl=(xp - ep) * 10.0,
                realized_pnl_pct=(xp - ep) / ep,
                holding_period_days=float(d1 - d0),
                close_reason="close",
            ))
    return [s[0] for s in specs]


class TestRetrospectiveBatchPrefetch:
    def _composer(self, db_url, store):
        from data.paper_account_store import PaperAccountStore
        from evaluation_engine import EvaluationEngine
        from pilots.retrospective_composer import RetrospectiveComposer
        from transactions_store import TransactionsStore

        return RetrospectiveComposer(
            paper_store=PaperAccountStore(db_url=db_url),
            transactions_store=TransactionsStore(db_url=db_url),
            evaluation_engine=EvaluationEngine(),
            historical_store=store,
            db_url=db_url,
        )

    def test_batch_matches_per_trade_with_one_fetch_per_symbol(self, tmp_path, monkeypatch):
        import transactions_store as ts_mod

        db_url = f"sqlite:///{tmp_path / 'retro.db'}"
        frames = {
            "AAPL": _bars(60, "2026-02-20"),
            "MSFT": _bars(60, "2026-02-20"),
            "TSLA": _bars(60, "2026-02-20"),
        }
        batch_store = _CountingHistoricalStore(frames)
        composer = self._composer(db_url, batch_store)
        trade_ids = _seed_trades(composer.paper_store)

        memory_stores = []
        real_cls = ts_mod.TransactionsStore

        class _CountingTS(real_cls):
            def __init__(self, db_url=None, **kw):
                if db_url == "sqlite:///:memory:":
                    memory_stores.append(self)
                super().__init__(db_url=db_url, **kw)

        monkeypatch.setattr(ts_mod, "TransactionsStore", _CountingTS)
        batch = composer.compose_retrospectives_batch(limit=100)
        n_batch_memory_stores = len(memory_stores)

        per_store = _CountingHistoricalStore(frames)
        per_composer = self._composer(db_url, per_store)
        memory_stores.clear()
        per_trade = {tid: per_composer.compose_trade_retrospective(tid) for tid in trade_ids}

        assert len(batch) == len(trade_ids)
        for rec in batch:
            assert rec == per_trade[rec["trade_id"]]
        # Measured, not vacuous: real excursions came out of the shared path.
        statuses = {rec["trade_id"]: rec["excursion"]["status"] for rec in batch}
        assert statuses[501] == "available"
        assert statuses[504] == "available"
        assert statuses[506] == "evaluation data unavailable"

        assert sorted(batch_store.calls) == ["AAPL", "MSFT", "NOBARS", "TSLA"]
        assert len(per_store.calls) == len(trade_ids)
        assert n_batch_memory_stores == 1
        assert len(memory_stores) == len(trade_ids)

    def test_shared_iso_store_holds_only_the_current_trade(self, tmp_path):
        """Trades of one symbol never see each other's rows in the reused
        store (the collision class the isolated store exists for)."""
        db_url = f"sqlite:///{tmp_path / 'retro.db'}"
        frames = {"AAPL": _bars(60, "2026-02-20")}
        composer = self._composer(db_url, _CountingHistoricalStore(frames))
        _seed_trades(composer.paper_store)
        batch = {r["trade_id"]: r for r in composer.compose_retrospectives_batch(symbol="AAPL")}
        single = self._composer(db_url, _CountingHistoricalStore(frames))
        for tid in (501, 502, 505):
            assert batch[tid]["excursion"] == single.compose_trade_retrospective(tid)["excursion"]
        assert batch[501]["excursion"]["mfe"] != batch[505]["excursion"]["mfe"]


# ---------------------------------------------------------------------------
# 3. API bar cache
# ---------------------------------------------------------------------------


class TestApiBarCache:
    def test_hit_returns_copy_and_skips_fetch(self, monkeypatch):
        monkeypatch.setattr(settings, "API_BAR_CACHE_TTL_SECONDS", 900)
        calls = []
        frame = _bars(10)

        def _fetch():
            calls.append(1)
            return frame

        first = api_bar_cache.get_bars_cached("aapl", 252, _fetch)
        second = api_bar_cache.get_bars_cached("AAPL", 252, _fetch)
        assert len(calls) == 1
        pd.testing.assert_frame_equal(first, second)
        second.loc[second.index[0], "Close"] = -1.0
        third = api_bar_cache.get_bars_cached("AAPL", 252, _fetch)
        assert third.loc[third.index[0], "Close"] == frame.loc[frame.index[0], "Close"]

    def test_lookback_is_part_of_the_key(self, monkeypatch):
        monkeypatch.setattr(settings, "API_BAR_CACHE_TTL_SECONDS", 900)
        calls = []

        def _fetch():
            calls.append(1)
            return _bars(5)

        api_bar_cache.get_bars_cached("AAPL", 252, _fetch)
        api_bar_cache.get_bars_cached("AAPL", 504, _fetch)
        assert len(calls) == 2

    def test_entry_expires_after_ttl(self, monkeypatch):
        monkeypatch.setattr(settings, "API_BAR_CACHE_TTL_SECONDS", 900)
        clock = [1000.0]
        monkeypatch.setattr(api_bar_cache.time, "monotonic", lambda: clock[0])
        calls = []

        def _fetch():
            calls.append(1)
            return _bars(5)

        api_bar_cache.get_bars_cached("AAPL", 252, _fetch)
        clock[0] += 899.0
        api_bar_cache.get_bars_cached("AAPL", 252, _fetch)
        assert len(calls) == 1
        clock[0] += 2.0
        api_bar_cache.get_bars_cached("AAPL", 252, _fetch)
        assert len(calls) == 2

    def test_new_et_date_misses(self, monkeypatch):
        monkeypatch.setattr(settings, "API_BAR_CACHE_TTL_SECONDS", 900)
        day = ["2026-11-24"]
        monkeypatch.setattr(api_bar_cache, "_et_date", lambda: day[0])
        calls = []

        def _fetch():
            calls.append(1)
            return _bars(5)

        api_bar_cache.get_bars_cached("AAPL", 252, _fetch)
        day[0] = "2026-11-25"
        api_bar_cache.get_bars_cached("AAPL", 252, _fetch)
        assert len(calls) == 2

    @pytest.mark.parametrize("bad", [None, pd.DataFrame()])
    def test_empty_or_none_is_not_cached(self, monkeypatch, bad):
        monkeypatch.setattr(settings, "API_BAR_CACHE_TTL_SECONDS", 900)
        calls = []

        def _fetch():
            calls.append(1)
            return bad

        assert api_bar_cache.get_bars_cached("AAPL", 252, _fetch) is bad
        api_bar_cache.get_bars_cached("AAPL", 252, _fetch)
        assert len(calls) == 2
        assert api_bar_cache.api_bar_cache_size() == 0

    def test_failed_fetch_propagates_and_is_not_cached(self, monkeypatch):
        monkeypatch.setattr(settings, "API_BAR_CACHE_TTL_SECONDS", 900)

        def _boom():
            raise RuntimeError("provider down")

        with pytest.raises(RuntimeError):
            api_bar_cache.get_bars_cached("AAPL", 252, _boom)
        assert api_bar_cache.api_bar_cache_size() == 0

    def test_stale_frame_is_not_cached(self, monkeypatch):
        from data.historical_store import STALE_BARS_ATTR

        monkeypatch.setattr(settings, "API_BAR_CACHE_TTL_SECONDS", 900)
        stale = _bars(5)
        stale.attrs[STALE_BARS_ATTR] = "2026-11-20"
        calls = []

        def _fetch():
            calls.append(1)
            return stale

        api_bar_cache.get_bars_cached("AAPL", 252, _fetch)
        api_bar_cache.get_bars_cached("AAPL", 252, _fetch)
        assert len(calls) == 2

    def test_zero_ttl_disables(self, monkeypatch):
        monkeypatch.setattr(settings, "API_BAR_CACHE_TTL_SECONDS", 0)
        calls = []

        def _fetch():
            calls.append(1)
            return _bars(5)

        api_bar_cache.get_bars_cached("AAPL", 252, _fetch)
        api_bar_cache.get_bars_cached("AAPL", 252, _fetch)
        assert len(calls) == 2

    def test_metrics_api_fetch_bars_uses_cache(self, monkeypatch):
        from api import metrics_api

        monkeypatch.setattr(settings, "API_BAR_CACHE_TTL_SECONDS", 900)
        calls = []

        class _Store:
            def __init__(self, readonly=False):
                assert readonly is True

            def get_bars(self, symbol, lookback_days, provider=None):
                calls.append((symbol, lookback_days))
                return _bars(5)

        monkeypatch.setattr(metrics_api, "HistoricalStore", _Store)
        monkeypatch.setattr(metrics_api, "get_provider", lambda: object())
        assert metrics_api._fetch_bars("AAPL", 252) is not None
        assert metrics_api._fetch_bars("AAPL", 252) is not None
        assert calls == [("AAPL", 252)]

    def test_data_api_bars_endpoint_uses_cache(self, monkeypatch):
        from api import data_api

        monkeypatch.setattr(settings, "API_BAR_CACHE_TTL_SECONDS", 900)
        calls = []

        class _Store:
            def __init__(self, readonly=False):
                assert readonly is True

            def get_bars(self, symbol, lookback_days, provider=None):
                calls.append(symbol)
                return _bars(3)

        monkeypatch.setattr(data_api, "HistoricalStore", _Store)
        monkeypatch.setattr(data_api, "get_provider", lambda: object())
        first = data_api.get_bars("aapl", lookback_days=252)
        second = data_api.get_bars("AAPL", lookback_days=252)
        assert first == second and len(first) == 3
        assert calls == ["AAPL"]


    def test_partial_last_bar_frame_is_not_cached(self, monkeypatch):
        from data.historical_store import PARTIAL_BAR_ATTR

        monkeypatch.setattr(settings, "API_BAR_CACHE_TTL_SECONDS", 900)
        partial = _bars(5)
        partial.attrs[PARTIAL_BAR_ATTR] = "2026-11-24"
        calls = []

        def _fetch():
            calls.append(1)
            return partial

        api_bar_cache.get_bars_cached("AAPL", 252, _fetch)
        api_bar_cache.get_bars_cached("AAPL", 252, _fetch)
        assert len(calls) == 2
        assert api_bar_cache.api_bar_cache_size() == 0

    def test_invalidate_symbol_drops_only_that_symbol(self, monkeypatch):
        monkeypatch.setattr(settings, "API_BAR_CACHE_TTL_SECONDS", 900)
        calls = []

        def _fetch():
            calls.append(1)
            return _bars(5)

        api_bar_cache.get_bars_cached("AAPL", 252, _fetch)
        api_bar_cache.get_bars_cached("AAPL", 504, _fetch)
        api_bar_cache.get_bars_cached("MSFT", 252, _fetch)
        assert api_bar_cache.invalidate_symbol("aapl") == 2
        assert api_bar_cache.api_bar_cache_size() == 1
        api_bar_cache.get_bars_cached("AAPL", 252, _fetch)
        api_bar_cache.get_bars_cached("MSFT", 252, _fetch)
        assert len(calls) == 4  # AAPL refetched, MSFT still a hit

    def test_fetch_in_flight_during_invalidation_is_not_cached(self, monkeypatch):
        monkeypatch.setattr(settings, "API_BAR_CACHE_TTL_SECONDS", 900)
        calls = []

        def _fetch_then_write_lands():
            calls.append(1)
            api_bar_cache.invalidate_symbol("AAPL")  # a backfill finished mid-fetch
            return _bars(5)

        api_bar_cache.get_bars_cached("AAPL", 252, _fetch_then_write_lands)
        assert api_bar_cache.api_bar_cache_size() == 0

    def test_concurrent_misses_share_one_fetch(self, monkeypatch):
        monkeypatch.setattr(settings, "API_BAR_CACHE_TTL_SECONDS", 900)
        calls = []
        release = threading.Event()
        started = threading.Event()

        def _slow_fetch():
            calls.append(1)
            started.set()
            release.wait(5)
            return _bars(5)

        results = []

        def _reader():
            results.append(api_bar_cache.get_bars_cached("AAPL", 252, _slow_fetch))

        threads = [threading.Thread(target=_reader) for _ in range(5)]
        threads[0].start()
        assert started.wait(5)
        for t in threads[1:]:
            t.start()
        release.set()
        for t in threads:
            t.join(10)
        assert len(calls) == 1
        assert len(results) == 5 and all(len(r) == 5 for r in results)

    def test_follower_fetches_itself_when_leader_fails(self, monkeypatch):
        monkeypatch.setattr(settings, "API_BAR_CACHE_TTL_SECONDS", 900)
        started = threading.Event()
        release = threading.Event()
        calls = []

        def _fetch():
            calls.append(1)
            if len(calls) == 1:
                started.set()
                release.wait(5)
                raise RuntimeError("provider down")
            return _bars(5)

        errors, results = [], []

        def _leader():
            try:
                api_bar_cache.get_bars_cached("AAPL", 252, _fetch)
            except RuntimeError as exc:
                errors.append(exc)

        t1 = threading.Thread(target=_leader)
        t1.start()
        assert started.wait(5)
        t2 = threading.Thread(
            target=lambda: results.append(api_bar_cache.get_bars_cached("AAPL", 252, _fetch))
        )
        t2.start()
        release.set()
        t1.join(10)
        t2.join(10)
        assert len(errors) == 1
        assert len(results) == 1 and len(results[0]) == 5
        assert len(calls) == 2

    def test_backfill_endpoint_invalidates_cached_bars(self, monkeypatch):
        from api import data_api

        monkeypatch.setattr(settings, "API_BAR_CACHE_TTL_SECONDS", 900)
        reads = []

        class _Store:
            def __init__(self, readonly=False):
                self.readonly = readonly

            def get_bars(self, symbol, lookback_days, provider=None):
                if self.readonly:
                    reads.append(symbol)
                return _bars(3 if len(reads) <= 1 else 4)

        monkeypatch.setattr(data_api, "HistoricalStore", _Store)
        monkeypatch.setattr(data_api, "get_provider", lambda: object())
        assert len(data_api.get_bars("AAPL", lookback_days=252)) == 3
        assert len(data_api.get_bars("AAPL", lookback_days=252)) == 3
        assert reads == ["AAPL"]
        out = data_api.trigger_symbol_backfill("aapl")
        assert out["status"] == "ok"
        assert len(data_api.get_bars("AAPL", lookback_days=252)) == 4
        assert reads == ["AAPL", "AAPL"]

    def test_empty_backfill_does_not_invalidate(self, monkeypatch):
        from api import data_api

        monkeypatch.setattr(settings, "API_BAR_CACHE_TTL_SECONDS", 900)
        api_bar_cache.get_bars_cached("AAPL", 252, lambda: _bars(3))

        class _Store:
            def __init__(self, readonly=False):
                pass

            def get_bars(self, symbol, lookback_days, provider=None):
                return pd.DataFrame()

        monkeypatch.setattr(data_api, "HistoricalStore", _Store)
        monkeypatch.setattr(data_api, "get_provider", lambda: object())
        assert data_api.trigger_symbol_backfill("AAPL")["status"] == "no_data"
        assert api_bar_cache.api_bar_cache_size() == 1


# ---------------------------------------------------------------------------
# 4. Observability summary
# ---------------------------------------------------------------------------


def _old_tail(path, n):
    return path.read_text(encoding="utf-8").strip().splitlines()[-n:]


class TestRiskGateTailRead:
    @pytest.mark.parametrize(
        "content",
        [
            "".join(json.dumps({"i": i}) + "\n" for i in range(250)),
            "".join(json.dumps({"i": i}) + "\n" for i in range(250)).rstrip("\n"),
            "".join(json.dumps({"i": i}) + "\n" for i in range(7)),
            "\n\n  " + "".join(json.dumps({"i": i}) + "\n" for i in range(3)) + "\n\n",
            "".join((json.dumps({"i": i}) + ("\n\n" if i % 9 == 0 else "\n")) for i in range(180)),
            "".join(json.dumps({"i": i, "s": "é✓"}) + "\r\n" for i in range(150)),
            "not json\n" + "".join(json.dumps({"i": i}) + "\n" for i in range(120)) + "{broken\n",
            "",
            "   \n\n",
        ],
    )
    @pytest.mark.parametrize("block", [16, 1024, 64 * 1024])
    def test_tail_matches_whole_file_read(self, tmp_path, monkeypatch, content, block):
        monkeypatch.setattr(obs, "_TAIL_INITIAL_BLOCK_BYTES", block)
        p = tmp_path / "risk_gate_blocks.jsonl"
        p.write_bytes(content.encode("utf-8"))
        assert obs._tail_lines(p, 100) == _old_tail(p, 100)

    def test_block_log_payload_is_the_last_100_newest_first(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        lines = [json.dumps({"i": i}) for i in range(130)]
        (tmp_path / "risk_gate_blocks.jsonl").write_text("\n".join(lines), encoding="utf-8")
        out = obs.risk_gate_block_log()
        assert out["count"] == 100
        assert out["entries"][0] == {"i": 129}
        assert out["entries"][-1] == {"i": 30}
        assert out["reason"] is None

    def test_short_file_returns_every_row(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        (tmp_path / "risk_gate_blocks.jsonl").write_text(
            json.dumps({"i": 1}) + "\n" + json.dumps({"i": 2}) + "\n", encoding="utf-8"
        )
        out = obs.risk_gate_block_log()
        assert out["entries"] == [{"i": 2}, {"i": 1}]

    def test_tail_read_does_not_read_the_whole_file(self, tmp_path, monkeypatch):
        p = tmp_path / "big.jsonl"
        p.write_text("".join(json.dumps({"i": i}) + "\n" for i in range(50_000)), encoding="utf-8")
        size = p.stat().st_size
        read_sizes = []
        import builtins

        real_open = builtins.open

        def _spy_open(*a, **k):
            fh = real_open(*a, **k)
            real_read = fh.read

            def _read(n=-1):
                data = real_read(n)
                read_sizes.append(len(data))
                return data

            fh.read = _read
            return fh

        monkeypatch.setattr(builtins, "open", _spy_open)
        lines = obs._tail_lines(p, 100)
        monkeypatch.setattr(builtins, "open", real_open)
        assert lines == _old_tail(p, 100)
        assert sum(read_sizes) <= 2 * obs._TAIL_INITIAL_BLOCK_BYTES < size // 4


class _FakeHistoricalStore:
    history_calls = 0

    def __init__(self, readonly=False):
        pass

    def account_snapshot_history(self):
        type(self).history_calls += 1
        now = datetime(2026, 11, 1, tzinfo=timezone.utc)
        return pd.DataFrame({
            "fetched_at": [now + timedelta(days=i) for i in range(25)],
            "total_equity": [10_000.0 + 13.0 * i - (i % 4) * 9.0 for i in range(25)],
        })

    def latest_account_snapshot(self):
        return None


class TestObservabilitySummary:
    @pytest.fixture
    def fake_store(self, monkeypatch):
        import data.historical_store as hs

        _FakeHistoricalStore.history_calls = 0
        monkeypatch.setattr(hs, "HistoricalStore", _FakeHistoricalStore)
        return _FakeHistoricalStore

    def test_account_history_read_once_and_sections_unchanged(self, fake_store, monkeypatch):
        monkeypatch.setattr(obs, "_SUMMARY_TTL_SECONDS", 0.0)
        payload = obs.observability_summary(snapshot=None)
        assert fake_store.history_calls == 1
        # Same sections as each standalone function (which reads it itself).
        assert payload["portfolio_risk"] == obs.portfolio_risk_metrics()
        assert payload["equity_curve"] == obs.equity_curve_with_drawdown("1Y")
        assert payload["equity_curve"]["points"]

    def test_history_failure_degrades_both_sections_like_before(self, monkeypatch):
        import data.historical_store as hs

        class _Broken(_FakeHistoricalStore):
            def account_snapshot_history(self):
                raise RuntimeError("db locked")

        monkeypatch.setattr(hs, "HistoricalStore", _Broken)
        monkeypatch.setattr(obs, "_SUMMARY_TTL_SECONDS", 0.0)
        payload = obs.observability_summary(snapshot=None)
        assert payload["portfolio_risk"] == obs._empty_portfolio_risk()
        assert payload["equity_curve"] == {
            "range": "1Y", "points": [], "reason": obs._NO_SNAPSHOTS_REASON,
        }

    def test_payload_cached_for_ten_seconds(self, fake_store, monkeypatch):
        clock = [500.0]
        monkeypatch.setattr(obs.time, "monotonic", lambda: clock[0])
        builds = []
        real_build = obs._build_observability_summary

        def _counting(*a, **k):
            builds.append(1)
            return real_build(*a, **k)

        monkeypatch.setattr(obs, "_build_observability_summary", _counting)
        snap = {"timestamp": "t1", "signals": [{"symbol": "AAPL"}]}
        first = obs.observability_summary(snapshot=snap)
        clock[0] += 9.9
        second = obs.observability_summary(snapshot=snap)
        assert len(builds) == 1
        assert first == second
        clock[0] += 0.2
        obs.observability_summary(snapshot=snap)
        assert len(builds) == 2

    def test_different_params_or_snapshot_miss(self, fake_store, monkeypatch):
        builds = []
        real_build = obs._build_observability_summary
        monkeypatch.setattr(
            obs, "_build_observability_summary",
            lambda *a, **k: builds.append(1) or real_build(*a, **k),
        )
        obs.observability_summary(snapshot={"timestamp": "t1", "signals": []})
        obs.observability_summary(snapshot={"timestamp": "t2", "signals": []})
        obs.observability_summary(snapshot={"timestamp": "t2", "signals": []}, horizon_days=10)
        obs.observability_summary(snapshot={"timestamp": "t2", "signals": []}, equity_range="1M")
        assert len(builds) == 4

    def test_caller_mutation_never_reaches_the_cache(self, fake_store):
        first = obs.observability_summary(snapshot=None)
        first["regime"]["macro_gate_writable"] = True
        first["equity_curve"]["points"].clear()
        second = obs.observability_summary(snapshot=None)
        assert "macro_gate_writable" not in second["regime"]
        assert second["equity_curve"]["points"]

    def test_two_ranges_keep_their_own_entries(self, monkeypatch):
        """Review follow-up: two clients on different equity ranges no longer
        evict each other's entry."""
        builds = []
        monkeypatch.setattr(
            obs, "_build_observability_summary",
            lambda r, h, s: builds.append(r) or {"range": r},
        )
        for _ in range(3):
            obs.observability_summary(equity_range="1Y")
            obs.observability_summary(equity_range="1M")
        assert builds == ["1Y", "1M"]

    def test_entry_count_is_bounded(self, monkeypatch):
        monkeypatch.setattr(obs, "_build_observability_summary", lambda r, h, s: {"h": h})
        for h in range(obs._SUMMARY_MAX_ENTRIES + 5):
            obs.observability_summary(horizon_days=h)
        assert len(obs._summary_cache) == obs._SUMMARY_MAX_ENTRIES

    def test_concurrent_misses_build_once(self, monkeypatch):
        builds = []
        started = threading.Event()
        release = threading.Event()

        def _slow(r, h, s):
            builds.append(1)
            started.set()
            release.wait(5)
            return {"ok": True}

        monkeypatch.setattr(obs, "_build_observability_summary", _slow)
        results = []
        threads = [
            threading.Thread(target=lambda: results.append(obs.observability_summary()))
            for _ in range(4)
        ]
        threads[0].start()
        assert started.wait(5)
        for t in threads[1:]:
            t.start()
        release.set()
        for t in threads:
            t.join(5)
        assert len(builds) == 1
        assert results == [{"ok": True}] * 4

    def test_failed_build_lets_a_waiter_retry(self, monkeypatch):
        calls = []

        def _flaky(r, h, s):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("boom")
            return {"ok": True}

        monkeypatch.setattr(obs, "_build_observability_summary", _flaky)
        with pytest.raises(RuntimeError):
            obs.observability_summary()
        assert obs._summary_inflight == {}
        assert obs.observability_summary() == {"ok": True}


# ---------------------------------------------------------------------------
# 5. load_snapshot cache
# ---------------------------------------------------------------------------


class TestLoadSnapshotCache:
    def _count_reads(self, monkeypatch):
        reads = []
        real = scoring._read_json_object

        def _spy(target):
            reads.append(str(target))
            return real(target)

        monkeypatch.setattr(scoring, "_read_json_object", _spy)
        return reads

    def test_unchanged_file_is_parsed_once(self, tmp_path, monkeypatch):
        p = tmp_path / "state_snapshot.json"
        p.write_text(json.dumps({"timestamp": "t1", "signals": [{"symbol": "AAPL"}]}))
        reads = self._count_reads(monkeypatch)
        a = scoring.load_snapshot(str(p))
        b = scoring.load_snapshot(str(p))
        assert a == b == {"timestamp": "t1", "signals": [{"symbol": "AAPL"}]}
        assert len(reads) == 1

    def test_rewritten_file_invalidates(self, tmp_path, monkeypatch):
        import os

        p = tmp_path / "state_snapshot.json"
        p.write_text(json.dumps({"timestamp": "t1"}))
        assert scoring.load_snapshot(str(p)) == {"timestamp": "t1"}
        # Atomic replace with a new body (what the snapshot writers do).
        tmp = tmp_path / "state_snapshot.json.tmp"
        tmp.write_text(json.dumps({"timestamp": "t2"}))
        os.replace(tmp, p)
        assert scoring.load_snapshot(str(p)) == {"timestamp": "t2"}

    def test_same_size_rewrite_with_new_mtime_invalidates(self, tmp_path):
        import os

        p = tmp_path / "state_snapshot.json"
        p.write_text(json.dumps({"timestamp": "t1"}))
        assert scoring.load_snapshot(str(p)) == {"timestamp": "t1"}
        st = p.stat()
        p.write_text(json.dumps({"timestamp": "t9"}))  # same size, same inode
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        assert scoring.load_snapshot(str(p)) == {"timestamp": "t9"}

    def test_returned_dict_is_a_copy(self, tmp_path):
        p = tmp_path / "state_snapshot.json"
        p.write_text(json.dumps({"signals": [{"symbol": "AAPL", "w": 1}]}))
        a = scoring.load_snapshot(str(p))
        a["signals"][0]["w"] = 99
        a["signals"].append({"symbol": "X"})
        assert scoring.load_snapshot(str(p)) == {"signals": [{"symbol": "AAPL", "w": 1}]}

    def test_missing_and_invalid_files_are_not_cached(self, tmp_path, monkeypatch):
        p = tmp_path / "state_snapshot.json"
        assert scoring.load_snapshot(str(p)) is None
        p.write_text("[1, 2]")
        assert scoring.load_snapshot(str(p)) is None
        p.write_text(json.dumps({"ok": True, "pad": "xx"}))
        assert scoring.load_snapshot(str(p)) == {"ok": True, "pad": "xx"}
        assert len(scoring._snapshot_cache) == 1


class TestRetrospectivePrefetchConcurrency:
    """Review follow-up: per-symbol bar reads run on a small pool instead of
    one after another, and each symbol is still read once."""

    def test_prefetch_runs_symbols_concurrently_once_each(self, monkeypatch):
        from pilots.retrospective_composer import RetrospectiveComposer

        composer = RetrospectiveComposer.__new__(RetrospectiveComposer)
        seen, active, peak = [], [0], [0]
        lock = threading.Lock()
        barrier = threading.Barrier(3, timeout=5)

        def _fetch(sym):
            with lock:
                seen.append(sym)
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            barrier.wait()  # deadlocks (timeout) if the reads were serial
            with lock:
                active[0] -= 1
            return f"bars-{sym}"

        monkeypatch.setattr(composer, "_fetch_symbol_bars", _fetch, raising=False)
        out = composer._prefetch_symbol_bars(["AAPL", "MSFT", "NVDA"])
        assert out == {"AAPL": "bars-AAPL", "MSFT": "bars-MSFT", "NVDA": "bars-NVDA"}
        assert sorted(seen) == ["AAPL", "MSFT", "NVDA"]
        assert peak[0] == 3

    def test_single_symbol_stays_inline(self, monkeypatch):
        from pilots.retrospective_composer import RetrospectiveComposer

        composer = RetrospectiveComposer.__new__(RetrospectiveComposer)
        main = threading.current_thread()
        threads = []
        monkeypatch.setattr(
            composer, "_fetch_symbol_bars",
            lambda sym: threads.append(threading.current_thread()) or None,
            raising=False,
        )
        assert composer._prefetch_symbol_bars(["AAPL"]) == {"AAPL": None}
        assert threads == [main]
