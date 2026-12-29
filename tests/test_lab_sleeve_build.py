"""Tests for scripts/lab_sleeve_build.py (paper lab phase 2, C1 PR 1).

The live target builder must trade the same rule as the backtest: on the same
bars, a live target for signal day s equals the backtest's schedule at s's
fill day (parity), and nothing after s can change it (lookahead perturbation).
No network: bars, facts, VIX and the holiday calendar are synthetic; the lab
database is the root conftest's per-test file. Nothing here places an order.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from execution import lab_eligibility as le
from execution import lab_sleeve_store
from execution.cost_model import TieredCostModel
from scripts import lab_backtest as bt
from scripts import lab_scheduler as ls
from scripts import lab_sleeve_build as sb
from tests.test_lab_ml_ranker import make_companyfacts
from validation import lab_books, lab_ml_ranker, lab_price_books, lab_quality
from validation.lab_stats import LAB_GATE_BASIS

N_NAMES = 40
CAL = pd.bdate_range("2016-01-04", "2019-12-31")
SIGNAL = pd.Timestamp("2019-03-29")   # last session of March, of Q1 and of its week
FILL = pd.Timestamp("2019-04-01")
NAMES = [f"S{i:02d}" for i in range(N_NAMES)]


def make_bars(cal=CAL, names=NAMES, seed=0):
    adj, raw, vol = {}, {}, {}
    for i, t in enumerate(list(names) + ["SPY"]):
        rng = np.random.default_rng(seed + i)
        close = 20 * np.exp(np.cumsum(rng.normal(0.0003 * (i % 7) - 0.0005, 0.012 + 0.0005 * (i % 9), len(cal))))
        adj[t] = pd.Series(close, index=cal)
        raw[t] = pd.Series(close * 1.02, index=cal)
        vol[t] = pd.Series(rng.integers(200_000, 5_000_000, len(cal)).astype(float), index=cal)
    return {"adj_close": pd.DataFrame(adj), "raw_close": pd.DataFrame(raw), "raw_volume": pd.DataFrame(vol),
            "requested": len(names) + 1, "fetched_returns": len(names) + 1, "fetched_universe": len(names) + 1,
            "end": str(cal[-1].date())}


def truncate(data, day):
    out = dict(data)
    for k in ("adj_close", "raw_close", "raw_volume"):
        out[k] = data[k].loc[:day]
    return out


def perturb_after(data, day, seed=99):
    out = dict(data)
    rng = np.random.default_rng(seed)
    for k in ("adj_close", "raw_close", "raw_volume"):
        f = data[k].copy()
        later = f.index > day
        f.loc[later] = f.loc[later] * rng.uniform(0.3, 3.0, size=f.loc[later].shape)
        out[k] = f
    return out


VIX = pd.Series(np.where(np.arange(len(CAL)) % 40 == 0, 32.0, 18.0), index=CAL)


def l3_inputs(cal=CAL, names=NAMES):
    facts, fund = {}, {}
    for i, s in enumerate(names):
        filed = pd.date_range(cal[0], cal[-1], freq="QE") + pd.Timedelta(days=40)
        rng = np.random.default_rng(sum(map(ord, s)))
        facts[s] = pd.DataFrame({"accrual_ratio": rng.normal(0, 0.05, len(filed)),
                                 "gross_profitability": rng.normal(0.3, 0.1, len(filed))}, index=filed)
        q = pd.date_range(cal[0], cal[-1], freq="QE")
        rep = q + pd.Timedelta(days=35)
        fund[s] = pd.DataFrame({"report_date": rep, "as_of_day": rep,
                                "eps": 1.0 + 0.1 * ((i + np.arange(len(q))) % 4) + 0.01 * i,
                                "debt_to_equity": 0.5 + 0.05 * i, "market_cap": 1e9 * (i + 1)})
    sectors = {n: f"sec{i % 3}" for i, n in enumerate(names)}
    return facts, fund, sectors


def loader(facts, fund, sectors):
    return lambda members: (facts, fund, sectors)


COST = TieredCostModel()
#: L2's registered constants scaled to these 2016-2019 bars (its own tests: tests/test_lab_sleeve_build_l2.py).
L2_SMALL = lab_ml_ranker.L2Params(panel_start="2017-01-01", walk_forward_start="2018-07-01",
                                  min_train_months=6, min_train_rows=200, min_child_samples=20,
                                  n_estimators=20, ic_min_names=10, vol_min_returns=60, max_min_returns=10)


def live(family, data, **kw):
    return sb.family_schedules(family, truncate(data, SIGNAL), set(), None, COST, extra_sessions=[FILL], **kw)


# ---------------------------------------------------------------------------
# Parity: the live target equals the backtest's book on the same bars
# ---------------------------------------------------------------------------

def _book_weights(book, f):
    names = book.holdings[f]
    expo = float(book.exposure.loc[f])
    return {n: expo / len(names) for n in names} if names else {}


def _close(a, b):
    assert set(a) == set(b)
    for k in a:
        assert a[k] == pytest.approx(b[k], rel=1e-12, abs=1e-12)


def test_price_family_targets_equal_the_backtest_books():
    data = make_bars()
    got = live("price", data)["schedules"]
    u = bt.price_universe(data, set(), None)
    cal = u["calendar"]
    closes, trade = data["adj_close"].reindex(cal), data["raw_close"].reindex(cal)
    b5 = lab_price_books.build_l5_books(closes, u["universe"], COST, trade_prices=trade)["books"]
    b6 = lab_price_books.build_l6_books(closes, u["universe"], COST, trade_prices=trade)["books"]
    for key, book in (("losers", b5["losers"]), ("equal_weight", b5["equal_weight"]),
                      ("random", b5["control"]), ("low_vol", b6["low_vol"])):
        assert got[key][FILL], key
        _close(got[key][FILL], _book_weights(book, FILL))


def test_l1_targets_equal_the_backtest_books_including_managed_exposure():
    data = make_bars()
    fam = live("l1", data, vix=VIX)
    u = bt.l1_universe(data, set(), None)
    cal = u["calendar"]
    built = lab_books.build_l1_books(data["adj_close"].reindex(cal), u["universe"],
                                     data["raw_close"]["SPY"].reindex(cal), VIX, COST,
                                     trade_prices=data["raw_close"].reindex(cal))
    for key in ("raw", "managed"):
        assert fam["schedules"][key][FILL], key
        _close(fam["schedules"][key][FILL], _book_weights(built["books"][key], FILL))
    managed_invested = sum(fam["schedules"]["managed"][FILL].values())
    assert 0 < managed_invested <= 1.0


def test_l3_targets_equal_the_backtest_books():
    data = make_bars()
    facts, fund, sectors = l3_inputs()
    fam = live("l3", data, l3_loader=loader(facts, fund, sectors))
    u = bt.l3_universe(data, set(), None)
    cal = u["calendar"]
    built = lab_quality.build_l3_books(data["adj_close"].reindex(cal), data["raw_close"].reindex(cal),
                                       u["universe"], facts, fund, sectors, COST,
                                       min_start=pd.Timestamp(bt.L3_STUDY_START))
    assert fam["schedules"]["multifactor"][FILL]
    for key in ("quality", "multifactor"):
        _close(fam["schedules"][key][FILL], _book_weights(built["books"][key], FILL)
               if built["books"][key].holdings.get(FILL) else {})


def test_the_read_path_still_matches_its_own_schedules():
    """lab_backtest's runner and the new ``schedules`` key describe the same book."""
    data = make_bars()
    u = bt.l1_universe(data, set(), None)
    cal = u["calendar"]
    built = lab_books.build_l1_books(data["adj_close"].reindex(cal), u["universe"],
                                     data["raw_close"]["SPY"].reindex(cal), VIX, COST)
    for key in ("raw", "managed", "control"):
        for f, w in built["schedules"][key].items():
            assert tuple(sorted(w)) == built["books"][key].holdings[f]


