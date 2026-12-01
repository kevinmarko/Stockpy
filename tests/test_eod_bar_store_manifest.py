"""data/eod_bar_store.py manifest (plan section 3.4, B3): complete means every
symbol-variant has a definite FMP answer covering ``end``; one ``not_fetched``
symbol makes the whole manifest incomplete; a delisted name is complete; a
resumed job does not refetch what the store already holds."""
from __future__ import annotations

import pytest

from data import eod_bar_store as ebs
from data import fmp_client
from tests._eod_bar_store_fakes import (
    FakeUsage,
    et,
    install_fake_usage,
    install_fake_vendor,
    make_bars,
    pin_clock,
)

DIV, RAW = ebs.RETURNS_VARIANT, ebs.UNIVERSE_VARIANT
START, END = "2026-10-01", "2026-11-30"


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    # The next morning: END (11-30) is a past session, so a missing bar on it is
    # a definite answer (on the day itself it may only be unpublished).
    pin_clock(monkeypatch, et(2026, 12, 1, 2, 30))


@pytest.fixture
def store(tmp_path) -> ebs.EodBarStore:
    return ebs.EodBarStore(db_path=tmp_path / "bars.db")


def test_one_not_fetched_symbol_among_a_thousand_makes_it_incomplete(store, monkeypatch):
    vendor = install_fake_vendor(monkeypatch)
    install_fake_usage(monkeypatch)
    bars = make_bars(START, END, seed=1)
    syms = ["SPY"] + [f"S{i:04d}" for i in range(999)]
    for s in syms:
        vendor.set(DIV, s, bars)
    vendor.errors[(DIV, "S0500")] = fmp_client.FMPNotFound("404")
    m = store.run_job("lab", syms, [DIV], START, END)
    assert not m.complete
    assert list(m.incomplete) == [f"{DIV}:S0500"]
    assert m.incomplete[f"{DIV}:S0500"].startswith("not_fetched:http_404")
    assert len(vendor.calls) == 1000
    vendor.errors.clear()
    m2 = store.run_job("lab", syms, [DIV], START, END)
    assert m2.complete and len(vendor.calls) == 1001  # the next pass fetches only the missing one


def test_a_delisted_name_is_complete(store, monkeypatch):
    vendor = install_fake_vendor(monkeypatch)
    vendor.set(DIV, "SPY", make_bars(START, END, seed=2))
    vendor.set(DIV, "GONE", make_bars(START, "2026-10-15", seed=3))
    vendor.set(DIV, "NEVER", make_bars(START, END).iloc[:0])  # FMP has nothing at all
    m = store.ensure(object(), ["SPY", "GONE", "NEVER"], [DIV], START, END)
    assert m.complete, m.incomplete
    assert m.last_bars[DIV] == {"SPY": END, "GONE": "2026-10-15", "NEVER": None}


def test_spy_without_its_end_bar_is_incomplete(store, monkeypatch):
    vendor = install_fake_vendor(monkeypatch)
    vendor.set(DIV, "SPY", make_bars(START, "2026-11-25", seed=2))
    m = store.ensure(object(), ["SPY"], [DIV], START, END)
    assert not m.complete and "SPY has no bar" in m.incomplete[f"{DIV}:SPY"]


def test_hashes_track_the_universe_and_the_adjustment_epochs(store, monkeypatch):
    vendor = install_fake_vendor(monkeypatch)
    full = make_bars(START, "2026-12-01", seed=4)
    for s in ("SPY", "AAA"):
        vendor.set(DIV, s, full.loc[:END])
    m1 = store.ensure(object(), ["SPY", "AAA"], [DIV], START, END)
    m1b = store.manifest(["AAA", "SPY"], [DIV], START, END)
    assert m1.universe_sha == m1b.universe_sha == ebs.universe_sha(["SPY", "AAA"])
    assert m1.epoch_sha == m1b.epoch_sha
    assert m1.universe_sha != ebs.universe_sha(["SPY", "AAA", "BBB"])
    adj = full.copy()
    adj.loc[:END, ["Open", "High", "Low", "Close"]] *= 0.99
    vendor.set(DIV, "AAA", adj)
    vendor.set(DIV, "SPY", full)
    pin_clock(monkeypatch, et(2026, 12, 1, 20))
    m2 = store.ensure(object(), ["SPY", "AAA"], [DIV], START, "2026-12-01")
    assert m2.complete and m2.epoch_sha != m1.epoch_sha and m2.manifest_sha != m1.manifest_sha
    d = m2.to_dict()
    assert d["manifest_sha"] == m2.manifest_sha and d["epoch_sha"] == m2.epoch_sha and d["complete"] is True


def test_a_resumed_job_does_not_refetch(store, monkeypatch):
    vendor = install_fake_vendor(monkeypatch)
    usage = install_fake_usage(monkeypatch, FakeUsage(admit_prefix=3))
    syms = ["SPY", "AAA", "BBB", "CCC", "DDD"]
    for i, s in enumerate(syms):
        for v in (DIV, RAW):
            vendor.set(v, s, make_bars(START, END, seed=10 + i))
    m1 = store.run_job("lab", syms, [DIV, RAW], START, END)
    assert not m1.complete and m1.admitted == 3
    assert sorted(m1.incomplete) == sorted(f"{v}:{s}" for v in (DIV, RAW) for s in ("CCC", "DDD"))
    first = {(c.symbol, c.variant) for c in vendor.calls}
    usage.admit_prefix = None
    m2 = store.run_job("lab", syms, [DIV, RAW], START, END)
    assert m2.complete
    second = [(c.symbol, c.variant) for c in vendor.calls[len(first):]]
    assert sorted(second) == sorted((s, v) for s in ("CCC", "DDD") for v in (DIV, RAW))
    # the resumed job's estimate put the finished symbols at zero bytes
    est = dict(usage.requests[-1][1])
    assert est["SPY"] == est["AAA"] == est["BBB"] == 0 and est["CCC"] > 0


def test_refused_job_manifest_names_the_cause(store, monkeypatch):
    install_fake_vendor(monkeypatch)
    install_fake_usage(monkeypatch, FakeUsage(refuse="quota_stop"))
    m = store.run_job("lab", ["SPY"], [DIV], START, END)
    assert not m.complete and m.refused == "quota_stop" and m.admitted == 0
    assert "refused (quota_stop)" in m.summary()
