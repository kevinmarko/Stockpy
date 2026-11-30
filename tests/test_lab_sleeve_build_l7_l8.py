"""Tests for L7's and L8's live targets in scripts/lab_sleeve_build.py (lab
plan PR 4). As for the other arms: on the same bars a live target equals the
backtest's schedule at its fill day (parity), and nothing after the signal day
can change it (lookahead perturbation). L7 also gets "no change" records on
quiet sessions and reads, for paper, the EPS estimate snapshotted before each
report. No network: synthetic bars, earnings rows, facts and market values."""
from __future__ import annotations

import json
from datetime import date, datetime, timezone

import numpy as np
import pandas as pd
import pytest

from execution import lab_eligibility as le
from execution import lab_sleeves as ls_mod
from scripts import lab_backtest as bt
from scripts import lab_sleeve_build as sb
from tests.test_lab_sleeve_build import (CAL, COST, FILL, NAMES, NIGHT, SIGNAL, VIX, FakeFetch, _freeze,  # noqa: F401
                                         lab, make_bars, truncate)
from validation import lab_events, lab_value

SHARES = 1_000_000.0


def earnings_rows(cal=CAL, names=NAMES, seed=3):
    rng = np.random.default_rng(seed)
    out = {}
    for i, n in enumerate(names):
        days = cal[(np.arange(len(cal)) + 5 * i) % 63 == 0]
        rows = []
        for d in days:
            est = float(rng.normal(1.0, 0.2))
            rows.append({"symbol": n, "event_date": d.strftime("%Y-%m-%d"), "eps_actual": est + float(rng.normal(0, 0.1)),
                         "eps_estimated": est, "revenue_actual": None, "revenue_estimated": None})
        out[n] = rows
    return out


def l8_inputs(data, names=NAMES):
    facts = {}
    for i, n in enumerate(names):
        ni, sh = [], []
        for y in range(2015, 2020):
            filed = f"{y + 1}-02-14"
            ni.append({"start": f"{y}-01-01", "end": f"{y}-12-31", "val": 1e6 * ((i * 7) % 11 - 2),
                       "filed": filed, "form": "10-K", "accn": f"a{y}"})
            sh.append({"end": f"{y + 1}-02-01", "val": SHARES, "filed": filed, "form": "10-K", "accn": f"a{y}"})
        facts[n] = {"facts": {"us-gaap": {"NetIncomeLoss": {"units": {"USD": ni}}},
                              "dei": {"EntityCommonStockSharesOutstanding": {"units": {"shares": sh}}}}}
    raw = data["raw_close"]
    mcaps = {n: [{"date": d.strftime("%Y-%m-%d"), "marketCap": float(v) * SHARES} for d, v in raw[n].items()]
             for n in names}
    sectors = {n: f"sec{i % 3}" for i, n in enumerate(names)}
    return facts, mcaps, sectors


def groups(sector_of):
    by = {}
    for t, s in sector_of.items():
        if s:
            by.setdefault(s, []).append(t)
    return {s: m for s, m in by.items() if len(m) >= 5}


@pytest.fixture(autouse=True)
def _peer_groups(monkeypatch):
    monkeypatch.setattr(lab_value, "_default_peer_groups", groups)


def l7_loader(rows):
    return lambda members: {m: rows.get(m) for m in members}


def l8_loader(facts, mcaps, sectors):
    return lambda members: (facts, mcaps, sectors)


def consistent_perturb_after(data, day, seed=99):
    out = dict(data)
    rng = np.random.default_rng(seed)
    later = (data["adj_close"].index > day)[:, None]
    k = np.where(later, rng.uniform(0.3, 3.0, data["adj_close"].shape), 1.0)
    out["adj_close"] = data["adj_close"] * k
    out["raw_close"] = data["raw_close"] * k   # the same factor: no split appears
    out["raw_volume"] = data["raw_volume"] * np.where(later, 5.0, 1.0)
    return out


# ---------------------------------------------------------------------------
# Parity and lookahead
# ---------------------------------------------------------------------------