# ---------------------------------------------------------------------------
# Lookahead: nothing after the signal day changes its target
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("family", ["price", "l1", "l3"])
def test_perturbing_every_bar_after_the_signal_leaves_its_target_bit_identical(family):
    data = make_bars()
    facts, fund, sectors = l3_inputs()
    kw = {"vix": VIX} if family == "l1" else {}
    if family == "l3":
        kw["l3_loader"] = loader(facts, fund, sectors)
    base = sb.family_schedules(family, data, set(), None, COST, **kw)["schedules"]
    bad = perturb_after(data, SIGNAL)
    kw2 = dict(kw)
    if family == "l1":
        kw2["vix"] = VIX.where(VIX.index <= SIGNAL, 99.0)
    if family == "l3":
        f2 = {s: f.assign(gross_profitability=np.where(f.index > SIGNAL, 9.0, f["gross_profitability"]))
              for s, f in facts.items()}
        fu2 = {s: f.assign(eps=np.where(f["as_of_day"] > SIGNAL, -50.0, f["eps"])) for s, f in fund.items()}
        kw2["l3_loader"] = loader(f2, fu2, sectors)
    moved = sb.family_schedules(family, bad, set(), None, COST, **kw2)["schedules"]
    for key in base:
        assert moved[key].get(FILL) == base[key].get(FILL), key


@pytest.mark.parametrize("family", ["price", "l1"])
def test_the_next_session_placeholder_equals_a_run_with_the_real_next_bar(family):
    data = make_bars()
    kw = {"vix": VIX} if family == "l1" else {}
    with_bar = sb.family_schedules(family, truncate(data, FILL), set(), None, COST, **kw)
    placeholder = sb.family_schedules(family, truncate(data, SIGNAL), set(), None, COST,
                                      extra_sessions=[FILL], **kw)
    without = sb.family_schedules(family, truncate(data, SIGNAL), set(), None, COST, **kw)
    for key in with_bar["schedules"]:
        assert placeholder["schedules"][key][FILL] == with_bar["schedules"][key][FILL]
        assert FILL not in without["schedules"][key]  # without it, the month is "not complete"
    # The placeholder adds a date, never a price.
    assert FILL in placeholder["calendar"] and FILL not in truncate(data, SIGNAL)["adj_close"].index


def test_universe_snapshot_is_select_universe_of_that_day():
    data = make_bars()
    fam = live("price", data)
    res = fam["results"][SIGNAL]
    assert tuple(res.symbols) == fam["universe"][SIGNAL]
    snap = sb.universe_snapshot(res, signal_day=SIGNAL, data_end="2019-03-29", candidates_sha="x")
    assert snap["rule"]["rule_version"] == 1 and snap["signal_day"] == "2019-03-29"
    assert snap["symbols_sha256"] and "FMP non-split-adjusted" in snap["source"]


# ---------------------------------------------------------------------------
# Calendar helpers
# ---------------------------------------------------------------------------

def nyse(d):
    from shared.market_hours import is_nyse_trading_day

    return is_nyse_trading_day(d)


@pytest.mark.parametrize("d, cadence, want", [
    (date(2026, 12, 31), "monthly", True),     # Jan 1 is a holiday
    (date(2026, 12, 31), "weekly", True),
    (date(2026, 12, 31), "quarterly", True),
    (date(2026, 12, 30), "monthly", False),
    (date(2027, 1, 8), "weekly", True),
    (date(2027, 1, 29), "quarterly", False),
    (date(2027, 1, 29), "monthly", True),
    (date(2027, 1, 2), "weekly", False),       # a Saturday
])
def test_is_signal_day(d, cadence, want):
    assert sb.is_signal_day(d, cadence, nyse) is want


def test_due_signal_days_from_the_start():
    assert sb.due_signal_days(date(2027, 1, 4), date(2027, 1, 15), "weekly", nyse) == [
        date(2026, 12, 31), date(2027, 1, 8), date(2027, 1, 15)]
    assert sb.due_signal_days(date(2027, 1, 4), date(2027, 1, 15), "monthly", nyse) == [date(2026, 12, 31)]
    assert sb.due_signal_days(date(2027, 1, 4), date(2027, 1, 15), "weekly", lambda d: None) is None


def test_marks_only_before_the_next_session_opens():
    nxt = date(2027, 1, 5)
    assert sb.marks_allowed(datetime(2027, 1, 5, 7, 30, tzinfo=timezone.utc), nxt)        # 02:30 ET
    assert not sb.marks_allowed(datetime(2027, 1, 5, 14, 31, tzinfo=timezone.utc), nxt)   # 09:31 ET


def test_the_mark_window_follows_the_wall_clock_on_a_long_pass(tmp_path):
    """A pass that starts at 02:30 ET and reaches its repeat sleeve run after
    the open must not mark the post-open book as yesterday's."""
    start = datetime(2027, 1, 5, 7, 30, tzinfo=timezone.utc)          # 02:30 ET
    b = sb.SleeveBuilder(output_dir=tmp_path, cache_dir=tmp_path / "c", now_utc=start,
                         candidates_file=lambda: tmp_path, exclusions_file=lambda: tmp_path)
    nxt = date(2027, 1, 5)
    assert sb.marks_allowed(b.current_time(), nxt)                    # no clock: the pass start
    b.clock = lambda: datetime(2027, 1, 5, 15, 0, tzinfo=timezone.utc)  # 10:00 ET
    assert not sb.marks_allowed(b.current_time(), nxt)
    b.clock = lambda: datetime(2000, 1, 1, tzinfo=timezone.utc)         # never earlier than the start
    assert b.current_time() == start


# ---------------------------------------------------------------------------
# The builder pass (files, write-once, drift, replay, marks)
# ---------------------------------------------------------------------------

class FakeFetch:
    def __init__(self, data):
        self.data = data
        self.calls = 0

    def __call__(self, tickers, start, end, variant):
        self.calls += 1
        src = self.data["adj_close"] if variant == bt.RETURNS_VARIANT else self.data["raw_close"]
        out = {}
        for t in tickers:
            if t not in src.columns:
                continue
            close = src[t].loc[:end]
            vol = self.data["raw_volume"][t].loc[:end]
            out[t] = pd.DataFrame({"Open": close, "High": close, "Low": close, "Close": close, "Volume": vol})
        return out


