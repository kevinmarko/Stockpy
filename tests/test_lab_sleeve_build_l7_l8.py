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
from execution import lab_files
from execution import lab_sleeves as ls_mod
from scripts import lab_backtest as bt
from scripts import lab_guards, lab_scheduler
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
    rows["S01"] = rows["S01"] + [{"symbol": "S01", "event_date": "2019-04-25", "eps_actual": None,
                                  "eps_estimated": 0.9, "revenue_actual": None, "revenue_estimated": None}]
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
    # The pass snapshotted the not-yet-reported estimate it saw, and only that one
    # (every other row already carries its actual: post-report data).
    est = sorted(p.name for p in (out / "lab_sleeves" / sb.ESTIMATES_DIRNAME).glob("*.json"))
    assert est == ["S01.json"]
    assert json.loads(sb.estimates_path(out, "S01").read_text()) == {
        "2019-04-25": {"eps_estimated": 0.9, "seen_on": "2019-03-29", "seen_on_et": "2019-04-01",
                       "at": NIGHT.isoformat()}}


# ---------------------------------------------------------------------------
# Operator decisions of 2026-11-30 and review findings lr004/lr028, lr007/lr023,
# lr008/lr022, lr010 (the L7/L8 paths)
# ---------------------------------------------------------------------------

NIGHT2 = datetime(2019, 4, 2, 6, 30, tzinfo=timezone.utc)    # 02:30 ET after the 2019-04-01 session
L7_ALL = "lab/l7_earnings_drift/all_reporters"


def _l7_l8_builder(lab, rows, facts, mcaps, sectors, now=NIGHT):
    b = lab["builder"](now)
    b.events_fetch = lambda sym: rows.get(sym)
    b.value_facts_fetch = lambda sym: facts.get(sym, {})
    b.mcap_fetch = lambda sym, s, e: mcaps.get(sym)
    b.sector_of = sectors
    return b


def test_an_estimate_is_never_written_on_or_after_its_report_day_or_once_its_actual_is_in(tmp_path):
    # lr004/lr028: pinned_end lags the pass's ET date. A pass during the report
    # day (ET), or a row that already has its actual, never writes the snapshot.
    row = {"symbol": "A", "event_date": "2027-01-11", "eps_actual": None, "eps_estimated": 1.0}
    pinned = date(2027, 1, 8)                                      # Friday
    early = datetime(2027, 1, 9, 12, 0, tzinfo=timezone.utc)       # Saturday ET
    assert sb.record_pre_event_estimates(tmp_path, {"A": [row]}, pinned, now_utc=early) == 1
    # Monday 21:30 ET (the report is in): pinned is still Friday, the vendor revised it.
    late = datetime(2027, 1, 12, 2, 30, tzinfo=timezone.utc)
    revised = {**row, "eps_estimated": 1.39}
    assert sb.record_pre_event_estimates(tmp_path, {"A": [revised]}, pinned, now_utc=late) == 0
    # Same pass time but before the ET report day, with the actual already in the row.
    sunday = datetime(2027, 1, 10, 15, 0, tzinfo=timezone.utc)
    assert sb.record_pre_event_estimates(tmp_path, {"A": [{**revised, "eps_actual": 1.4}]}, pinned,
                                         now_utc=sunday) == 0
    book = json.loads(sb.estimates_path(tmp_path, "A").read_text())
    assert book["2027-01-11"]["eps_estimated"] == 1.0 and book["2027-01-11"]["seen_on_et"] == "2027-01-09"


