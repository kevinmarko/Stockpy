"""FMP PR 4, item A6: callers that re-downloaded history outside the stores now
read the FMP bar store (``data/eod_bar_store.py``):

* ``eod_bar_store.daemon_read`` (forward-test SPY, dual-momentum VEU/BIL): an
  offline read once the store covers the window, else one small forced
  single-symbol top-up job; a refusal is latched for the ET day.
* ``scripts/train_meta_labelers.py`` and ``scripts/train_lgbm.py``: one
  admitted job, ``NotAdmitted`` (CLI exit 75) on a refusal.

Offline: FMP is :class:`tests._eod_bar_store_fakes.FakeVendor`, admission is
:class:`tests._eod_bar_store_fakes.FakeUsage`; the root conftest isolates the
store per test.
"""
from __future__ import annotations

import pandas as pd
import pytest

from data import eod_bar_store as ebs
from settings import settings
from tests._eod_bar_store_fakes import (
    FakeUsage,
    et,
    install_fake_usage,
    install_fake_vendor,
    make_bars,
    pin_clock,
)

DIV = ebs.RETURNS_VARIANT
START = "2025-06-02"


@pytest.fixture(autouse=True)
def _store_on(monkeypatch):
    monkeypatch.setattr(settings, "EOD_BAR_STORE_ENABLED", True)
    pin_clock(monkeypatch, et(2026, 11, 30, 20, 0))  # 11-30 is final


@pytest.fixture
def vendor(monkeypatch):
    v = install_fake_vendor(monkeypatch)
    for i, sym in enumerate(("SPY", "VEU", "BIL", "AAPL", "MSFT")):
        v.set(DIV, sym, make_bars("2020-01-02", "2026-12-31", seed=i + 1))
    return v


@pytest.fixture
def usage(monkeypatch) -> FakeUsage:
    return install_fake_usage(monkeypatch)


class TestDaemonRead:
    def test_second_read_makes_no_request_and_no_admission(self, vendor, usage):
        first = ebs.daemon_read("t", "VEU", START, "2026-11-30")
        assert first is not None and first.index[-1] == pd.Timestamp("2026-11-30")
        assert len(vendor.range_calls) == 1 and usage.requests[0][3] is True  # forced
        second = ebs.daemon_read("t", "VEU", START, "2026-11-30")
        assert len(vendor.range_calls) == 1 and len(usage.requests) == 1
        pd.testing.assert_frame_equal(first, second)

    def test_next_session_tops_up_only_the_tail(self, vendor, usage, monkeypatch):
        ebs.daemon_read("t", "VEU", START, "2026-11-30")
        pin_clock(monkeypatch, et(2026, 12, 1, 20, 0))
        out = ebs.daemon_read("t", "VEU", START, "2026-12-01")
        assert out.index[-1] == pd.Timestamp("2026-12-01")
        tail = vendor.range_calls[-1]
        assert pd.Timestamp(tail.from_date) >= pd.Timestamp("2026-11-20")  # overlap only

    def test_unfinished_session_is_clamped_to_the_last_final_bar(self, vendor, usage, monkeypatch):
        pin_clock(monkeypatch, et(2026, 12, 1, 11, 0))  # mid-session
        out = ebs.daemon_read("t", "SPY", START, "2026-12-01")
        assert out.index[-1] == pd.Timestamp("2026-11-30")

    def test_refusal_is_latched_for_the_et_day(self, vendor, monkeypatch):
        usage = install_fake_usage(monkeypatch, FakeUsage(refuse="usage unknown"))
        assert ebs.daemon_read("t", "BIL", START, "2026-11-30") is None
        assert ebs.daemon_read("t", "BIL", START, "2026-11-30") is None
        assert len(usage.requests) == 1 and vendor.range_calls == []
        pin_clock(monkeypatch, et(2026, 12, 1, 20, 0))
        usage.refuse = None
        assert ebs.daemon_read("t", "BIL", START, "2026-12-01") is not None
        assert len(usage.requests) == 2

    def test_store_disabled_is_none_with_no_request(self, vendor, usage, monkeypatch):
        monkeypatch.setattr(settings, "EOD_BAR_STORE_ENABLED", False)
        assert ebs.daemon_read("t", "SPY", START, "2026-11-30") is None
        assert vendor.range_calls == [] and usage.requests == []

    def test_never_raises(self, vendor, usage, monkeypatch):
        monkeypatch.setattr(ebs, "get_store", lambda: (_ for _ in ()).throw(OSError("disk")))
        assert ebs.daemon_read("t", "SPY", START, "2026-11-30") is None


