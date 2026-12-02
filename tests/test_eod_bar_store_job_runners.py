"""The job runners read through the FMP bar store (plan section 6 behaviour
test, PR 2b), with a counting fake FMP and a fake PR 2a usage ledger:

* the lab's bar load and ``refresh_validations`` issue zero EOD requests on a
  second run, and at most one top-up per symbol-variant the next day;
* an incomplete or refused manifest builds nothing (exit 75 when refused);
* ``EOD_BAR_STORE_ENABLED=false`` stops the lab;
* ``--bars-cache`` is an atomic snapshot, reused only for the same manifest;
* sleeve targets and universe snapshots carry ``manifest_sha`` / ``epoch_sha``.
"""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from data import eod_bar_store as ebs
from scripts import lab_backtest as bt
from tests._eod_bar_store_fakes import (
    FakeUsage,
    et,
    install_fake_usage,
    install_fake_vendor,
    make_bars,
    pin_clock,
)

DIV, RAW = ebs.RETURNS_VARIANT, ebs.UNIVERSE_VARIANT
START = "2026-06-01"
SYMS = ["SPY", "AAA", "BBB"]


@pytest.fixture
def world(monkeypatch):
    vendor = install_fake_vendor(monkeypatch)
    usage = install_fake_usage(monkeypatch)
    full = {}
    for i, s in enumerate(SYMS):
        for v in (DIV, RAW):
            full[(v, s)] = make_bars(START, "2026-12-01", seed=300 + i + (7 if v == RAW else 0))
    vendor.bars = {k: f.loc[:"2026-11-30"] for k, f in full.items()}
    pin_clock(monkeypatch, et(2026, 11, 30, 20))
    return {"vendor": vendor, "usage": usage, "full": full, "mp": monkeypatch}


def _next_day(world):
    world["vendor"].bars = dict(world["full"])
    pin_clock(world["mp"], et(2026, 12, 1, 20))


def test_lab_load_second_run_is_offline_and_next_day_is_one_top_up(world, tmp_path):
    vendor = world["vendor"]
    cache = tmp_path / "caches" / "from2005_bars_snapshot.pkl"
    d1 = bt.load_bars(SYMS, START, "2026-11-30", None, cache)
    assert d1["end"] == "2026-11-30" and list(d1["adj_close"].columns) == SYMS
    pd.testing.assert_series_equal(d1["adj_close"]["AAA"], world["full"][(DIV, "AAA")].loc[:"2026-11-30", "Close"],
                                   check_names=False, check_freq=False)
    pd.testing.assert_series_equal(d1["raw_volume"]["BBB"],
                                   world["full"][(RAW, "BBB")].loc[:"2026-11-30", "Volume"],
                                   check_names=False, check_freq=False)
    assert d1["manifest_sha"] and d1["epoch_sha"]
    n = len(vendor.calls)
    d2 = bt.load_bars(SYMS, START, "2026-11-30", None, cache)
    assert len(vendor.calls) == n  # zero EOD requests
    assert d2["manifest_sha"] == d1["manifest_sha"]
    _next_day(world)
    d3 = bt.load_bars(SYMS, START, "2026-12-01", None, cache)
    per = Counter((c.symbol, c.variant) for c in vendor.calls[n:])
    assert per and max(per.values()) == 1 and len(per) == len(SYMS) * 2
    assert d3["end"] == "2026-12-01" and d3["manifest_sha"] != d1["manifest_sha"]
    assert [p.name for p in cache.parent.iterdir()] == [cache.name]  # no temp files left behind


def test_refresh_validations_second_run_is_offline_and_next_day_is_one_top_up(world):
    from scripts.refresh_validations import _download_closes, _download_ohlcv

    vendor = world["vendor"]
    c1 = _download_closes(["AAA", "BBB"], START, "2026-11-30")
    assert list(c1.columns) == ["AAA", "BBB"]
    n = len(vendor.calls)
    c2 = _download_closes(["AAA", "BBB"], START, "2026-11-30")
    o = _download_ohlcv(["AAA"], START, "2026-11-30")  # the Aroon/OHLCV path: filled by the same job
    assert len(vendor.calls) == n
    pd.testing.assert_frame_equal(c1, c2)
    assert not o["AAA"][["Open", "High", "Low"]].isna().any().any()
    _next_day(world)
    _download_closes(["AAA", "BBB"], START, "2026-12-01")
    per = Counter((c.symbol, c.variant) for c in vendor.calls[n:])
    assert set(per) == {("SPY", DIV), ("AAA", DIV), ("BBB", DIV)} and max(per.values()) == 1