def _freeze(out: Path, group: str, arms, frozen_on="2019-01-10T08:00:00+00:00"):
    gate = {a: {"deployable": True, "gate_basis": LAB_GATE_BASIS} for a in arms}
    p = out / "lab_studies" / f"{group}_backtest.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"study": group, "gate": gate}))
    with open(out / "lab_studies" / "lab_guards_log.jsonl", "a") as fh:
        fh.write(json.dumps({"at": frozen_on, "trigger": f"{group} frozen"}) + "\n")


@pytest.fixture()
def lab(tmp_path, monkeypatch):
    from execution import paper_lab_ledger
    from settings import settings

    monkeypatch.setattr(settings, "PAPER_LAB_START_DATE", "2019-04-01")
    paper_lab_ledger.ensure_lab_ledger()
    out = tmp_path / "out"
    (out / "lab_studies").mkdir(parents=True)
    cand = out / "lab_studies" / "lab_candidates.txt"
    cand.write_text("# test\n" + "\n".join(NAMES) + "\nSPY\n")
    excl = out / "lab_studies" / "lab_exclusions.txt"
    excl.write_text("SPY\n")
    data = make_bars()
    fetch = FakeFetch(data)
    _freeze(out, "l5_short_term_reversal", ["losers", "equal_weight", "control"])
    _freeze(out, "l1_momentum", ["raw", "managed", "control"])

    def builder(now):
        return sb.SleeveBuilder(output_dir=out, cache_dir=tmp_path / "cache", now_utc=now,
                                candidates_file=lambda: cand, exclusions_file=lambda: excl, fetch=fetch,
                                vix_reader=lambda: VIX, guards_fn=lambda _o: {})

    return {"out": out, "builder": builder, "fetch": fetch, "data": data}


NIGHT = datetime(2019, 4, 1, 6, 30, tzinfo=timezone.utc)  # 02:30 ET after the 2019-03-29 session


def test_a_pass_decides_then_writes_each_trading_sleeves_target_once(lab):
    events = lab["builder"](NIGHT).run()
    out = lab["out"]
    trading = le.trading_sleeves(out)
    assert set(trading) == {"lab/l1_momentum/raw", "lab/l1_momentum/managed",
                            "lab/l5_short_term_reversal/losers", "lab/control/equal_weight",
                            "lab/control/random"}
    for sid in trading:
        p = sb.target_path(out, sid, SIGNAL)
        rec = json.loads(p.read_text())
        assert rec["fill_day"] == "2019-04-01" and rec["weights"] and rec["written_late"] is False
    assert sb.universe_path(out, SIGNAL).exists()
    assert any(e.kind == "targets_written" for e in events)
    # The targets equal the read path's schedules on the same bars (parity, end to end).
    fam = sb.family_schedules("price", truncate(lab["data"], SIGNAL), {"SPY"}, None, COST, extra_sessions=[FILL])
    rec = json.loads(sb.target_path(out, "lab/l5_short_term_reversal/losers", SIGNAL).read_text())
    assert rec["weights"] == {k: v for k, v in sorted(fam["schedules"]["losers"][FILL].items())}
    # A second pass the same night writes nothing new and pushes nothing.
    before = {p: p.read_text() for p in (out / "lab_sleeves").rglob("*.json")}
    again = lab["builder"](NIGHT).run()
    assert {p: p.read_text() for p in (out / "lab_sleeves").rglob("*.json")} == before
    assert not [e for e in again if e.push]


def test_an_open_price_jump_case_changes_the_event_wording_only(lab, monkeypatch):
    """docs/FMP_INTEGRATION.md section 33: the frozen target files are identical with and without a
    case; only the "targets written" text differs."""
    texts, files = [], []
    for note in ("", "; check prices: AAA (2019-03-20)"):
        seen = []

        def fake(names, data_end, note=note, seen=seen):
            seen.append(set(names))
            return note

        monkeypatch.setattr(sb, "price_check_note", fake)
        events = lab["builder"](NIGHT).run()
        texts.append([e.detail for e in events if e.kind == "targets_written"])
        paths = [sb.target_path(lab["out"], sid, SIGNAL) for sid in le.trading_sleeves(lab["out"])]
        files.append({p: json.loads(p.read_text()) for p in paths})
        # The note is asked about exactly the names in the targets just written.
        assert set().union(*seen) == {n for r in files[-1].values() for n in r["weights"]}
        for p in paths:
            p.unlink()
    assert files[0] == files[1]
    assert texts[0] and [t + "; check prices: AAA (2019-03-20)" for t in texts[0]] == texts[1]


def test_drift_is_logged_and_the_frozen_target_kept(lab):
    lab["builder"](NIGHT).run()
    p = sb.target_path(lab["out"], "lab/control/equal_weight", SIGNAL)
    rec = json.loads(p.read_text())
    rec["weights"] = {"S00": 1.0}
    p.chmod(0o644)
    p.write_text(json.dumps(rec))
    # Force a rebuild on a later signal night.
    later = datetime(2019, 4, 6, 6, 30, tzinfo=timezone.utc)  # after Friday 2019-04-05: L5's week end
    events = lab["builder"](later).run()
    assert any(e.kind == "schedule_drift" for e in events)
    assert json.loads(p.read_text())["weights"] == {"S00": 1.0}
    assert (lab["out"] / "lab_sleeves" / "targets" / "drift.jsonl").exists()


def test_replay_and_marks_after_the_first_fill(lab):
    lab["builder"](NIGHT).run()
    later = datetime(2019, 4, 4, 6, 30, tzinfo=timezone.utc)  # pinned 2019-04-03
    lab["builder"](later).run()
    sid = "lab/control/equal_weight"
    replay = lab_sleeve_store.read_replay_days([sid])
    assert [r["session_date"] for r in replay] == ["2019-04-01", "2019-04-02", "2019-04-03"]
    # Equal to simulate_book over the frozen target.
    rec = json.loads(sb.target_path(lab["out"], sid, SIGNAL).read_text())
    cal = lab["data"]["adj_close"].loc[:"2019-04-03"].index
    book = lab_books.simulate_book(sid, lab["data"]["adj_close"].loc[:"2019-04-03"],
                                   {FILL: rec["weights"]}, COST, 5000.0,
                                   trade_prices=lab["data"]["raw_close"].loc[:"2019-04-03"])
    assert [r["net_return"] for r in replay] == pytest.approx(list(book.returns.dropna().loc[FILL:]))
    assert len(cal)
    # No lab positions (nothing trades in PR 1): the NAV is the arm's cash, honestly.
    marks = lab_sleeve_store.read_marks([sid])
    assert [(m["session_date"], m["nav"], m["n_positions"]) for m in marks] == [("2019-04-03", 5000.0, 0)]