def test_l8_targets_equal_the_backtest_schedule():
    data = make_bars()
    facts, mcaps, sectors = l8_inputs(data)
    live = sb.family_schedules("l8", truncate(data, SIGNAL), set(), None, COST, extra_sessions=[FILL],
                               l8_loader=l8_loader(facts, mcaps, sectors))
    u = bt.l8_universe(data, set(), None)
    cal = u["calendar"]
    series = {n: lab_value.market_cap_series(v) for n, v in mcaps.items()}
    full = lab_value.l8_schedules(data["raw_close"].reindex(cal), data["adj_close"].reindex(cal), u["universe"],
                                  facts, sectors, series)
    assert live["schedules"]["cheap"][FILL] == full["schedules"]["cheap"][FILL]
    assert live["schedules"]["cheap"][FILL]


def test_l7_targets_equal_the_backtest_schedule():
    data = make_bars()
    rows = earnings_rows()
    live = sb.family_schedules("l7", truncate(data, SIGNAL), set(), None, COST, extra_sessions=[FILL],
                               l7_loader=l7_loader(rows))
    u = bt.price_universe(data, set(), None)
    inp = bt.l7_event_inputs(data, u, {m: rows.get(m) for m in u["members"]})
    # The backtest sees no event after SIGNAL here, so both see the same events.
    ev = inp["event_set"].usable
    ev = ev[ev["event_date"] <= SIGNAL]
    cal = u["calendar"]
    full = lab_events.l7_schedules(ev, data["raw_close"].reindex(cal), data["adj_close"].reindex(cal), u["universe"])
    for arm in ("all_reporters", "top_surprise"):
        got = {d: w for d, w in live["schedules"][arm].items() if d <= FILL}
        want = {d: w for d, w in full["schedules"][arm].items() if d <= FILL}
        assert got == want, arm


@pytest.mark.parametrize("family", ["l7", "l8"])
def test_perturbing_everything_after_the_signal_leaves_its_target_bit_identical(family):
    data = make_bars()
    rows = earnings_rows()
    facts, mcaps, sectors = l8_inputs(data)
    kw = {"l7_loader": l7_loader(rows)} if family == "l7" else {"l8_loader": l8_loader(facts, mcaps, sectors)}
    base = sb.family_schedules(family, data, set(), None, COST, **kw)["schedules"]
    bad = consistent_perturb_after(data, SIGNAL)
    if family == "l7":
        rows2 = {n: [({**r, "eps_actual": 50.0} if r["event_date"] > str(SIGNAL.date()) else r) for r in rs]
                 for n, rs in rows.items()}
        kw2 = {"l7_loader": l7_loader(rows2)}
    else:
        mc2 = {n: [({**r, "marketCap": r["marketCap"] * 40} if r["date"] > str(SIGNAL.date()) else r) for r in rs]
               for n, rs in mcaps.items()}
        kw2 = {"l8_loader": l8_loader(facts, mc2, sectors)}
    moved = sb.family_schedules(family, bad, set(), None, COST, **kw2)["schedules"]
    for key in base:
        assert {d: w for d, w in moved[key].items() if d <= FILL} == {d: w for d, w in base[key].items()
                                                                       if d <= FILL}, key


# ---------------------------------------------------------------------------
# Pre-event estimates (the paper leg's point-in-time estimate)
# ---------------------------------------------------------------------------