@pytest.mark.parametrize("family", ["l7", "l8"])
def test_a_failed_member_fetch_writes_no_target_and_the_next_pass_does(lab, family):
    # lr007/lr023, decision 4(a): a failed fetch is never read as "no events"
    # or "no market value" (which would freeze a spurious sell).
    out = lab["out"]
    if family == "l7":
        _freeze(out, "l7_earnings_drift", ["all_reporters", "top_surprise"])
        sid = L7_ALL
    else:
        _freeze(out, "l8_value", ["cheap", "equal_weight"])
        sid = "lab/l8_value/cheap"
    rows = earnings_rows()
    facts, mcaps, sectors = l8_inputs(lab["data"])
    b = _l7_l8_builder(lab, rows, facts, mcaps, sectors)
    if family == "l7":
        b.events_fetch = lambda sym: None if sym == "S03" else rows.get(sym)
    else:
        b.mcap_fetch = lambda sym, s, e: None if sym == "S03" else mcaps.get(sym)
    events = b.run()
    errs = [e for e in events if e.kind == "error" and e.subject == family]
    assert errs and "fetch incomplete" in errs[0].detail and "retried next pass" in errs[0].detail
    assert not sb.target_path(out, sid, SIGNAL).exists()
    again = _l7_l8_builder(lab, rows, facts, mcaps, sectors).run()
    assert not [e for e in again if e.kind == "error"]
    assert sb.target_path(out, sid, SIGNAL).exists()


def test_the_first_fill_buys_the_book_open_that_day(lab):
    # Decision 3: the sleeve starts at a fill with the book the backtest holds
    # then, even when the schedule does not change on that session.
    out = lab["out"]
    _freeze(out, "l7_earnings_drift", ["all_reporters", "top_surprise"])
    rows = earnings_rows()
    facts, mcaps, sectors = l8_inputs(lab["data"])
    _l7_l8_builder(lab, rows, facts, mcaps, sectors).run()
    fam = sb.family_schedules("l7", truncate(lab["data"], SIGNAL), {"SPY"}, None, COST, extra_sessions=[FILL],
                              l7_loader=l7_loader(rows))
    sch = fam["schedules"]["all_reporters"]
    open_book = sch[max(d for d in sch if d <= FILL)]
    assert open_book
    rec = json.loads(sb.target_path(out, L7_ALL, SIGNAL).read_text())
    assert rec["first_fill"] is True and rec.get("no_change") is None
    assert rec["weights"] == {k: v for k, v in sorted(open_book.items())}


def test_an_event_whose_actual_arrives_a_night_late_is_caught_up_at_the_next_fill(lab):
    # lr008/lr022: every name reported on 2019-01-15 (held to mid-April), so the
    # recomputed schedule does not change on 04-02. Night 1 sees one member's
    # 2019-03-29 report with no actual yet, so the 04-01 fill misses it. Night 2
    # sees the actual; the recomputed book holds it from 04-01, so the 04-02
    # fill buys it (a counted catch-up), never a frozen "no change".
    out = lab["out"]
    _freeze(out, "l7_earnings_drift", ["all_reporters", "top_surprise"])
    facts, mcaps, sectors = l8_inputs(lab["data"])

    def row(n, d, actual):
        return {"symbol": n, "event_date": d, "eps_actual": actual, "eps_estimated": 1.0,
                "revenue_actual": None, "revenue_estimated": None}

    u = bt.price_universe(truncate(lab["data"], SIGNAL), {"SPY"}, None)
    late = sorted(u["universe"][max(u["universe"])])[0]          # a member on the 03-29 report
    base = {n: [row(n, "2019-01-15", 1.0 + 0.01 * k)] for k, n in enumerate(NAMES) if n != late}
    night1 = {**base, late: [row(late, "2019-03-29", None)]}
    _l7_l8_builder(lab, night1, facts, mcaps, sectors).run()
    first = json.loads(sb.target_path(out, L7_ALL, SIGNAL).read_text())
    assert first["first_fill"] is True and first["weights"] and late not in first["weights"]
    night2 = {**base, late: [row(late, "2019-03-29", 1.3)]}
    events = _l7_l8_builder(lab, night2, facts, mcaps, sectors, now=NIGHT2).run()
    rec = json.loads(sb.target_path(out, L7_ALL, FILL).read_text())     # signal 04-01, fill 04-02
    assert rec["fill_day"] == "2019-04-02" and rec.get("no_change") is None
    assert late in rec["weights"] and rec["catch_up"] is True and rec["catch_up_detail"]["added"] == [late]
    assert any(e.kind == "catch_up" and e.subject == L7_ALL for e in events)
    assert any(e.kind == "schedule_drift" for e in events)            # the frozen 04-01 file is kept
    assert json.loads(sb.target_path(out, L7_ALL, SIGNAL).read_text()) == first


