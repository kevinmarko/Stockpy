"""L4's live targets (scripts/lab_sleeve_build.py, family ``l4``): the paper
sleeves lab/l4_etf_trend/{sixty_forty,trend} trade the backtest's own schedule
(validation/lab_etf_trend.py), and nothing after a signal day changes its
target. Synthetic bars and the root conftest's per-test lab database; no
network, no order."""
from __future__ import annotations

import json
from datetime import date, datetime, timezone

import numpy as np
import pandas as pd
import pytest

from execution import lab_eligibility as le
from execution import lab_sleeves as ls_mod
from scripts import lab_backtest as bt
from scripts import lab_scheduler as ls
from scripts import lab_sleeve_build as sb
from validation import lab_etf_trend as et
from tests.test_lab_sleeve_build import COST, FakeFetch, _freeze, perturb_after, truncate

CAL = pd.bdate_range("2016-01-04", "2019-12-31")
SIGNAL = pd.Timestamp("2019-03-29")
FILL = pd.Timestamp("2019-04-01")
STOCKS = [f"S{i:02d}" for i in range(12)]
L4_ARMS = ("lab/l4_etf_trend/sixty_forty", "lab/l4_etf_trend/trend")


def make_bars(cal=CAL, seed=0):
    adj, raw, vol = {}, {}, {}
    for i, t in enumerate(list(et.L4_ETFS) + STOCKS):
        rng = np.random.default_rng(seed + i)
        close = 40 * np.exp(np.cumsum(rng.normal(0.0004 * ((i % 5) - 2), 0.004 + 0.002 * (i % 6), len(cal))))
        adj[t] = pd.Series(close, index=cal)
        raw[t] = pd.Series(close * 1.01, index=cal)
        vol[t] = pd.Series(rng.integers(200_000, 5_000_000, len(cal)).astype(float), index=cal)
    n = len(adj)
    return {"adj_close": pd.DataFrame(adj), "raw_close": pd.DataFrame(raw), "raw_volume": pd.DataFrame(vol),
            "requested": n, "fetched_returns": n, "fetched_universe": n, "end": str(cal[-1].date())}


def live(data, **kw):
    return sb.family_schedules("l4", truncate(data, SIGNAL), set(), None, COST, extra_sessions=[FILL], **kw)


def test_l4_arms_are_wired_monthly_in_the_builder_and_the_trading_step():
    for sid in L4_ARMS:
        assert sb.ARMS[sid].family == "l4" and sb.ARMS[sid].cadence == "monthly"
        assert ls_mod.CADENCE[sid] == "monthly"
    assert sb.FAMILIES["l4"] == ("l4", "l4_etf")
    assert "l4_etf_trend" in le.LIVE_GROUPS
    assert "l4_etf_trend" not in le.RANDOM_SERVES and "l4_etf_trend" not in le.EQUAL_WEIGHT_GATE_READS


def test_live_targets_equal_the_backtest_books():
    data = make_bars()
    got = live(data)["schedules"]
    cal = bt.lab_calendar(data)
    built = et.build_l4_books(data["adj_close"].reindex(index=cal, columns=list(et.L4_ETFS)), COST,
                              trade_prices=data["raw_close"].reindex(cal))
    for key in ("trend", "sixty_forty"):
        assert got[key][FILL], key
        assert got[key][FILL] == built["schedules"][key][FILL]
        assert tuple(sorted(got[key][FILL])) == built["books"][key].holdings[FILL]
    assert got["sixty_forty"][FILL] == {"SPY": 0.6, "IEF": 0.4}
    assert sum(got["trend"][FILL].values()) == pytest.approx(1.0)


def test_perturbing_every_bar_after_the_signal_leaves_its_target_bit_identical():
    data = make_bars()
    base = sb.family_schedules("l4", data, set(), None, COST)["schedules"]
    moved = sb.family_schedules("l4", perturb_after(data, SIGNAL), set(), None, COST)["schedules"]
    for key in base:
        assert moved[key].get(FILL) == base[key].get(FILL), key
        earlier = {f: w for f, w in base[key].items() if f <= FILL}
        assert {f: w for f, w in moved[key].items() if f <= FILL} == earlier