def test_an_unfinished_end_bar_is_never_served(world):
    from scripts.refresh_validations import _download_closes

    world["vendor"].bars = dict(world["full"])  # FMP already shows 12-01's in-progress bar
    pin_clock(world["mp"], et(2026, 12, 1, 15, 0))
    closes = _download_closes(["AAA"], START, "2026-12-01")
    assert closes.index.max() == pd.Timestamp("2026-11-30")


def test_run_validations_records_bars_served_through(world, monkeypatch, tmp_path):
    from scripts import refresh_validations as rv

    pin_clock(world["mp"], et(2026, 12, 1, 15, 0))
    seen = {}

    def fake_download(tickers, start, end, **kw):
        seen["end"] = end
        raise RuntimeError("stop here")

    monkeypatch.setattr(rv, "_download_closes", fake_download)
    monkeypatch.setattr(rv, "_resolve_registry_universe", lambda s: ["AAA"])
    name = next(iter(rv.STRATEGY_REGISTRY))
    out = rv.run_validations(strategies=[name], start_date=START, end_date="2026-12-01",
                             output_dir=tmp_path / "reports")
    assert seen["end"] == "2026-11-30"
    assert out[name]["bars_served_through"] == "2026-11-30"


def test_incomplete_or_refused_manifest_builds_nothing(world, tmp_path):
    world["vendor"].errors[(RAW, "BBB")] = RuntimeError("strict page failed")
    with pytest.raises(bt.BarsUnavailable, match="incomplete") as exc:
        bt.load_bars(SYMS, START, "2026-11-30", None, tmp_path / "snap.pkl")
    assert exc.value.refused is None and not (tmp_path / "snap.pkl").exists()
    world["usage"].refuse = "hours"
    with pytest.raises(bt.BarsUnavailable) as exc:
        bt.load_bars(["CCC"], START, "2026-11-30", None, None)
    assert exc.value.refused == "hours"


def test_lab_backtest_main_exit_codes(world, tmp_path, monkeypatch):
    import sqlite3

    db = tmp_path / "q.db"
    sqlite3.connect(db).execute("CREATE TABLE price_bars (symbol TEXT)").connection.commit()
    cand = tmp_path / "c.txt"
    cand.write_text("AAA\nBBB\n")
    argv = ["--study", "l5", "--start", START, "--end", "2026-11-30", "--db", str(db), "--candidates-file",
            str(cand), "--no-gate", "--coverage-only", "--output-dir", str(tmp_path / "out")]
    world["usage"].refuse = "hours"
    assert bt.main(argv) == ebs.EXIT_REFUSED
    world["usage"].refuse = None
    world["vendor"].errors[(DIV, "AAA")] = RuntimeError("boom")
    assert bt.main(argv) == 1
    from settings import settings

    monkeypatch.setattr(settings, "EOD_BAR_STORE_ENABLED", False)
    with pytest.raises(bt.BarsUnavailable, match="lab is stopped"):
        bt.load_bars(SYMS, START, "2026-11-30", None, None)


def test_snapshot_is_reused_only_for_the_same_manifest_and_written_atomically(world, tmp_path, monkeypatch):
    cache = tmp_path / "caches" / "snap.pkl"
    d1 = bt.load_bars(SYMS, START, "2026-11-30", None, cache)
    before = cache.read_bytes()
    # a different request (another symbol set) is a different manifest: rebuilt
    d2 = bt.load_bars(["SPY", "AAA"], START, "2026-11-30", None, cache)
    assert list(d2["adj_close"].columns) == ["SPY", "AAA"] and cache.read_bytes() != before
    # a failed write leaves the previous snapshot whole and no temp file, and the
    # complete read is still returned (it only warns)
    good = cache.read_bytes()

    def broken(obj, path, *a, **k):
        Path(path).write_bytes(b"partial")
        raise OSError("disk full")

    monkeypatch.setattr(pd, "to_pickle", broken)
    d3 = bt.load_bars(SYMS, START, "2026-11-30", None, cache)
    assert list(d3["adj_close"].columns) == SYMS
    assert cache.read_bytes() == good and [p.name for p in cache.parent.iterdir()] == ["snap.pkl"]
    del d1