class TestForwardTestSpy:
    def test_store_serves_spy_and_the_provider_is_never_asked(self, vendor, usage, monkeypatch):
        from data import market_data
        from execution import forward_test_sleeves as fts

        monkeypatch.setattr(market_data, "get_provider",
                            lambda: pytest.fail("provider asked while the store could serve"))
        bars = fts._default_fetch()
        assert int(bars["Close"].notna().sum()) >= fts.MIN_HISTORY_BARS
        n = len(vendor.range_calls)
        fts._default_fetch()  # e.g. after a daemon restart: an offline read
        assert len(vendor.range_calls) == n

    def test_provider_fallback_when_the_store_cannot_serve(self, vendor, monkeypatch):
        from data import market_data
        from execution import forward_test_sleeves as fts

        install_fake_usage(monkeypatch, FakeUsage(refuse="budget unknown"))
        asked = []

        class _P:
            def get_intraday_bars(self, symbol, lookback_days):
                asked.append((symbol, lookback_days))
                return make_bars("2022-01-03", "2026-11-30")

        monkeypatch.setattr(market_data, "get_provider", lambda: _P())
        assert not fts._default_fetch().empty
        assert asked == [("SPY", fts.TOPUP_LOOKBACK_DAYS)]


class TestDualMomentumProxies:
    def test_proxies_come_from_the_store_and_repeat_cycles_ask_nothing(self, vendor, usage, monkeypatch):
        from datetime import date

        from allocators import dual_momentum as dm
        from data import market_data

        monkeypatch.setattr(market_data, "get_provider",
                            lambda: pytest.fail("provider asked while the store could serve"))
        alloc = dm.DualMomentumAllocator()
        spy = make_bars("2024-01-02", "2026-11-30", seed=1)
        first = alloc.decide_detailed(date(2026, 11, 30), price_data={"SPY": spy})
        n = len(vendor.range_calls)
        assert n == 2  # VEU and BIL, once
        for _ in range(3):  # the next hourly cycles
            again = alloc.decide_detailed(date(2026, 11, 30), price_data={"SPY": spy})
        assert len(vendor.range_calls) == n
        assert again.allocation == first.allocation and first.available

    def test_provider_fallback_is_memoised_per_et_day(self, vendor, monkeypatch):
        from datetime import date

        from allocators import dual_momentum as dm
        from data import market_data

        install_fake_usage(monkeypatch, FakeUsage(refuse="budget unknown"))
        asked = []

        class _P:
            def get_daily_bars_between(self, ticker, start, end):
                asked.append(ticker)
                return make_bars("2024-01-02", "2026-11-30")

        monkeypatch.setattr(market_data, "get_provider", lambda: _P())
        for _ in range(3):
            dm._provider_daily_bars("VEU", date(2025, 9, 1), date(2026, 11, 30))
        assert asked == ["VEU"]


class TestTrainers:
    def test_meta_labeler_panel_reads_the_store_once_per_run(self, vendor, usage):
        from scripts import train_meta_labelers as tml

        out = tml._load_store_closes(("AAPL", "MSFT"), 3650)
        assert set(out) == {"AAPL", "MSFT"} and len(vendor.range_calls) == 2
        tml._load_store_closes(("AAPL", "MSFT"), 3650)  # the second signal of the run
        assert len(vendor.range_calls) == 2 and len(usage.requests) == 1

    def test_meta_labeler_refusal_exits_75_and_trains_nothing(self, vendor, monkeypatch):
        from data.fmp_usage import EXIT_NOT_ADMITTED
        from scripts import train_meta_labelers as tml

        install_fake_usage(monkeypatch, FakeUsage(refuse="bulk jobs run 20:00-04:00 ET"))
        monkeypatch.setattr(tml, "update_model_metrics", lambda *a, **k: pytest.fail("wrote registry"))
        assert tml.main(["--no-registry"]) == EXIT_NOT_ADMITTED
        assert vendor.range_calls == []

    def test_lgbm_engine_reads_504_bars_and_raises_on_refusal(self, vendor, usage, monkeypatch):
        from datetime import datetime as _real_datetime
        from datetime import timezone as _tz

        from data.fmp_usage import NotAdmitted
        from scripts import train_lgbm

        # The engine takes its window end from the wall clock, but the store's
        # clock is pinned to 2026-11-30 (autouse fixture). Unpinned, every real
        # day moved the window start forward while the served bars still ended
        # 11-30, so the count fell one bar per session and went below 490 on
        # 2026-12-17 (red nightly). Pin the engine to the same instant.
        pinned = et(2026, 11, 30, 20, 0)

        class _PinnedDatetime(_real_datetime):
            @classmethod
            def now(cls, tz=None):
                return pinned.astimezone(tz) if tz is not None else pinned.astimezone(_tz.utc).replace(tzinfo=None)

        monkeypatch.setattr(train_lgbm, "datetime", _PinnedDatetime)

        out = train_lgbm._StoreBarsDataEngine().fetch_technical_raw(["AAPL", "MSFT"])
        # Same window FMPProvider.get_intraday_bars(504) asked: ceil(504 x
        # 1.45) calendar days, tail(504): ~500 sessions after holidays.
        for frame in out.values():
            assert 490 <= len(frame) <= train_lgbm._STORE_BARS_PER_TICKER
        assert usage.requests[0][3] is False  # not forced by default
        install_fake_usage(monkeypatch, FakeUsage(refuse="daytime"))
        with pytest.raises(NotAdmitted):
            train_lgbm._StoreBarsDataEngine().fetch_technical_raw(["SPY"])

    def test_training_panel_does_not_swallow_a_refusal(self, vendor, monkeypatch):
        from data.fmp_usage import NotAdmitted
        from ml import training_data
        from scripts import train_lgbm

        install_fake_usage(monkeypatch, FakeUsage(refuse="daytime"))
        with pytest.raises(NotAdmitted):
            training_data._bars_for_universe(["AAPL"], data_engine=train_lgbm._StoreBarsDataEngine())