def test_l7_estimates_are_snapshotted_before_l7_is_decided(lab):
    # Decision 4(d): from the first pass after merge, not from L7's paper start.
    rows = {n: [{"symbol": n, "event_date": "2019-05-02", "eps_actual": None, "eps_estimated": 2.0}]
            for n in ("S01", "S02")}
    facts, mcaps, sectors = l8_inputs(lab["data"])
    events = _l7_l8_builder(lab, rows, facts, mcaps, sectors).run()
    assert le.read_record(le.group_path(lab["out"], "l7_earnings_drift")) is None    # L7 not decided
    assert sorted(p.name for p in (lab["out"] / "lab_sleeves" / sb.ESTIMATES_DIRNAME).glob("*.json")) == [
        "S01.json", "S02.json"]
    assert any(e.kind == "estimates_snapshot" for e in events)
    # Once L7 is decided not to trade, the snapshots stop.
    le_path = le.group_path(lab["out"], "l7_earnings_drift")
    le_path.write_text(json.dumps({"group": "l7_earnings_drift", "trades": False}))
    rows2 = {"S09": [{"symbol": "S09", "event_date": "2019-05-02", "eps_actual": None, "eps_estimated": 2.0}]}
    _l7_l8_builder(lab, rows2, facts, mcaps, sectors).run()
    assert not sb.estimates_path(lab["out"], "S09").exists()


def test_a_rehearsal_keeps_l7_and_l8_caches_out_of_the_scheduler_cache(lab, tmp_path):
    # lr010 (the L7/L8 paths): a rehearsal's per-symbol caches go to its scratch folder.
    out = lab["out"]
    rows = earnings_rows()
    facts, mcaps, sectors = l8_inputs(lab["data"])
    sched_cache = tmp_path / "scheduler"
    scratch = tmp_path / "rehearsal"
    summary = sb.rehearse(SIGNAL.date(), scratch, output_dir=out, cache_dir=sched_cache,
                          candidates=out / "lab_studies" / "lab_candidates.txt",
                          exclusions=out / "lab_studies" / "lab_exclusions.txt", fetch=lab["fetch"],
                          skip_l3=True, with_l7_l8=True, sector_of=sectors,
                          events_fetch=lambda s: rows.get(s), value_facts_fetch=lambda s: facts.get(s, {}),
                          mcap_fetch=lambda s, a, b: mcaps.get(s))
    assert "error" not in summary["arms"].get("l7", {}) and "error" not in summary["arms"].get("l8", {})
    names = sorted(p.name for p in (scratch / "cache").glob("*.pkl"))
    assert names == ["l7_events_2019-03-29.pkl", "l8_facts_2019-03-29.pkl", "l8_mcaps_2019-03-29.pkl"]
    assert not list(sched_cache.glob("l7_*")) and not list(sched_cache.glob("l8_*"))


# --- batch review 17 br006: the dated l7_events cache family is pruned --------------------------

def _touch_l7(cache, days):
    for d in days:
        (cache / f"l7_events_{d}.pkl").write_bytes(b"x")