def test_marks_value_positions_at_the_as_traded_close(lab):
    b = lab["builder"](NIGHT)

    class FakeStore:
        def closed_trade_stats_by_strategy(self, ids):
            return {"lab/l1_momentum/raw": {"realized_pnl": -12.5}}

        def corporate_action_income_by_strategy(self, ids):
            return {"lab/l1_momentum/raw": 3.0}

        def corporate_action_effects_after(self, ids, after):
            return []

        def corporate_action_checked_symbols(self, session_date, action_type):
            return {"AAA", "BBB", "ZZZ"}

        def open_position_entry_ts_by_strategy(self, ids):
            return {}

        def split_ex_dates(self, symbols):
            return {}

        def release(self):
            pass

    b.open_lab_store = lambda **kw: FakeStore()
    raw = pd.DataFrame({"AAA": [10.0, 11.0], "BBB": [20.0, 19.0]},
                       index=pd.to_datetime(["2019-04-02", "2019-04-03"]))
    held = {"lab/l1_momentum/raw": [{"symbol": "AAA", "qty": 100.0, "avg_entry_price": 10.0},
                                    {"symbol": "BBB", "qty": 50.0, "avg_entry_price": 20.0}]}
    b.write_marks({"lab/l1_momentum/raw": {}}, held, raw, date(2019, 4, 3), 5000.0)
    m = lab_sleeve_store.read_marks(["lab/l1_momentum/raw"])[0]
    # 5000 - 12.5 + 3 + 100*(11-10) + 50*(19-20)
    assert m["nav"] == pytest.approx(5040.5) and m["market_value"] == pytest.approx(2050.0)
    assert m["cash"] == pytest.approx(5040.5 - 2050.0)
    # A missing close is a gap, never a guess.
    b.write_marks({"lab/l1_momentum/raw": {}}, {"lab/l1_momentum/raw": [{"symbol": "ZZZ", "qty": 1.0,
                                                                          "avg_entry_price": 1.0}]},
                  raw, date(2019, 4, 2), 5000.0)
    assert [x["session_date"] for x in lab_sleeve_store.read_marks(["lab/l1_momentum/raw"])] == ["2019-04-03"]


def test_bars_that_miss_the_last_session_build_nothing(lab):
    lab["fetch"].data = truncate(lab["data"], pd.Timestamp("2019-03-28"))
    events = lab["builder"](NIGHT).run()
    assert any(e.kind == "error" and "not 2019-03-29" in e.detail for e in events)
    assert not list((lab["out"] / "lab_sleeves").rglob("targets/*/*/*.json"))


def test_nothing_but_l7_estimates_is_fetched_until_a_sleeve_trades(tmp_path):
    # Operator decision 4(d), 2026-11-30: L7's pre-report estimate snapshots run
    # from the first pass after merge, before any sleeve trades. Nothing else
    # (no bars, no facts) is fetched until a sleeve trades.
    called = []
    cand = tmp_path / "cand.txt"
    cand.write_text("A\nB\nSPY\n")
    excl = tmp_path / "excl.txt"
    excl.write_text("")
    b = sb.SleeveBuilder(output_dir=tmp_path, cache_dir=tmp_path / "c", now_utc=NIGHT,
                         candidates_file=lambda: cand, exclusions_file=lambda: excl,
                         fetch=lambda *a: called.append("fetch"), guards_fn=lambda _o: {},
                         value_facts_fetch=lambda s: called.append("facts"))
    b.events_fetch = lambda sym: called.append(("events", sym)) or []
    events = b.run()
    assert sorted(called) == [("events", "A"), ("events", "B")]
    assert [e.kind for e in events] == ["estimates_snapshot"] and not events[0].push


def test_dry_run_writes_nothing(lab):
    # Decide first (a real pass), then a dry run on the next signal night.
    lab["builder"](NIGHT).run()
    before = sorted(p.name for p in (lab["out"] / "lab_sleeves").rglob("*"))
    b = lab["builder"](datetime(2019, 4, 6, 6, 30, tzinfo=timezone.utc))
    b.dry_run = True
    b.run()
    assert sorted(p.name for p in (lab["out"] / "lab_sleeves").rglob("*")) == before


def test_the_builder_places_no_order_and_opens_no_main_store():
    import ast

    src = Path(sb.__file__).read_text()
    tree = ast.parse(src)
    calls = {n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", None)
             for n in ast.walk(tree) if isinstance(n, ast.Call)}
    assert not calls & {"PaperAccountStore", "FMPPaperBroker", "OrderManager", "open_lab_broker",
                        "submit_order_with_idempotency", "submit_order"}


# ---------------------------------------------------------------------------
# Rehearsal and the scheduler stage
# ---------------------------------------------------------------------------

def test_rehearsal_builds_every_arm_and_never_writes_under_lab_sleeves(lab, tmp_path):
    out = lab["out"]
    scratch = tmp_path / "rehearsal"
    facts, fund, sectors = l3_inputs()
    summary = sb.rehearse(SIGNAL.date(), scratch, output_dir=out, cache_dir=tmp_path / "cache",
                          candidates=out / "lab_studies" / "lab_candidates.txt",
                          exclusions=out / "lab_studies" / "lab_exclusions.txt", fetch=lab["fetch"],
                          vix_reader=lambda: VIX, facts_fetch=lambda s: facts.get(s, pd.DataFrame()),
                          fundamentals_reader=lambda syms: fund, sector_of=sectors,
                          l2_facts_fetch=lambda s: make_companyfacts(sum(map(ord, s)), 2013, 2019),
                          l2_params=L2_SMALL)
    # L7 and L8 join a rehearsal only with with_l7_l8 (FMP and EDGAR fetches). This fixture has no
    # L4 ETF bars, so the l4 family fails closed as one error (never a smaller book).
    l4_arms = {sid for sid, spec in sb.ARMS.items() if spec.family == "l4"}
    rehearsed = {sid for sid, a in sb.ARMS.items() if a.family not in ("l7", "l8")}
    assert set(summary["arms"]) == (rehearsed - l4_arms) | {"l4"}
    assert "no finite" in summary["arms"]["l4"]["error"]
    assert all(v.get("n_names") for v in summary["arms"].values() if "n_names" in v)
    assert (scratch / "summary.json").exists()
    assert not (out / "lab_sleeves").exists()
    with pytest.raises(ValueError):
        sb.rehearse(SIGNAL.date(), out / "lab_sleeves" / "x", output_dir=out, cache_dir=tmp_path,
                    candidates=out / "lab_studies" / "lab_candidates.txt",
                    exclusions=out / "lab_studies" / "lab_exclusions.txt", fetch=lab["fetch"])


def test_the_scheduler_runs_the_stage_and_relays_its_events(tmp_path):
    seen = []

    def stage(sched):
        seen.append(sched.output_dir)
        return [le.Event("decided", "l1_momentum", "l1 paper trades")]

    pushes = []
    s = ls.Scheduler(output_dir=tmp_path / "out", cache_dir=tmp_path / "c",
                     now_utc=datetime(2026, 12, 1, 7, tzinfo=timezone.utc), runner=lambda argv: 1,
                     notifier=lambda t, m, p: pushes.append(t), candidates_reader=lambda: ["AAA"],
                     sleeve_stage=stage)
    events = s.run_pass()
    assert seen == [tmp_path / "out"]
    mine = [e for e in events if e.study == "sleeves"]
    assert [e.kind for e in mine] == ["sleeves_decided"]
    assert "Lab SLEEVES: sleeves decided" in pushes