class TestTrainersReviewRound:
    """Review round F4/F5: a refused or stopped FMP bar store job is never
    turned into a partial training panel."""

    def test_per_symbol_retry_does_not_swallow_a_refusal(self, vendor, monkeypatch):
        # F4: the batch call fails with something else; the per-symbol retry
        # launches one job per ticker, and its refusal must still reach the
        # caller instead of becoming an empty frame.
        from data.fmp_usage import NotAdmitted
        from ml import training_data
        from scripts import train_lgbm

        install_fake_usage(monkeypatch, FakeUsage(refuse="daytime"))

        class _BatchBroken(train_lgbm._StoreBarsDataEngine):
            def fetch_technical_raw(self, tickers):
                if len(tickers) > 1:
                    raise OSError("batch transport error")
                return super().fetch_technical_raw(tickers)

        with pytest.raises(NotAdmitted):
            training_data._bars_for_universe(["AAPL", "MSFT"], data_engine=_BatchBroken())

    def test_a_job_stopped_by_an_outage_refuses_to_build_a_partial_panel(self, vendor, usage):
        # F5: job.complete stays True after a _StopJob; the tickers after the
        # stop were never asked, so the engine raises instead of dropping them.
        from data.fmp_client import FMPUnavailable
        from scripts import train_lgbm

        vendor.errors[(DIV, "AAPL")] = FMPUnavailable("HTTP 429", kind="http_429")
        with pytest.raises(ebs.JobStopped) as info:
            train_lgbm._StoreBarsDataEngine().fetch_technical_raw(["AAPL", "MSFT"])
        assert info.value.cause == "http_429"
        assert set(info.value.unavailable) == {"AAPL", "MSFT"}

    def test_an_isolated_symbol_failure_is_dropped_and_the_rest_served(self, vendor, usage):
        from data.fmp_client import FMPUnavailable
        from scripts import train_lgbm

        vendor.errors[(DIV, "AAPL")] = FMPUnavailable("HTTP 404", kind="http_404")
        out = train_lgbm._StoreBarsDataEngine().fetch_technical_raw(["AAPL", "MSFT"])
        assert set(out) == {"MSFT"}

    def test_cli_exits_nonzero_and_writes_nothing_when_the_job_stops(self, vendor, usage, tmp_path):
        from data.fmp_client import FMPUnavailable
        from scripts import train_lgbm

        vendor.errors[(DIV, "AAPL")] = FMPUnavailable("HTTP 503", kind="http_5xx")
        model, registry = tmp_path / "m.pkl", tmp_path / "registry.yaml"
        rc = train_lgbm.main(["--tickers", "AAPL,MSFT", "--save-path", str(model),
                              "--registry-path", str(registry)])
        assert rc == 1
        assert not model.exists() and not registry.exists()

    @pytest.mark.parametrize("reason, stop", [
        ("not_fetched:http_429 (uncovered)", "http_429"),
        ("not_fetched:skipped:cooldown", "skipped:cooldown"),
        ("not_fetched:incomplete_pages:http_429", "incomplete_pages:http_429"),
        ("not_fetched:store_error:OperationalError", "store_error:OperationalError"),
        ("store_unavailable:disk", "store_unavailable:disk"),
        ("not_fetched:http_404 (uncovered)", None),
        ("not_fetched:skipped:dead_param_value", None),
        ("not_fetched:error:ValueError", None),
        ("not_fetched:ohlc_incomplete", None),
        ("AAPL: not in the bar store", None),
    ])
    def test_job_stop_cause_classifies_reasons(self, reason, stop):
        assert ebs.job_stop_cause({"X": reason}) == stop