def test_br17_006_old_l7_event_caches_are_pruned_keeping_the_newest_and_the_pinned_one(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    old = ["2019-02-01", "2019-02-10", "2019-03-01", "2019-03-10"]
    recent = ["2019-03-25", "2019-03-26", "2019-03-27", "2019-03-28", "2019-03-29"]
    _touch_l7(cache, old + recent)
    others = ["l8_facts_2019-01-01.pkl", "l7_events_2019-01-01.pkl.bak", "l7_events_notadate.pkl",
              "xl7_events_2019-01-01.pkl", "l3_facts_2019-01-01.pkl"]
    for n in others:
        (cache / n).write_bytes(b"x")
    removed = sb.prune_l7_event_caches(cache, "2019-03-29")
    left = sorted(p.name for p in cache.glob("l7_events_*.pkl") if p.name.startswith("l7_events_2"))
    assert sorted(removed) == sorted(f"l7_events_{d}.pkl" for d in old)
    assert left == [f"l7_events_{d}.pkl" for d in recent]           # inside the window: kept
    assert all((cache / n).exists() for n in others)                  # only the exact pattern is touched
    assert (cache / "l7_events_2019-03-29.pkl").exists()              # the pinned file is never removed


def test_br17_006_the_newest_few_survive_even_when_all_are_older_than_the_window(tmp_path):
    cache = tmp_path
    _touch_l7(cache, ["2019-01-01", "2019-01-02", "2019-01-03", "2019-01-04", "2019-01-05"])
    sb.prune_l7_event_caches(cache, "2019-03-29")
    left = sorted(p.name for p in cache.glob("l7_events_*.pkl"))
    assert left == [f"l7_events_2019-01-0{i}.pkl" for i in (3, 4, 5)]      # newest sb.L7_EVENT_CACHE_KEEP


def test_br17_006_pruning_never_raises_and_logs_a_failed_delete(tmp_path, monkeypatch, caplog):
    cache = tmp_path
    _touch_l7(cache, ["2019-01-01", "2019-01-02", "2019-01-03", "2019-01-04", "2019-01-05", "2019-01-06"])
    real = sb.Path.unlink

    def boom(self, *a, **k):
        if self.name == "l7_events_2019-01-01.pkl":
            raise PermissionError("nope")
        return real(self, *a, **k)

    monkeypatch.setattr(sb.Path, "unlink", boom)
    with caplog.at_level("WARNING", logger="execution.lab_files"):
        removed = sb.prune_l7_event_caches(cache, "2019-03-29")
    assert "l7_events_2019-01-01.pkl" not in removed and "l7_events_2019-01-02.pkl" in removed
    assert any("l7_events_2019-01-01.pkl" in r.getMessage() for r in caplog.records)
    assert sb.prune_l7_event_caches(cache / "missing", "2019-03-29") == []   # unreadable dir: no raise
    assert sb.prune_l7_event_caches(cache, "not-a-date") == []                # bad pin: nothing deleted


def test_br17_006_a_nightly_pass_prunes_the_stale_cache(lab):
    rows = {n: [{"symbol": n, "event_date": "2019-05-02", "eps_actual": None, "eps_estimated": 2.0}]
            for n in ("S01", "S02")}
    facts, mcaps, sectors = l8_inputs(lab["data"])
    b = _l7_l8_builder(lab, rows, facts, mcaps, sectors)
    cache = b.symbol_cache_dir
    cache.mkdir(parents=True, exist_ok=True)
    _touch_l7(cache, ["2018-06-01", "2018-06-02", "2018-06-03", "2018-06-04", "2018-06-05"])
    b.run()
    names = sorted(p.name for p in cache.glob("l7_events_*.pkl"))
    assert "l7_events_2018-06-01.pkl" not in names and "l7_events_2018-06-02.pkl" not in names
    assert f"l7_events_{SIGNAL.date()}.pkl" in names


# -- the builder keeps the cache a pending L7 --freeze reads ------------------

_STALE_L7 = ("2018-06-01", "2018-06-02", "2018-06-03", "2018-06-04", "2018-06-05")
#: Older than every file in ``_STALE_L7``, so neither the keep-3 nor the age rule saves it.
_PENDING_L7 = "2018-01-02"


def _l7_stale_cache(lab, record: str | None):
    """A builder whose cache holds stale L7 files; ``record`` is L7's coverage record text."""
    rows = {n: [{"symbol": n, "event_date": "2019-05-02", "eps_actual": None, "eps_estimated": 2.0}]
            for n in ("S01", "S02")}
    facts, mcaps, sectors = l8_inputs(lab["data"])
    b = _l7_l8_builder(lab, rows, facts, mcaps, sectors)
    cache = b.symbol_cache_dir
    cache.mkdir(parents=True, exist_ok=True)
    _touch_l7(cache, [_PENDING_L7, *_STALE_L7])
    if record is not None:
        lab_guards.coverage_path(lab["out"], "l7_earnings_drift").write_text(record)
    return b, cache


def _l7_dates_left(cache):
    return {p.name[len("l7_events_"):-len(".pkl")] for p in cache.glob("l7_events_*.pkl")}


def test_the_builder_keeps_the_cache_l7s_coverage_record_names(lab):
    b, cache = _l7_stale_cache(lab, json.dumps({"end": _PENDING_L7}))
    b.run()
    left = _l7_dates_left(cache)
    assert _PENDING_L7 in left                                   # a pending --freeze reads it
    assert "2018-06-01" not in left                              # the rest is still pruned


@pytest.mark.parametrize("record", ["{not json", "{}", '{"end": "soon"}', "[]", "null"])
def test_a_coverage_record_without_a_readable_end_raises(tmp_path, record):
    path = tmp_path / "l7_earnings_drift_coverage.json"
    assert lab_files.coverage_record_ends(path) == []            # no record: no date is needed
    path.write_text(record)
    with pytest.raises((ValueError, KeyError, TypeError)):
        lab_files.coverage_record_ends(path)


def test_the_builder_deletes_nothing_when_l7s_coverage_record_is_unreadable(lab, caplog):
    b, cache = _l7_stale_cache(lab, "{not json")
    with caplog.at_level("WARNING", logger="lab_sleeve_build"):
        b.run()
    assert set(_STALE_L7) | {_PENDING_L7} <= _l7_dates_left(cache)
    assert any("l7: caches not pruned" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("prune", [True, False])
def test_the_scheduler_stage_prunes_only_when_the_scheduler_does(lab, monkeypatch, prune):
    seen = []
    monkeypatch.setattr(sb.SleeveBuilder, "run", lambda self: seen.append(self.prune_caches) or [])
    sched = lab_scheduler.Scheduler(output_dir=lab["out"], cache_dir=lab["out"] / "c", now_utc=NIGHT,
                                    prune_caches=prune)
    sb.scheduler_stage(sched)
    assert seen == [prune]


def test_a_builder_with_pruning_off_deletes_nothing(lab):
    b, cache = _l7_stale_cache(lab, None)
    b.prune_caches = False
    b._prune_l7_caches(str(SIGNAL.date()))
    assert set(_STALE_L7) | {_PENDING_L7} <= _l7_dates_left(cache)
    b.prune_caches = True                                        # the same call would have pruned
    b._prune_l7_caches(str(SIGNAL.date()))
    assert "2018-06-01" not in _l7_dates_left(cache)


@pytest.mark.parametrize("args, prunes", [
    (("--output-dir", "OUT"), False),                            # the shared cache, unknown records
    (("--output-dir", "OUT", "--cache-dir", "CACHE"), True),
    (("--cache-dir", "CACHE"), True),
    ((), True),
])
def test_the_run_cli_follows_the_schedulers_pruning_rule(tmp_path, monkeypatch, args, prunes):
    seen = []
    monkeypatch.setattr(sb, "_default_paths", lambda: (tmp_path / "out", tmp_path / "caches"))
    monkeypatch.setattr(sb.SleeveBuilder, "run", lambda self: seen.append(self.prune_caches) or [])
    paths = {"OUT": str(tmp_path / "other"), "CACHE": str(tmp_path / "own")}
    assert sb.main(["--run", "--dry-run", *[paths.get(a, a) for a in args]]) == 0
    assert seen == [prunes]