def test_an_estimate_is_snapshotted_before_its_report_and_frozen_after(tmp_path):
    rows = {"A": [{"symbol": "A", "event_date": "2027-01-20", "eps_actual": None, "eps_estimated": 1.0},
                  {"symbol": "A", "event_date": "2027-01-05", "eps_actual": 1.3, "eps_estimated": 1.1}]}
    now = datetime(2027, 1, 7, 7, 0, tzinfo=timezone.utc)
    assert sb.record_pre_event_estimates(tmp_path, rows, date(2027, 1, 6), now_utc=now) == 1
    book = json.loads(sb.estimates_path(tmp_path, "A").read_text())
    assert set(book) == {"2027-01-20"}   # the reported one was never snapshotted: no pre-report value seen
    # Revised before the report: updated. After the report: never touched again.
    rows["A"][0]["eps_estimated"] = 1.05
    sb.record_pre_event_estimates(tmp_path, rows, date(2027, 1, 19), now_utc=now)
    rows["A"][0].update(eps_actual=1.4, eps_estimated=1.39)   # the vendor's after-the-fact value
    sb.record_pre_event_estimates(tmp_path, rows, date(2027, 1, 20), now_utc=now)
    book = json.loads(sb.estimates_path(tmp_path, "A").read_text())
    assert book["2027-01-20"]["eps_estimated"] == 1.05 and book["2027-01-20"]["seen_on"] == "2027-01-19"
    out = sb.apply_pre_event_estimates(tmp_path, rows, paper_start=date(2027, 1, 4))
    by_date = {r["event_date"]: r for r in out["A"]}
    assert by_date["2027-01-20"]["eps_estimated"] == 1.05
    assert by_date["2027-01-05"]["eps_estimated"] is None          # no snapshot: not usable, never FMP's value
    old = sb.apply_pre_event_estimates(tmp_path, rows, paper_start=date(2027, 2, 1))
    assert {r["event_date"]: r["eps_estimated"] for r in old["A"]}["2027-01-05"] == 1.1   # warm-up keeps FMP's
    assert sb.apply_pre_event_estimates(tmp_path, {"B": None}, paper_start=None) == {"B": None}


# ---------------------------------------------------------------------------
# The builder pass: L7's event cadence and L8's quarterly target
# ---------------------------------------------------------------------------

def test_the_event_cadence_makes_every_session_a_signal_day():
    from shared.market_hours import is_nyse_trading_day as nyse

    assert ls_mod.is_signal_day(date(2027, 1, 6), "event", nyse) is True
    assert ls_mod.is_signal_day(date(2027, 1, 9), "event", nyse) is False   # a Saturday
    assert ls_mod.CADENCE["lab/l7_earnings_drift/top_surprise"] == "event"
    assert ls_mod.CADENCE["lab/l8_value/cheap"] == "quarterly"


def test_a_pass_writes_l7_and_l8_targets_and_no_change_records(lab):
    out = lab["out"]
    _freeze(out, "l7_earnings_drift", ["all_reporters", "top_surprise"])
    _freeze(out, "l8_value", ["cheap", "equal_weight"])
    rows = earnings_rows()
    facts, mcaps, sectors = l8_inputs(lab["data"])
    b = lab["builder"](NIGHT)
    b.events_fetch = lambda sym: rows.get(sym)
    b.value_facts_fetch = lambda sym: facts.get(sym, {})
    b.mcap_fetch = lambda sym, s, e: mcaps.get(sym)
    b.sector_of = sectors
    events = b.run()
    errors = [e for e in events if e.kind == "error"]
    assert not errors, errors
    trading = le.trading_sleeves(out)
    assert {"lab/l7_earnings_drift/all_reporters", "lab/l7_earnings_drift/top_surprise",
            "lab/l8_value/cheap"} <= set(trading)
    cheap = json.loads(sb.target_path(out, "lab/l8_value/cheap", SIGNAL).read_text())
    assert cheap["fill_day"] == "2019-04-01" and cheap["weights"] and cheap["cadence"] == "quarterly"
    for arm in ("all_reporters", "top_surprise"):
        sid = f"lab/l7_earnings_drift/{arm}"
        rec = json.loads(sb.target_path(out, sid, SIGNAL).read_text())
        assert rec["fill_day"] == "2019-04-01"
        assert rec.get("no_change") or rec["weights"]
        # A no-change record never reaches the replay or the trading step's plans.
        assert all(not r.get("no_change") for r in sb.read_targets(out, sid).values())
        assert sb.read_targets(out, sid, include_no_change=True)
    # The pass snapshotted the not-yet-reported estimates it saw.
    assert any((out / "lab_sleeves" / sb.ESTIMATES_DIRNAME).glob("*.json"))
