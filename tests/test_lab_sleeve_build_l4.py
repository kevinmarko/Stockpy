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


#: Review finding lr001: the as-traded closes must NOT be a constant multiple of
#: the adjusted ones (ratios and log-return volatility are scale-free, so a
#: constant multiple could not tell the two apart). Each ETF's as-traded close
#: loses its distributions over time; BIL, IEF and TLT, which pay most, lose more.
DISTRIBUTION_DECAY = {"BIL": 0.0002, "IEF": 0.00012, "TLT": 0.00014}


def make_bars(cal=CAL, seed=0):
    adj, raw, vol = {}, {}, {}
    for i, t in enumerate(list(et.L4_ETFS) + STOCKS):
        rng = np.random.default_rng(seed + i)
        close = 40 * np.exp(np.cumsum(rng.normal(0.0004 * ((i % 5) - 2), 0.004 + 0.002 * (i % 6), len(cal))))
        adj[t] = pd.Series(close, index=cal)
        decay = 0.00005 + DISTRIBUTION_DECAY.get(t, 0.0)
        raw[t] = pd.Series(close * 1.01 * np.exp(decay * (len(cal) - 1 - np.arange(len(cal)))), index=cal)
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
    assert sum(got["trend"][FILL].values()) == pytest.approx(1.0)
    assert sum(got["sixty_forty"][FILL].values()) == pytest.approx(1.0)        # the risk-matched control
    assert set(got["sixty_forty"][FILL]) <= {"SPY", "IEF", "BIL"}


def test_live_targets_use_adjusted_not_as_traded_closes():
    """lr001: the live builder's signals read dividend-adjusted closes, and the
    check is not vacuous: the as-traded closes would give another book."""
    data = make_bars()
    adj = data["adj_close"].loc[:SIGNAL]
    raw = data["raw_close"].loc[:SIGNAL]
    assert not np.allclose((raw / adj).to_numpy()[:, 0], (raw / adj).to_numpy()[0, 0])   # not a constant multiple
    got = live(data)["schedules"]
    cal = bt.lab_calendar(truncate(data, SIGNAL), [FILL])
    by_adj = et.l4_schedules(adj.reindex(index=cal, columns=list(et.L4_ETFS)))
    by_raw = et.l4_schedules(raw.reindex(index=cal, columns=list(et.L4_ETFS)))
    for key in ("trend", "sixty_forty"):
        assert got[key][FILL] == by_adj[key][FILL], key
    assert (by_raw["trend"][FILL] != by_adj["trend"][FILL]
            or by_raw["sixty_forty"][FILL] != by_adj["sixty_forty"][FILL])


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
    flag, family = ls.SNAPSHOT_CACHES["l4"]
    assert flag == "--etf-bars-cache" and ls.BARS_FAMILY["l4"] == "from2005"
    assert "l4" not in ls.EXTRA_CACHES          # a bar-store snapshot, never a dated cache (PR 2b)
    assert "l4" in ls.GROUP_ORDER
    assert ls.build_parser().parse_args(["--release-short", "l4"]).release_short == "l4"  # a held gap
    sched = ls.Scheduler(output_dir=tmp_path / "out", cache_dir=tmp_path / "cache",
                         candidates_reader=lambda: ["AAA"], now_utc=datetime(2026, 12, 1, 7, tzinfo=timezone.utc))
    argv = sched.argv("l4", date(2026, 11, 30))
    cache = argv[argv.index(flag) + 1]
    # The builder's l4 family reads the very file the scheduler names.
    assert family == sb.FAMILIES["l4"][1]
    assert cache.endswith(sb.bars_snapshot_name(sb.FAMILIES["l4"][1]))
    assert argv[argv.index("--bars-cache") + 1].endswith(sb.bars_snapshot_name("from2005"))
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
    assert (lab["cache"] / sb.bars_snapshot_name("l4_etf")).exists()
    # A second pass the same night writes nothing new and pushes nothing.
    before = {p: p.read_text() for p in (out / "lab_sleeves").rglob("*.json")}
    again = lab["builder"](NIGHT).run()
    assert {p: p.read_text() for p in (out / "lab_sleeves").rglob("*.json")} == before
    assert not [e for e in again if e.push]