def test_the_next_session_placeholder_equals_a_run_with_the_real_next_bar():
    data = make_bars()
    with_bar = sb.family_schedules("l4", truncate(data, FILL), set(), None, COST)
    placeholder = live(data)
    without = sb.family_schedules("l4", truncate(data, SIGNAL), set(), None, COST)
    for key in with_bar["schedules"]:
        assert placeholder["schedules"][key][FILL] == with_bar["schedules"][key][FILL]
        assert FILL not in without["schedules"][key]
    assert placeholder["universe"] == {} and placeholder["results"] == {}   # no stock universe


def test_the_scheduler_and_the_builder_share_the_etf_bars_cache(tmp_path):
    flag, name = ls.EXTRA_CACHES["l4"]
    assert flag == "--etf-bars-cache" and ls.BARS_FAMILY["l4"] == "from2005"
    assert "l4" in ls.GROUP_ORDER
    assert ls.build_parser().parse_args(["--release-short", "l4"]).release_short == "l4"  # a held gap
    sched = ls.Scheduler(output_dir=tmp_path / "out", cache_dir=tmp_path / "cache",
                         candidates_reader=lambda: ["AAA"], now_utc=datetime(2026, 12, 1, 7, tzinfo=timezone.utc))
    argv = sched.argv("l4", date(2026, 11, 30))
    cache = argv[argv.index(flag) + 1]
    assert cache.endswith(f"{sb.FAMILIES['l4'][1]}_bars_2026-11-30.pkl")
    assert argv[argv.index("--bars-cache") + 1].endswith("from2005_bars_2026-11-30.pkl")
    # Same symbols and start in both, so the bars-cache key matches too.
    assert bt.DEFAULT_STARTS[sb.FAMILIES["l4"][0]] == bt.DEFAULT_STARTS["l4"]


@pytest.fixture()
def lab(tmp_path, monkeypatch):
    from execution import paper_lab_ledger
    from settings import settings

    monkeypatch.setattr(settings, "PAPER_LAB_START_DATE", "2019-04-01")
    paper_lab_ledger.ensure_lab_ledger()
    out = tmp_path / "out"
    (out / "lab_studies").mkdir(parents=True)
    cand = out / "lab_studies" / "lab_candidates.txt"
    cand.write_text("# test\n" + "\n".join(STOCKS) + "\nSPY\n")
    excl = out / "lab_studies" / "lab_exclusions.txt"
    excl.write_text("\n".join(et.L4_ETFS) + "\n")
    data = make_bars()
    fetch = FakeFetch(data)
    _freeze(out, "l4_etf_trend", ["trend", "sixty_forty"])

    def builder(now):
        return sb.SleeveBuilder(output_dir=out, cache_dir=tmp_path / "cache", now_utc=now,
                                candidates_file=lambda: cand, exclusions_file=lambda: excl, fetch=fetch,
                                vix_reader=lambda: pd.Series(dtype=float), guards_fn=lambda _o: {})

    return {"out": out, "builder": builder, "data": data, "cache": tmp_path / "cache"}


NIGHT = datetime(2019, 4, 1, 6, 30, tzinfo=timezone.utc)  # 02:30 ET after the 2019-03-29 session


def test_a_builder_pass_writes_the_l4_targets_once_and_nothing_for_the_stock_controls(lab):
    events = lab["builder"](NIGHT).run()
    out = lab["out"]
    assert set(le.trading_sleeves(out)) == set(L4_ARMS)
    fam = sb.family_schedules("l4", truncate(lab["data"], SIGNAL), set(), None, COST, extra_sessions=[FILL])
    for sid in L4_ARMS:
        rec = json.loads(sb.target_path(out, sid, SIGNAL).read_text())
        assert rec["fill_day"] == "2019-04-01" and rec["cadence"] == "monthly" and rec["family"] == "l4"
        assert rec["universe_date"] is None and rec["written_late"] is False
        assert rec["weights"] == dict(sorted(fam["schedules"][sb.ARMS[sid].key][FILL].items()))
    assert not (le.eligibility_dir(out) / le.RANDOM_FILE).exists()
    assert not (le.eligibility_dir(out) / le.EQUAL_WEIGHT_FILE).exists()
    assert any(e.kind == "targets_written" for e in events)
    assert (lab["cache"] / "l4_etf_bars_2019-03-29.pkl").exists()
    # A second pass the same night writes nothing new and pushes nothing.
    before = {p: p.read_text() for p in (out / "lab_sleeves").rglob("*.json")}
    again = lab["builder"](NIGHT).run()
    assert {p: p.read_text() for p in (out / "lab_sleeves").rglob("*.json")} == before
    assert not [e for e in again if e.push]