def test_a_failing_stage_is_an_error_event_not_a_failed_pass(tmp_path):
    def stage(sched):
        raise RuntimeError("boom")

    s = ls.Scheduler(output_dir=tmp_path / "out", cache_dir=tmp_path / "c",
                     now_utc=datetime(2026, 12, 1, 7, tzinfo=timezone.utc), runner=lambda argv: 1,
                     candidates_reader=lambda: ["AAA"], sleeve_stage=stage)
    events = s.run_pass()
    mine = [e for e in events if e.study == "sleeves"]
    assert [e.kind for e in mine] == ["error"]
    assert any(e.study != "sleeves" for e in events)                   # the reads still ran after it


def test_marks_not_written_when_the_first_ledger_read_fails(lab):
    """Audit f0504: the open-positions read returning None (ledger unreadable)
    must not become 'no positions' and a fabricated mv-0 mark via write_marks'
    second, successful open."""
    lab["builder"](NIGHT).run()
    later = datetime(2019, 4, 4, 6, 30, tzinfo=timezone.utc)
    b = lab["builder"](later)
    real = b.open_lab_store
    calls = []

    def flaky(**kw):
        calls.append(1)
        return None if len(calls) == 1 else real(**kw)

    b.open_lab_store = flaky
    events = b.run()
    assert any(e.kind == "error" and "no marks" in e.detail for e in events)
    assert lab_sleeve_store.read_marks(["lab/control/equal_weight"]) == []


# ---------------------------------------------------------------------------
# Live review fixes (2026-11-30): docs/known_issues/lab_live_review_fixes_2026_11.md
# ---------------------------------------------------------------------------

def _with_spy(data, falling: bool):
    """The same bars with SPY a straight line down (below its level a year
    earlier on every late session) or up."""
    out = dict(data)
    n = len(data["adj_close"])
    line = np.linspace(400.0, 100.0, n) if falling else np.linspace(100.0, 400.0, n)
    for k in ("adj_close", "raw_close"):
        f = data[k].copy()
        f["SPY"] = line
        out[k] = f
    return out


L1_MANAGED = "lab/l1_momentum/managed"
L1_RAW = "lab/l1_momentum/raw"


def test_l1_managed_waits_for_the_signal_days_vix_when_the_crash_filter_can_bind(lab):
    """lr019: SPY is below its level a year earlier on the signal day, so VIX
    can halve the managed exposure; VIX has no print dated that day yet (the
    02:30 ET pass runs before FRED publishes it). The managed target is held
    with an error, the raw target is written; the next pass, with the print,
    writes it (late). Before the fix the previous session's VIX was used."""
    lab["fetch"].data = _with_spy(lab["data"], falling=True)
    vix_now = {"series": VIX.drop(SIGNAL)}
    b = lab["builder"](NIGHT)
    b.vix_reader = lambda: vix_now["series"]
    events = b.run()
    out = lab["out"]
    assert sb.target_path(out, L1_RAW, SIGNAL).exists()
    assert not sb.target_path(out, L1_MANAGED, SIGNAL).exists()
    held = [e for e in events if e.kind == "error" and e.subject == L1_MANAGED]
    assert held and "no print dated 2019-03-29" in held[0].detail
    # A NULL row for the signal day (as FRED left 2026-11-27) is the same as none.
    vix_now["series"] = VIX.where(VIX.index != SIGNAL, np.nan)
    b2 = lab["builder"](NIGHT)
    b2.vix_reader = lambda: vix_now["series"]
    b2.run()
    assert not sb.target_path(out, L1_MANAGED, SIGNAL).exists()
    # The next night the print is there: the target is written, marked late.
    vix_now["series"] = VIX
    b3 = lab["builder"](datetime(2019, 4, 2, 6, 30, tzinfo=timezone.utc))
    b3.vix_reader = lambda: vix_now["series"]
    b3.run()
    rec = json.loads(sb.target_path(out, L1_MANAGED, SIGNAL).read_text())
    assert rec["fill_day"] == "2019-04-01" and rec["written_late"] is True
    assert rec["invested"] == pytest.approx(rec["exposure_log"]["exposure"], abs=1e-12)


def test_l1_managed_does_not_wait_when_vix_cannot_change_the_target(lab):
    """SPY above its level a year earlier: the filter cannot bind, so a missing
    same-day VIX print holds nothing."""
    lab["fetch"].data = _with_spy(lab["data"], falling=False)
    b = lab["builder"](NIGHT)
    b.vix_reader = lambda: VIX.drop(SIGNAL)
    events = b.run()
    assert sb.target_path(lab["out"], L1_MANAGED, SIGNAL).exists()
    assert not [e for e in events if e.kind == "error"]


def test_l1_vix_hold_reason_unit():
    cal = pd.bdate_range("2018-01-01", "2019-04-01")
    s = pd.Timestamp("2019-03-29")
    down = {"calendar": cal, "extras": {"spy_close": pd.Series(np.linspace(300, 100, len(cal)), index=cal),
                                        "vix": pd.Series(30.0, index=cal)}}
    assert sb.l1_vix_hold_reason(down, s) is None                      # a print dated the signal day
    down["extras"]["vix"] = pd.Series(30.0, index=cal[cal < s])
    assert "no print dated 2019-03-29" in sb.l1_vix_hold_reason(down, s)
    down["extras"]["vix"] = None
    assert sb.l1_vix_hold_reason(down, s) is not None
    up = {"calendar": cal, "extras": {"spy_close": pd.Series(np.linspace(100, 300, len(cal)), index=cal),
                                      "vix": None}}
    assert sb.l1_vix_hold_reason(up, s) is None
    assert sb.l1_vix_hold_reason({"calendar": cal, "extras": {}}, s) is not None  # fail closed


def _vix_unit_fam(*, falling=True, data_end="2019-04-02", vix=None):
    cal = pd.bdate_range("2018-01-01", "2019-04-05")
    s = pd.Timestamp("2019-03-29")
    line = np.linspace(300, 100, len(cal)) if falling else np.linspace(100, 300, len(cal))
    fam = {"calendar": cal, "data_end": data_end,
           "extras": {"spy_close": pd.Series(line, index=cal),
                      "vix": pd.Series(30.0, index=cal[cal < s]) if vix is None else vix}}
    return fam, s