def test_sleeve_records_carry_the_manifest_hashes(world, tmp_path, monkeypatch):
    from scripts import lab_sleeve_build as sb

    fam = {"family": "price", "universe": {}, "extras": {}, "manifest_sha": "m" * 64, "epoch_sha": "e" * 64}
    rec = sb.target_record("lab/l6_low_volatility/low_vol", pd.Timestamp("2026-11-30"), pd.Timestamp("2026-12-01"),
                           {"AAA": 0.5}, fam, data_end="2026-11-30", universe_sha=None)
    assert rec["manifest_sha"] == "m" * 64 and rec["epoch_sha"] == "e" * 64

    class _Result:
        def to_snapshot(self):
            return {"symbols": ["AAA"], "symbols_sha256": "s"}

    snap = sb.universe_snapshot(_Result(), signal_day=pd.Timestamp("2026-11-30"), data_end="2026-11-30",
                                candidates_sha=None, manifest_sha="m" * 64, epoch_sha="e" * 64)
    assert snap["manifest_sha"] == "m" * 64 and snap["epoch_sha"] == "e" * 64

    # load_family: the store's hashes reach the family; an incomplete manifest builds nothing.
    monkeypatch.setattr(bt, "DEFAULT_STARTS", {**bt.DEFAULT_STARTS, "l5": START})
    # The real family_schedules always returns a "universe" (load_family reads it for
    # the stale-last-bar hold, lr020); an empty one holds nothing.
    monkeypatch.setattr(sb, "family_schedules", lambda family, data, *a, **k: {"family": family, "universe": {}})
    builder = sb.SleeveBuilder(output_dir=tmp_path / "out", cache_dir=tmp_path / "cache",
                               now_utc=datetime(2026, 12, 1, 7, tzinfo=timezone.utc),
                               candidates_file=lambda: tmp_path / "c.txt", exclusions_file=lambda: tmp_path / "x.txt",
                               cost_model=object(), is_trading_day=lambda d: True, guards_fn=lambda _o: {})
    fam = builder.load_family("price", date(2026, 11, 30), date(2026, 12, 1), symbols=SYMS, exclusions=set(),
                              ex_sha=None)
    assert fam is not None and len(fam["manifest_sha"]) == 64 and len(fam["epoch_sha"]) == 64
    assert (tmp_path / "cache" / "from2005_bars_snapshot.pkl").exists()
    world["vendor"].errors[(DIV, "ZZZ")] = RuntimeError("boom")
    assert builder.load_family("price", date(2026, 11, 30), date(2026, 12, 1), symbols=SYMS + ["ZZZ"],
                               exclusions=set(), ex_sha=None) is None
    assert any(e.kind == "error" and "no targets built" in e.detail for e in builder.events)


def test_scheduler_passes_one_snapshot_per_family(tmp_path):
    from scripts import lab_scheduler as ls

    sched = ls.Scheduler(output_dir=tmp_path, cache_dir=tmp_path / "cache", candidates_reader=lambda: ["AAA"],
                         exclude_file=Path(bt.DEFAULT_EXCLUDE_FILE))
    argv = sched.argv("l5", date(2026, 11, 30))
    cache = argv[argv.index("--bars-cache") + 1]
    assert cache.endswith("from2005_bars_snapshot.pkl") and "2026-11-30" not in cache


def test_forecast_backfill_refusal_is_no_strike_and_no_yfinance(world, tmp_path, monkeypatch):
    import data.market_data as md
    from ml.forecast_backfill import AgenticForecastBackfiller

    struck = []
    monkeypatch.setattr("pilots.watchlist_writer.record_fetch_failures",
                        lambda missing, succeeded_symbols=None: struck.append(list(missing)) or [])

    class _NoFallback:
        def get_intraday_bars(self, *a, **k):
            raise AssertionError("no yfinance fallback on a refusal")

    monkeypatch.setattr(md, "CompositeProvider", _NoFallback)
    world["vendor"].errors[(DIV, "BBB")] = ebs_outage()
    engine = AgenticForecastBackfiller(tickers=["AAA", "BBB"], start_date=START, end_date="2026-11-30",
                                       horizons=[10], use_fmp=True)
    engine.step_1_fetch_data()
    assert list(engine.prices.columns) == ["AAA"] and "BBB" in engine.dropped_tickers
    assert struck == [[]]  # BBB was refused, not struck


def ebs_outage():
    from data import fmp_client

    return fmp_client.FMPUnavailable("quota", kind="http_quota")


def test_full_usage_flow_admits_one_job_per_run(world):
    usage: FakeUsage = world["usage"]
    bt.load_bars(SYMS, START, "2026-11-30", None, None)
    assert len(usage.jobs) == 1 and usage.jobs[0].closed and usage.jobs[0].name == "lab_backtest"
    bt.load_bars(SYMS, START, "2026-11-30", None, None)
    assert len(usage.jobs) == 1  # nothing to fetch: no admission