# --- lr015/lr017: a late ETF bar never freezes a degraded book ---------------

class LateBar:
    """Serves the bars with ``symbol``'s ``day`` bar missing while ``late``."""

    def __init__(self, inner, symbol="DBC", day=SIGNAL):
        self.inner, self.symbol, self.day, self.late, self.calls = inner, symbol, day, True, 0

    def __call__(self, tickers, start, end, variant):
        self.calls += 1
        out = self.inner(tickers, start, end, variant)
        if self.late and self.symbol in out:
            out[self.symbol] = out[self.symbol].drop(index=self.day, errors="ignore")
        return out


@pytest.fixture()
def late_lab(lab):
    late = LateBar(lab["builder"](NIGHT).fetch)

    def builder(now):
        b = lab["builder"](now)
        b.fetch = late
        return b

    return {**lab, "builder": builder, "late": late}


def test_a_late_etf_bar_is_retried_before_the_fill_and_no_target_is_written(late_lab):
    out = late_lab["out"]
    events = late_lab["builder"](NIGHT).run()      # 02:30 ET: the fill day's session has not opened
    for sid in L4_ARMS:
        assert not sb.target_path(out, sid, SIGNAL).exists()
    retry = [e for e in events if e.kind == "retry" and e.subject == "l4"]
    assert retry and "DBC" in retry[0].detail and "never a smaller book" in retry[0].detail
    assert not [e for e in events if e.kind == "error"]
    assert late_lab["late"].calls == 4               # fetched, then the cache dropped and fetched once more
    assert not (late_lab["cache"] / sb.bars_snapshot_name("l4_etf")).exists()


def test_after_the_fill_cycle_opens_a_late_bar_is_an_error(late_lab):
    after_open = datetime(2019, 4, 1, 14, 0, tzinfo=timezone.utc)      # 10:00 ET on the fill day
    events = late_lab["builder"](after_open).run()
    err = [e for e in events if e.kind == "error" and e.subject == "l4"]
    assert err and "DBC" in err[0].detail and "fail closed" in err[0].detail and err[0].push
    for sid in L4_ARMS:
        assert not sb.target_path(late_lab["out"], sid, SIGNAL).exists()


def test_once_the_bar_arrives_the_full_book_is_written(late_lab):
    late_lab["builder"](NIGHT).run()
    late_lab["late"].late = False
    late_lab["builder"](NIGHT).run()
    rec = json.loads(sb.target_path(late_lab["out"], "lab/l4_etf_trend/trend", SIGNAL).read_text())
    fam = sb.family_schedules("l4", truncate(late_lab["data"], SIGNAL), set(), None, COST, extra_sessions=[FILL])
    assert rec["weights"] == dict(sorted(fam["schedules"]["trend"][FILL].items()))
    assert not next(r for r in fam["extras"]["rebalance_log"] if r["fill_day"] == "2019-04-01")["missing"]


def test_a_gap_month_is_never_written_and_is_pushed_once(lab):
    """A missing close inside DBC's 60-session window: the backtest would
    renormalize over eight slots; the live sleeves write nothing for either arm
    and the operator is told once."""
    lab["data"]["adj_close"].loc[CAL[CAL.get_loc(SIGNAL) - 10], "DBC"] = np.nan
    events = lab["builder"](NIGHT).run()
    for sid in L4_ARMS:
        assert not sb.target_path(lab["out"], sid, SIGNAL).exists()
    err = [e for e in events if e.kind == "error" and e.subject == "l4"]
    assert err and "DBC" in err[0].detail and err[0].push
    again = lab["builder"](NIGHT).run()
    err2 = [e for e in again if e.kind == "error" and e.subject == "l4"]
    assert err2 and not err2[0].push                   # logged again, pushed once