def test_l1_vix_wait_is_bounded_at_two_sessions_then_falls_back_to_the_asof_print():
    """Operator decision 2026-12-02: the signal day's print is still waited for, but two NYSE
    sessions after it (04-01, 04-02) with no finite print, the managed target builds on the latest
    finite print dated before the signal day (lab_books._asof) and says so. A NULL row, as FRED left
    2026-11-27, counts as no print."""
    # Signal-day print present: nothing to wait for, no fallback recorded.
    fam, s = _vix_unit_fam(vix=pd.Series(30.0, index=pd.bdate_range("2018-01-01", "2019-04-05")))
    fb: dict = {}
    assert sb.l1_vix_hold_reason(fam, s, fb) is None and fb == {}
    # Missing, one session after (04-01): still held.
    fam, s = _vix_unit_fam(data_end="2019-04-01")
    fb = {}
    assert "no print dated 2019-03-29" in sb.l1_vix_hold_reason(fam, s, fb) and fb == {}
    # Missing, bars end the signal day itself: held.
    fam, s = _vix_unit_fam(data_end="2019-03-29")
    assert sb.l1_vix_hold_reason(fam, s) is not None
    # Missing, two sessions after (04-02): falls back to the 03-28 print.
    fam, s = _vix_unit_fam(data_end="2019-04-02")
    fb = {}
    assert sb.l1_vix_hold_reason(fam, s, fb) is None
    assert fb["vix_asof_date"] == "2019-03-28" and fb["vix_asof_value"] == 30.0 and fb["sessions_waited"] == 2
    # A NULL row for the signal day is the same as none.
    nul = pd.Series(30.0, index=pd.bdate_range("2018-01-01", "2019-04-05"))
    nul[s] = np.nan
    fam, s = _vix_unit_fam(data_end="2019-04-03", vix=nul)
    fb = {}
    assert sb.l1_vix_hold_reason(fam, s, fb) is None and fb["vix_asof_date"] == "2019-03-28"
    # Missing and no earlier print at all: fail closed, however long it has been.
    fam, s = _vix_unit_fam(data_end="2019-04-05", vix=pd.Series(dtype=float))
    assert sb.l1_vix_hold_reason(fam, s) is not None
    # An earlier print too old for the backtest's as-of rule (more than 5 sessions) is no fallback.
    old = pd.Series(30.0, index=pd.bdate_range("2019-03-01", "2019-03-08"))
    fam, s = _vix_unit_fam(data_end="2019-04-05", vix=old)
    assert sb.l1_vix_hold_reason(fam, s) is not None
    # SPY above its level a year earlier: VIX cannot matter, whatever the wait.
    fam, s = _vix_unit_fam(falling=False, data_end="2019-03-29")
    assert sb.l1_vix_hold_reason(fam, s) is None


def test_br17_001_vix_fallback_staleness_is_measured_as_the_builder_measures_it():
    """Batch review 17 br001: the gate used to measure staleness as of the day before the signal day,
    one session less than lab_books.managed_exposure (as of the signal day). A last print exactly 6
    sessions before the signal day looked fresh (gap 5) to the gate while the builder saw gap 6, no VIX,
    no crash filter, and the fallback record falsely claimed a VIX value. Now it stays held."""
    from validation import lab_books

    cal = pd.bdate_range("2018-01-01", "2019-04-05")
    s = pd.Timestamp("2019-03-29")
    limit = lab_books.L1Params().vix_max_staleness
    edge = pd.Timestamp("2019-03-21")                         # 6 sessions before s, none on s
    assert int(((cal > edge) & (cal <= s)).sum()) == limit + 1
    vix = pd.Series(30.0, index=cal[cal <= edge])
    assert lab_books._asof(vix, s, cal, limit) is None        # the builder: VIX unknown
    fam, _ = _vix_unit_fam(data_end="2019-04-02", vix=vix)
    fb: dict = {}
    assert sb.l1_vix_hold_reason(fam, s, fb) is not None and fb == {}
    # One session fresher (5 sessions before s): the builder uses it, so the gate releases and records its own date.
    fresh = pd.Timestamp("2019-03-22")
    vix = pd.Series(30.0, index=cal[cal <= fresh])
    assert lab_books._asof(vix, s, cal, limit) == 30.0
    fam, _ = _vix_unit_fam(data_end="2019-04-02", vix=vix)
    fb = {}
    assert sb.l1_vix_hold_reason(fam, s, fb) is None
    assert fb["vix_asof_date"] == "2019-03-22" and fb["vix_asof_value"] == 30.0


def test_l1_managed_builds_on_the_asof_print_after_two_sessions_and_records_it(lab):
    lab["fetch"].data = _with_spy(lab["data"], falling=True)
    null_day = VIX.where(VIX.index != SIGNAL, np.nan)
    out = lab["out"]
    b1 = lab["builder"](datetime(2019, 4, 2, 6, 30, tzinfo=timezone.utc))      # bars end 04-01: one session
    b1.vix_reader = lambda: null_day
    b1.run()
    assert not sb.target_path(out, L1_MANAGED, SIGNAL).exists()
    b2 = lab["builder"](datetime(2019, 4, 3, 6, 30, tzinfo=timezone.utc))      # bars end 04-02: two sessions
    b2.vix_reader = lambda: null_day
    events = b2.run()
    rec = json.loads(sb.target_path(out, L1_MANAGED, SIGNAL).read_text())
    fb = rec["vix_asof_fallback"]
    assert fb["signal_day"] == "2019-03-29" and fb["vix_asof_date"] < "2019-03-29"
    info = [e for e in events if e.kind == "vix_asof_fallback"]
    assert info and not info[0].push
    assert not [e for e in events if e.kind == "error" and e.subject == L1_MANAGED]


def test_targets_are_held_when_universe_names_lack_the_last_bar(lab):
    """lr020: SPY's last bar is there but a universe name's is not (above
    STALE_LAST_BAR_MAX_FRAC of the names): no target is frozen, held and re-checked at the next nightly
    pass. Before the fix only SPY's last bar was checked."""
    stale = dict(lab["data"])
    for k in ("adj_close", "raw_close"):
        f = lab["data"][k].copy()
        f.loc[SIGNAL, "S05"] = np.nan
        stale[k] = f
    lab["fetch"].data = stale
    events = lab["builder"](NIGHT).run()
    errs = [e for e in events if e.kind == "error" and "have no 2019-03-29 bar" in e.detail]
    assert errs and "S05" in errs[0].detail
    # Honest wording: the hold is re-evaluated at the next nightly pass; it is not a same-night retry.
    assert "re-checked at the next nightly pass" in errs[0].detail and "retried" not in errs[0].detail
    assert not list((lab["out"] / "lab_sleeves").rglob("targets/*/*/*.json"))
    # The bar arrives: the next pass builds them.
    lab["fetch"].data = lab["data"]
    lab["builder"](NIGHT).run()
    assert sb.target_path(lab["out"], "lab/control/equal_weight", SIGNAL).exists()


def test_stale_last_bars_unit():
    idx = pd.to_datetime(["2019-03-28", "2019-03-29"])
    adj = pd.DataFrame({"A": [1.0, 1.0], "B": [1.0, np.nan], "C": [1.0, 1.0]}, index=idx)
    raw = pd.DataFrame({"A": [1.0, 1.0], "B": [1.0, 1.0], "C": [1.0, np.nan]}, index=idx)
    data = {"adj_close": adj, "raw_close": raw}
    assert sb.stale_last_bars(data, ["A", "B", "C", "D"], date(2019, 3, 29)) == ["B", "C", "D"]
    assert sb.stale_last_bars(data, ["A"], date(2019, 3, 29)) == []
    assert sb.STALE_LAST_BAR_MAX_FRAC == 0.02


def test_a_split_applied_after_the_close_leaves_a_gap_not_a_mark(lab):
    """lr018: the daemon applied a split (ex-date after the pinned session) to a
    lab position before the late pass marked it. Valuing the post-split qty at
    the pre-split close would inflate the NAV (and a dividend would be counted
    twice), so that sleeve gets no mark; others are marked."""
    from data.paper_account_store import PaperCorporateActionEffect
    from execution import paper_lab_ledger

    b = lab["builder"](NIGHT)
    store = paper_lab_ledger.open_lab_store()
    with store.Session() as s:
        s.add(PaperCorporateActionEffect(symbol="AAA", ex_date="2019-04-01", action_type="split",
                                         strategy_id=L1_RAW, status="applied", qty_before=10.0,
                                         qty_after=40.0, created_at=datetime(2019, 4, 1, 9)))
        s.add(PaperCorporateActionEffect(symbol="BBB", ex_date="2019-03-29", action_type="dividend",
                                         strategy_id=L1_MANAGED, status="accrued", amount=1.0,
                                         created_at=datetime(2019, 3, 29, 9)))
        s.commit()
    store.mark_corporate_action_checked(["AAA", "BBB"], "2019-03-29", "split")  # br013's check
    store.release()
    raw = pd.DataFrame({"AAA": [10.0], "BBB": [20.0]}, index=pd.to_datetime(["2019-03-29"]))
    held = {L1_RAW: [{"symbol": "AAA", "qty": 40.0, "avg_entry_price": 2.5}],
            L1_MANAGED: [{"symbol": "BBB", "qty": 10.0, "avg_entry_price": 20.0}]}
    b.write_marks({L1_RAW: {}, L1_MANAGED: {}}, held, raw, date(2019, 3, 29), 5000.0)
    marks = {m["sleeve_id"]: m for m in lab_sleeve_store.read_marks([L1_RAW, L1_MANAGED])}
    assert L1_RAW not in marks                     # the split's ex-date is after 2019-03-29: a gap
    assert L1_MANAGED in marks                     # an ex-date on the marked session is in its close
    gaps = [e for e in b.events if e.kind == "mark_gap" and e.subject == L1_RAW]
    assert gaps and "AAA split ex 2019-04-01" in gaps[0].detail


def test_marks_fail_closed_when_corporate_actions_are_unreadable(lab):
    b = lab["builder"](NIGHT)

    class Store:
        def closed_trade_stats_by_strategy(self, ids):
            return {}

        def corporate_action_income_by_strategy(self, ids):
            return {}

        def corporate_action_effects_after(self, ids, after):
            raise RuntimeError("database is locked")

        def release(self):
            pass

    b.open_lab_store = lambda **kw: Store()
    raw = pd.DataFrame({"AAA": [10.0]}, index=pd.to_datetime(["2019-03-29"]))
    b.write_marks({L1_RAW: {}}, {L1_RAW: [{"symbol": "AAA", "qty": 1.0, "avg_entry_price": 10.0}]}, raw,
                  date(2019, 3, 29), 5000.0)
    assert lab_sleeve_store.read_marks([L1_RAW]) == []
    assert any(e.kind == "error" and "corporate actions could not be read" in e.detail for e in b.events)


def test_a_rehearsal_never_uses_the_scheduler_cache_or_an_unfinished_session(lab, tmp_path):
    """lr030: on 2026-11-30 a rehearsal of that day, run with the scheduler's
    bars cache, wrote forming-bar data under the live pass's file names."""
    from shared.market_hours import et_session_date

    out = lab["out"]
    kw = dict(output_dir=out, candidates=out / "lab_studies" / "lab_candidates.txt",
              exclusions=out / "lab_studies" / "lab_exclusions.txt", fetch=lab["fetch"])
    with pytest.raises(ValueError, match="scheduler's bars cache"):
        sb.rehearse(SIGNAL.date(), tmp_path / "r1", cache_dir=sb.scheduler_cache_dir(), **kw)
    with pytest.raises(ValueError, match="scheduler's bars cache"):
        sb.rehearse(SIGNAL.date(), tmp_path / "r1", cache_dir=sb.scheduler_cache_dir() / "sub", **kw)
    today = et_session_date(datetime.now(timezone.utc))
    with pytest.raises(ValueError, match="not a finished ET session"):
        sb.rehearse(today, tmp_path / "r2", cache_dir=tmp_path / "c", **kw)
    assert lab["fetch"].calls == 0


def test_the_rehearse_cli_defaults_to_its_own_cache(lab, monkeypatch):
    seen = {}

    def fake(day, out_dir, **kw):
        seen.update(kw, out_dir=out_dir)
        return {}

    monkeypatch.setattr(sb, "rehearse", fake)
    assert sb.main(["--rehearse", "2019-03-29", "--output-dir", str(lab["out"])]) == 0
    _, caches = sb._default_paths()
    assert seen["cache_dir"] == caches / sb.REHEARSAL_CACHE_DIRNAME
    assert seen["cache_dir"] != sb.scheduler_cache_dir()


def test_load_family_refuses_an_unfinished_session(lab):
    b = lab["builder"](NIGHT)  # 2019-04-01 02:30 ET: the last finished session is 2019-03-29
    with pytest.raises(ValueError, match="not a finished ET session"):
        b.load_family("price", date(2019, 4, 1), date(2019, 4, 2), symbols=NAMES + ["SPY"],
                      exclusions={"SPY"}, ex_sha=None)
    assert lab["fetch"].calls == 0


def test_a_missing_spy_bar_is_refetched_next_pass_not_read_back_from_the_cache(lab):
    """Only SPY lacks the last bar (the other names reach it, so the bars cache
    was written). The hold drops that cache, so the retry fetches again."""
    gap = dict(lab["data"])
    for k in ("adj_close", "raw_close"):
        f = lab["data"][k].copy()
        f.loc[SIGNAL, "SPY"] = np.nan
        gap[k] = f
    lab["fetch"].data = gap
    events = lab["builder"](NIGHT).run()
    assert any(e.kind == "error" and "SPY's" in e.detail for e in events)
    lab["fetch"].data = lab["data"]
    lab["builder"](NIGHT).run()
    assert sb.target_path(lab["out"], "lab/control/equal_weight", SIGNAL).exists()


# --- batch review 16 br013: a split the lab ledger never applied -------------

class _SplitFactsStore:
    """A lab store whose split facts are set per test (br013)."""

    def __init__(self, checked=(), entry_ts=None, split_ex=None, raise_on_checks=False):
        self.checked, self.entry_ts = set(checked), dict(entry_ts or {})
        self.split_ex, self.raise_on_checks = dict(split_ex or {}), raise_on_checks

    def closed_trade_stats_by_strategy(self, ids):
        return {}

    def corporate_action_income_by_strategy(self, ids):
        return {}

    def corporate_action_effects_after(self, ids, after):
        return []

    def corporate_action_checked_symbols(self, session_date, action_type):
        if self.raise_on_checks:
            raise RuntimeError("database is locked")
        assert action_type == "split"
        return self.checked

    def open_position_entry_ts_by_strategy(self, ids):
        return self.entry_ts

    def split_ex_dates(self, symbols):
        return self.split_ex

    def release(self):
        pass


_BR013_DAYS = pd.to_datetime(["2019-04-01", "2019-04-02", "2019-04-03"])
_BR013_HELD = {L1_RAW: [{"symbol": "AAA", "qty": 100.0, "avg_entry_price": 10.0}]}


def _br013_marks(lab, store, raw=None, adj=None):
    b = lab["builder"](NIGHT)
    b.open_lab_store = lambda **kw: store
    raw = raw if raw is not None else pd.DataFrame({"AAA": [10.0, 10.5, 11.0]}, index=_BR013_DAYS)
    b.write_marks({L1_RAW: {}}, _BR013_HELD, raw, date(2019, 4, 3), 5000.0, adj=adj)
    gaps = [e.detail for e in b.events if e.kind == "mark_gap" and e.subject == L1_RAW]
    return lab_sleeve_store.read_marks([L1_RAW]), gaps, b


def test_br013_a_name_with_no_split_check_on_the_marked_session_is_a_gap(lab):
    marks, gaps, _ = _br013_marks(lab, _SplitFactsStore(
        checked=set(), entry_ts={(L1_RAW, "AAA"): datetime(2019, 4, 1, 15)}))
    assert marks == []
    assert gaps and "AAA had no successful split check on 2019-04-03" in gaps[0]


def test_br013_a_checked_name_is_marked_as_before(lab):
    marks, gaps, _ = _br013_marks(lab, _SplitFactsStore(
        checked={"AAA"}, entry_ts={(L1_RAW, "AAA"): datetime(2019, 4, 1, 15)}))
    assert gaps == []
    assert marks and marks[0]["nav"] == pytest.approx(5000.0 + 100 * (11.0 - 10.0))


def test_br013_a_name_bought_on_the_marked_session_needs_no_check(lab):
    # 15:00 UTC on 2019-04-03 is 11:00 ET that session: bought at the as-traded price.
    marks, gaps, _ = _br013_marks(lab, _SplitFactsStore(
        checked=set(), entry_ts={(L1_RAW, "AAA"): datetime(2019, 4, 3, 15)}))
    assert gaps == [] and len(marks) == 1


def test_br013_an_unknown_entry_time_still_needs_the_check(lab):
    marks, gaps, _ = _br013_marks(lab, _SplitFactsStore(checked=set(), entry_ts={(L1_RAW, "AAA"): None}))
    assert marks == [] and gaps


def test_br013_unreadable_split_checks_mean_no_marks_at_all(lab):
    marks, gaps, b = _br013_marks(lab, _SplitFactsStore(raise_on_checks=True))
    assert marks == []
    assert any(e.kind == "error" and "split checks could not be read" in e.detail for e in b.events)


def test_br013_bars_showing_a_split_the_ledger_never_recorded_are_a_gap(lab):
    # A 2:1 split ex 2019-04-02 FMP had not listed: the as-traded close halves,
    # the adjusted close does not. The ledger checked AAA (nothing listed then).
    raw = pd.DataFrame({"AAA": [10.0, 5.1, 5.5]}, index=_BR013_DAYS)
    adj = pd.DataFrame({"AAA": [5.0, 5.1, 5.5]}, index=_BR013_DAYS)
    store = _SplitFactsStore(checked={"AAA"}, entry_ts={(L1_RAW, "AAA"): datetime(2019, 3, 29, 15)})
    marks, gaps, _ = _br013_marks(lab, store, raw=raw, adj=adj)
    assert marks == []
    assert gaps and "AAA on 2019-04-02" in gaps[0] and "never recorded" in gaps[0]


def test_br013_a_split_the_ledger_recorded_near_the_jump_is_marked(lab):
    raw = pd.DataFrame({"AAA": [20.0, 10.5, 11.0]}, index=_BR013_DAYS)
    adj = pd.DataFrame({"AAA": [10.0, 10.5, 11.0]}, index=_BR013_DAYS)
    store = _SplitFactsStore(checked={"AAA"}, entry_ts={(L1_RAW, "AAA"): datetime(2019, 3, 29, 15)},
                             split_ex={"AAA": ["2019-04-01"]})  # one day off the bar jump: within tolerance
    marks, gaps, _ = _br013_marks(lab, store, raw=raw, adj=adj)
    assert gaps == [] and len(marks) == 1


def test_br013_a_dividend_sized_gap_between_the_series_is_not_a_split(lab):
    raw = pd.DataFrame({"AAA": [10.0, 9.8, 10.0]}, index=_BR013_DAYS)  # 3% ex-dividend drop
    adj = pd.DataFrame({"AAA": [9.7, 9.8, 10.0]}, index=_BR013_DAYS)
    store = _SplitFactsStore(checked={"AAA"}, entry_ts={(L1_RAW, "AAA"): datetime(2019, 3, 29, 15)})
    marks, gaps, _ = _br013_marks(lab, store, raw=raw, adj=adj)
    assert gaps == [] and len(marks) == 1


def test_br013_unrecorded_split_days_unit():
    idx = pd.to_datetime(["2019-04-01", "2019-04-02", "2019-04-03", "2019-04-04"])
    adj = pd.DataFrame({"S": [10.0, 10.0, 10.0, 10.0], "R": [10.0, 10.0, 10.0, 10.0],
                        "N": [10.0, np.nan, 0.0, 10.0]}, index=idx)
    raw = pd.DataFrame({"S": [10.0, 5.0, 5.0, 5.0], "R": [10.0, 10.0, 50.0, 50.0],
                        "N": [10.0, 5.0, 5.0, 10.0]}, index=idx)
    # Forward split on 04-02; a 1:5 reverse split on 04-03.
    assert [d.isoformat() for d, _ in sb.unrecorded_split_days("S", adj, raw, None, date(2019, 4, 4), [])] == [
        "2019-04-02"]
    (d, r), = sb.unrecorded_split_days("R", adj, raw, None, date(2019, 4, 4), [])
    assert d == date(2019, 4, 3) and r == pytest.approx(5.0)
    # Only sessions after the position opened, and on or before the pinned one.
    assert sb.unrecorded_split_days("S", adj, raw, date(2019, 4, 2), date(2019, 4, 4), []) == []
    assert sb.unrecorded_split_days("R", adj, raw, None, date(2019, 4, 2), []) == []
    # A recorded split within the tolerance accounts for it; outside it does not.
    assert sb.unrecorded_split_days("S", adj, raw, None, date(2019, 4, 4), ["2019-04-05"]) == []
    assert len(sb.unrecorded_split_days("S", adj, raw, None, date(2019, 4, 4), ["2019-04-10"])) == 1
    # Missing, NaN and zero bars are skipped, never read as a move.
    assert sb.unrecorded_split_days("N", adj, raw, None, date(2019, 4, 4), []) == []
    assert sb.unrecorded_split_days("ZZZ", adj, raw, None, date(2019, 4, 4), []) == []


def test_br013_entry_session_date_is_the_et_date():
    assert sb.entry_session_date(datetime(2019, 4, 3, 3, 0)) == date(2019, 4, 2)  # 23:00 ET the day before
    assert sb.entry_session_date(datetime(2019, 4, 3, 15, 0)) == date(2019, 4, 3)
    assert sb.entry_session_date(None) is None
    assert sb.entry_session_date(float("nan")) is None
