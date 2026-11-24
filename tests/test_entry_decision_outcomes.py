"""Entry-decision outcomes: fill job, report math, gating and snapshot replay (no network)."""
from __future__ import annotations

import json
import math

import numpy as np
import pandas as pd
import pytest

from execution.entry_decision_stats import (
    PROTECTED_REASONS,
    collapse_decisions,
    compare_groups,
    forward_window_returns,
    mean_diff_two_way,
    spy_sessions,
    terciles,
    thin_non_overlapping,
)
from scripts import entry_decision_report as rpt
from scripts import entry_rule_snapshot_replay as replay
from scripts import fill_entry_decision_outcomes as fill

FAR = pd.Timestamp("2027-06-01")


def _sessions(start="2026-10-01", n=60, holidays=("2026-11-26",)):
    days = pd.bdate_range(start, periods=n + len(holidays))
    return pd.DatetimeIndex([d for d in days if d.strftime("%Y-%m-%d") not in holidays])[:n]


def _closes(n=60, holidays=("2026-11-26",), start="2026-10-01"):
    idx = _sessions(start, n, holidays)
    return pd.Series(100.0 + np.arange(len(idx)), index=idx)


class TestForwardReturns:
    def test_horizon_counted_in_spy_sessions_across_holiday(self):
        spy = _closes()
        sess = spy_sessions(spy)
        c = spy * 0.5
        d0 = pd.Timestamp("2026-11-23")  # Mon before Thanksgiving
        pos = sess.get_loc(d0)
        out = forward_window_returns(c, d0, (5,), today=FAR, sessions=sess)
        # 5 SPY sessions later, not 5 business days: Thanksgiving is skipped
        assert out[5]["target_date"] == sess[pos + 5]
        assert out[5]["target_date"] != pd.Timestamp(d0) + pd.offsets.BDay(5)
        assert out[5]["ret"] == pytest.approx(c.iloc[pos + 5] / c.iloc[pos] - 1)

    def test_symbol_gap_never_skipped_over_reviewer_repro(self):
        """A symbol missing the 20 sessions after the decision must NOT get a
        5d value from the bar 5 ROWS later (row-counting gave +50% vs the true +10%)."""
        spy = _closes()
        sess = spy_sessions(spy)
        true = pd.Series(np.nan, index=sess)
        true.iloc[10] = 100.0
        true.iloc[15] = 110.0  # the true 5-session close: +10%
        true.iloc[35] = 150.0  # 5 ROWS later once 11..30 are gone: +50%
        true = true.interpolate().where(true.index <= sess[40])
        full = forward_window_returns(true, sess[10], (5,), today=FAR, sessions=sess)
        assert full[5]["ret"] == pytest.approx(0.10)
        gappy = true.drop(sess[11:31])
        out = forward_window_returns(gappy, sess[10], (5, 10, 20), today=FAR, sessions=sess)
        assert out[5]["ret"] is None and out[10]["ret"] is None and out[20]["ret"] is None
        assert out[5]["target_date"] == sess[15]

    def test_target_today_is_pending_and_future_mutation_irrelevant(self):
        c = _closes()
        sess = spy_sessions(c)
        d0 = c.index[10]
        today = c.index[15]  # 5th session == today -> not fillable
        out = forward_window_returns(c, d0, (5, 10), today=today, sessions=sess)
        assert out[5]["ret"] is None and out[5]["resolved"] is False
        assert out[10]["ret"] is None
        c2 = c.copy()
        c2.iloc[20:] = 9999.0  # mutate after the 5-session target
        a = forward_window_returns(c, d0, (5,), today=c.index[16], sessions=sess)
        b = forward_window_returns(c2, d0, (5,), today=c.index[16], sessions=sess)
        assert a[5]["ret"] == b[5]["ret"] is not None

    def test_missing_or_nan_bars_are_none_never_zero(self):
        c = _closes()
        sess = spy_sessions(c)
        d0 = c.index[10]
        c.iloc[15] = np.nan  # a NaN close is not a bar: the next row is NOT used
        out = forward_window_returns(c, d0, (5,), today=FAR, sessions=sess)
        assert out[5]["ret"] is None
        assert forward_window_returns(None, d0, (5,), today=FAR, sessions=sess)[5]["ret"] is None
        # decision date not a SPY session (a Saturday)
        assert forward_window_returns(_closes(), "2026-10-03", (5,), today=FAR, sessions=sess)[5]["ret"] is None
        # base close NaN
        c3 = _closes()
        c3.iloc[10] = np.nan
        assert forward_window_returns(c3, d0, (5,), today=FAR, sessions=sess)[5]["ret"] is None


class TestFillStatus:
    def test_filled_pending_and_no_bars(self):
        c = _closes(60)
        spy = _closes(60) * 2
        res = fill.compute_fill(c.index[5], c, spy, FAR)
        assert res["status"] == "filled"
        assert res["fwd"][10] == pytest.approx(c.iloc[15] / c.iloc[5] - 1)
        assert res["spy"][10] == pytest.approx(spy.iloc[15] / spy.iloc[5] - 1)
        res = fill.compute_fill(c.index[50], c, spy, c.index[55])
        assert res["status"] == "pending" and res["fwd"][20] is None
        res = fill.compute_fill(c.index[5], None, spy, FAR)
        assert res["status"] == "no_bars"
        assert all(v is None for v in res["fwd"].values())

    def test_missing_bars_recent_stays_pending(self):
        spy = _closes(60)
        res = fill.compute_fill(spy.index[50], None, spy, spy.index[55])
        assert res["status"] == "pending"

    def test_non_session_decision_date_is_final_not_no_bars(self):
        spy = _closes(60)
        res = fill.compute_fill("2026-10-03", spy, spy, FAR)  # Saturday
        assert res["status"] == "not_a_session" and res["fwd"][5] is None

    def test_weekday_spy_gap_is_not_final_and_does_not_shift_horizons(self):
        c = _closes(60)
        gap = c.index[12]  # a real NYSE weekday session
        spy = (c * 2).drop(gap)
        # Recent: stays pending (a later SPY top-up can fill it), never the final
        # "not_a_session"; long after the horizon it ages to no_bars, also honest.
        assert fill.compute_fill(gap, c, spy, c.index[20])["status"] == "pending"
        assert fill.compute_fill(gap, c, spy, FAR)["status"] == "no_bars"
        base = c.index[5]
        res = fill.compute_fill(base, c, spy, FAR)
        # h=10 targets c.index[15] (counted across the gap in NYSE sessions,
        # not one session late in SPY's bars).
        assert res["fwd"][10] == pytest.approx(c.iloc[15] / c.iloc[5] - 1)
        assert res["fwd"][5] == pytest.approx(c.iloc[10] / c.iloc[5] - 1)

    def test_without_calendar_only_weekends_are_not_a_session(self, monkeypatch):
        monkeypatch.setattr(fill, "nyse_sessions", lambda *a, **k: None)
        c = _closes(60)
        gap = c.index[12]
        spy = c.drop(gap)
        assert fill.compute_fill(gap, c, spy, c.index[20])["status"] == "pending"
        assert fill.compute_fill("2026-10-03", spy, spy, FAR)["status"] == "not_a_session"

    def test_existing_values_are_kept(self):
        spy = _closes(60)
        existing = {"fwd_ret_5d": 0.123, "spy_ret_5d": 0.01}
        res = fill.compute_fill(spy.index[5], None, spy, FAR, existing=existing)
        assert res["fwd"][5] == 0.123 and res["spy"][5] == 0.01 and res["fwd"][10] is None


def _pending(dates, symbols):
    return pd.DataFrame({"id": list(range(1, len(symbols) + 1)), "trading_date": dates, "symbol": symbols,
                         "decision_price": [1.0] * len(symbols), "outcome": ["taken"] * len(symbols)})


class _Store:
    def __init__(self, pend):
        self.pend = pend
        self.updates = []

    def pending_fills(self):
        return self.pend

    def update_fill(self, row_id, **kw):
        self.updates.append((row_id, kw))


class TestFillRun:
    def _hist(self, frames):
        class Hist:
            def __init__(self):
                self.reads = []

            def read_stored_bars(self, sym, lookback):
                self.reads.append(sym)
                if sym == "BAD":
                    raise RuntimeError("boom")
                s = frames.get(sym)
                return None if s is None else pd.DataFrame({"Close": s})
        return Hist()

    class _Fetch:
        def __init__(self, frames, fail=()):
            self.frames, self.fail, self.calls = frames, set(fail), []

        def get_bars_bulk(self, symbols, lookback_days=504, **kw):
            self.calls.append(list(symbols))
            return {s: pd.DataFrame({"Close": self.frames[s]}) for s in symbols
                    if s in self.frames and s not in self.fail}

    def test_run_is_per_symbol_isolated_and_idempotent(self):
        spy = _closes(60)
        good = spy + 1
        d = spy.index[5].strftime("%Y-%m-%d")
        st = _Store(_pending([d] * 3, ["GOOD", "BAD", "NONE"]))
        s = fill.run(store=st, hist=self._hist({"SPY": spy, "GOOD": good}), fetch=False, today=FAR)
        assert s["filled"] == 1 and s["no_bars"] == 2 and s["errors"] == 0
        assert {u[0] for u in st.updates} == {1, 2, 3}
        dry = fill.run(dry_run=True, store=_Store(st.pend), hist=self._hist({"SPY": spy, "GOOD": good}), today=FAR)
        assert dry["updated"] == 0

    def test_top_up_resolves_rotated_out_symbol(self):
        spy = _closes(60)
        rot = spy * 3
        stored_rot = rot.iloc[:8]  # stopped getting bars after it rotated out
        d = spy.index[5].strftime("%Y-%m-%d")
        fetcher = self._Fetch({"SPY": spy, "ROT": rot})
        st = _Store(_pending([d, d], ["ROT", "SPY"]))
        s = fill.run(store=st, hist=self._hist({"SPY": spy, "ROT": stored_rot}), fetch_hist=fetcher, today=FAR)
        assert s["filled"] == 2 and s["no_bars"] == 0 and "ROT" in s["topped_up"]
        assert fetcher.calls == [["SPY"], ["ROT"]]  # once per symbol per run; SPY-covered names not fetched
        upd = dict(st.updates)[1]
        assert upd["fwd"][10] == pytest.approx(rot.iloc[15] / rot.iloc[5] - 1)

    def test_top_up_failure_is_best_effort(self):
        spy = _closes(60)
        d = spy.index[5].strftime("%Y-%m-%d")
        st = _Store(_pending([d], ["ROT"]))
        s = fill.run(store=st, hist=self._hist({"SPY": spy}), fetch_hist=self._Fetch({"SPY": spy}, fail={"ROT"}),
                     today=FAR)
        assert s["no_bars"] == 1 and "ROT" in s["top_up_failed"] and s["errors"] == 0

        class Boom:
            def get_bars_bulk(self, *a, **k):
                raise RuntimeError("network down")

        s = fill.run(store=_Store(st.pend), hist=self._hist({"SPY": spy}), fetch_hist=Boom(), today=FAR)
        assert s["no_bars"] == 1 and s["errors"] == 0

    def test_no_fetch_and_dry_run_never_fetch(self):
        spy = _closes(60)
        d = spy.index[5].strftime("%Y-%m-%d")
        for kw in ({"fetch": False}, {"dry_run": True}):
            fetcher = self._Fetch({"SPY": spy, "ROT": spy})
            st = _Store(_pending([d], ["ROT"]))
            s = fill.run(store=st, hist=self._hist({"SPY": spy}), fetch_hist=fetcher, today=FAR, **kw)
            assert fetcher.calls == [] and s["fetch"] is False and s["no_bars"] == 1
        assert st.updates == []  # dry run: no decision-store write either


def _df(rows):
    base = {"id": 0, "outcome": "skipped", "reason": "x", "fill_status": "filled", "kelly_target": 0.1}
    out = []
    for i, r in enumerate(rows):
        out.append({**base, "id": i + 1, **r})
    return pd.DataFrame(out)


class TestCollapse:
    def test_taken_beats_skip_and_first_skip_kept(self):
        df = _df([
            {"trading_date": "2026-11-02", "symbol": "A", "reason": "r1"},
            {"trading_date": "2026-11-02", "symbol": "A", "reason": "r2"},
            {"trading_date": "2026-11-02", "symbol": "B", "reason": "r1"},
            {"trading_date": "2026-11-02", "symbol": "B", "reason": "submitted", "outcome": "taken"},
            {"trading_date": "2026-11-03", "symbol": "A", "reason": "r3"},
        ])
        c = collapse_decisions(df).set_index(["trading_date", "symbol"])
        assert len(c) == 3
        assert c.loc[("2026-11-02", "A"), "reason"] == "r1"
        assert c.loc[("2026-11-02", "B"), "outcome"] == "taken"

    def test_registered_study_reason_beats_earlier_skip(self):
        assert "runup_20d_above_max" in PROTECTED_REASONS
        df = _df([
            {"trading_date": "2026-11-02", "symbol": "A", "reason": "daily_cap"},
            {"trading_date": "2026-11-02", "symbol": "A", "reason": "runup_20d_above_max"},
            {"trading_date": "2026-11-02", "symbol": "A", "reason": "sector_cap"},
            {"trading_date": "2026-11-03", "symbol": "A", "reason": "runup_20d_above_max"},
            {"trading_date": "2026-11-03", "symbol": "A", "reason": "submitted", "outcome": "taken"},
        ])
        c = collapse_decisions(df).set_index("trading_date")
        assert c.loc["2026-11-02", "reason"] == "runup_20d_above_max"
        assert c.loc["2026-11-03", "outcome"] == "taken"


class TestTwoWay:
    def test_unique_clusters_equal_cr1_scaled_hc0_by_hand(self):
        y = np.array([0.10, 0.20, 0.00, -0.10, 0.05, 0.15])
        t = np.array([1, 1, 1, 0, 0, 0], bool)
        res = mean_diff_two_way(y, t, list("abcdef"), list("uvwxyz"))
        mt, mc = y[t].mean(), y[~t].mean()
        hc0 = ((y[t] - mt) ** 2).sum() / 9 + ((y[~t] - mc) ** 2).sum() / 9
        # every cluster a singleton in all three dimensions: V = (6/5)(V0 + V0 - V0)
        assert res["diff"] == pytest.approx(mt - mc)
        assert res["se"] == pytest.approx(math.sqrt(hc0 * 6 / 5))
        assert res["se_method"] == "two_way_cr1"
        from scipy import stats

        assert res["df"] == 5
        assert res["p"] == pytest.approx(2 * stats.t.sf(abs(res["t"]), 5))

    def test_cr1_factor_per_dimension_by_hand(self):
        y = np.array([0.10, 0.20, 0.00, -0.10, 0.05, 0.15, 0.30, -0.20])
        t = np.array([1, 0, 1, 0, 1, 0, 1, 0], bool)
        times = [0, 0, 1, 1, 2, 2, 3, 3]
        syms = list("abcdefgh")  # unique symbols: symbol and intersection clusters coincide
        res = mean_diff_two_way(y, t, times, syms)
        X = np.column_stack([np.ones(8), t.astype(float)])
        b = np.linalg.inv(X.T @ X)
        u = y - X @ (b @ X.T @ y)

        def v(codes):
            meat = sum(np.outer(X[np.array(codes) == g].T @ u[np.array(codes) == g],
                                X[np.array(codes) == g].T @ u[np.array(codes) == g]) for g in set(codes))
            return (b @ meat @ b)[1, 1]

        expect = v(times) * 4 / 3 + v(list(range(8))) * 8 / 7 - v(list(range(8))) * 8 / 7
        assert res["se"] == pytest.approx(math.sqrt(expect))
        assert res["df"] == 3  # min(4 time blocks, 8 symbols) - 1

    def test_one_way_fallback_when_two_way_not_positive(self):
        y = np.random.RandomState(3).randn(6)
        t = np.array([1, 0, 1, 0, 1, 0], bool)
        times, syms = [0, 0, 1, 1, 2, 2], [0, 1, 0, 1, 0, 1]
        res = mean_diff_two_way(y, t, times, syms)
        X = np.column_stack([np.ones(6), t.astype(float)])
        b = np.linalg.inv(X.T @ X)
        u = y - X @ (b @ X.T @ y)

        def v(codes, c):
            codes = np.array(codes)
            meat = sum(np.outer(X[codes == g].T @ u[codes == g], X[codes == g].T @ u[codes == g]) for g in set(codes))
            return (b @ meat @ b)[1, 1] * c

        vt, vs, vi = v(times, 3 / 2), v(syms, 2 / 1), v(list(range(6)), 6 / 5)
        assert vt + vs - vi <= 0  # the CR1 two-way estimate is not positive here
        assert res["se_method"] == "one_way_cr1_fallback"
        assert res["se"] == pytest.approx(math.sqrt(max(vt, vs)))

    def test_nan_dropped_and_degenerate_none(self):
        res = mean_diff_two_way([np.nan, 1.0], [True, False], ["a", "b"], ["x", "y"])
        assert res["diff"] is None and res["se"] is None

    def test_terciles(self):
        t = terciles([1, 2, 3, 4, 5, 6, np.nan, np.inf])
        assert list(t.iloc[:6]) == [0, 0, 1, 1, 2, 2]
        assert t.iloc[6:].isna().all()

    def test_terciles_ties_share_a_label(self):
        t = terciles([0.1, 0.1, 0.1, 0.1, 0.2, 0.3])
        assert t.iloc[:4].nunique() == 1  # tied values never split across terciles
        assert t.dropna().nunique() < 3
        assert terciles([0.2] * 9).dropna().nunique() == 1


class TestThinning:
    def test_non_overlapping_windows_per_symbol(self):
        pos = [0, 3, 10, 11, 25, 0, 5]
        sym = ["A", "A", "A", "A", "A", "B", "B"]
        keep = thin_non_overlapping(pos, sym, 10)
        assert list(keep) == [True, False, True, False, True, True, False]

    def test_compare_groups_reports_raw_and_thinned_n(self):
        sess = _sessions("2026-01-05", 120, ())
        rows = []
        for i in range(0, 60):  # one symbol skipped every session: overlapping 10d windows
            rows.append({"trading_date": sess[i].strftime("%Y-%m-%d"), "symbol": "S", "outcome": "skipped",
                         "reason": "runup_20d_above_max", "fwd_ret_10d": 0.01, "spy_ret_10d": 0.0})
            rows.append({"trading_date": sess[i].strftime("%Y-%m-%d"), "symbol": f"T{i}", "outcome": "taken",
                         "reason": "submitted", "fwd_ret_10d": 0.02, "spy_ret_10d": 0.0})
        d = _df(rows)
        taken = d["outcome"] == "taken"
        res = compare_groups(d, ~taken, taken, 10, sessions=sess)
        assert res["n_raw_treated"] == 60 and res["n_thinned_treated"] == 6
        assert res["n_raw_control"] == 60 and res["n_thinned_control"] == 60


def _study_df(n_dates, rows_per_date, *, nb_skipped=0):
    """Unique symbols per (date, slot): thinning keeps every row."""
    rows = []
    for i in range(n_dates):
        d = (pd.Timestamp("2026-01-05") + pd.offsets.BDay(i)).strftime("%Y-%m-%d")
        for j in range(rows_per_date):
            for kind in ("taken", "skip"):
                rows.append({
                    "trading_date": d, "symbol": f"{kind[0].upper()}{i}_{j}",
                    "outcome": "taken" if kind == "taken" else "skipped",
                    "reason": "submitted" if kind == "taken" else "runup_20d_above_max",
                    "rule_runup": None if kind == "taken" else "runup_20d_above_max",
                    "fwd_ret_10d": 0.01 * (j - 1), "spy_ret_10d": 0.0,
                    "fwd_ret_5d": 0.0, "spy_ret_5d": 0.0, "fwd_ret_20d": 0.0, "spy_ret_20d": 0.0,
                })
    df = _df(rows)
    if nb_skipped:
        idx = df.index[df["outcome"] == "skipped"][::7][:nb_skipped]  # spread over dates
        df.loc[idx, ["fwd_ret_10d", "fwd_ret_5d", "fwd_ret_20d"]] = np.nan
        df.loc[idx, "fill_status"] = "no_bars"
    return df


class TestReportGating:
    def test_below_floor_hides_verdict(self):
        rep = rpt.build_report(_study_df(10, 3), study="s1", today=FAR)
        s = rep["study"]
        assert s["floor_met"] is False and s["gate_met"] is False
        assert "pooled" not in s and "kelly_strata" not in s
        assert "no difference or p-value" in rpt.format_report(rep)

    def test_floor_met_shows_difference(self):
        rep = rpt.build_report(_study_df(45, 3), study="s1", today=FAR)
        s = rep["study"]
        assert s["gate_met"] is True and s["pooled"]["diff"] is not None
        assert s["pooled"]["n_raw_treated"] == 135 and s["pooled"]["n_thinned_treated"] == 135
        assert s["skipped"]["no_bars_share"] == 0.0

    def test_floor_applies_to_thinned_rows(self):
        df = _study_df(45, 3)
        # the skipped group becomes one symbol per slot, repeated daily -> thinned to ~5 rows per slot
        sk = df["outcome"] == "skipped"
        df.loc[sk, "symbol"] = df.loc[sk, "symbol"].str.split("_").str[-1]
        rep = rpt.build_report(df, study="s1", today=FAR)
        s = rep["study"]
        assert s["skipped"]["resolved_rows"] == 135
        assert s["skipped"]["thinned_rows"] < 100 and s["gate_met"] is False

    def test_no_bars_attrition_blocks_verdict(self):
        df = _study_df(45, 4, nb_skipped=25)  # 25 / 180 = 13.9% of the skipped group
        rep = rpt.build_report(df, study="s1", today=FAR)
        s = rep["study"]
        assert s["floor_met"] is True and s["gate_met"] is False and "pooled" not in s
        assert s["skipped"]["no_bars_share"] == pytest.approx(25 / 180)
        txt = rpt.format_report(rep)
        assert "no_bars share 13.9% exceeds 10%" in txt and "skipped - taken" not in txt

    def test_all_reasons_withholds_registered_hypothesis_until_gate(self):
        df = _study_df(10, 3)
        df.loc[df.index[:6], "reason"] = "daily_cap"
        rep = rpt.build_report(df, all_reasons=True, today=FAR)
        by = {g["name"]: g for g in rep["groups"]}
        for name in ("reason=runup_20d_above_max", "rule_runup: would withhold vs pass"):
            assert "withheld" in by[name] and "by_horizon" not in by[name], name
        assert "by_horizon" in by["reason=daily_cap"]
        txt = rpt.format_report(rep)
        assert "withheld until the planned n" in txt and "EXPLORATORY" in txt
        # once S1's gate is met the exploratory table shows it
        rep = rpt.build_report(_study_df(45, 3), all_reasons=True, today=FAR)
        by = {g["name"]: g for g in rep["groups"]}
        assert "by_horizon" in by["reason=runup_20d_above_max"]

    def test_unresolved_counted_not_zeroed(self):
        df = _study_df(3, 1)
        df.loc[0, "fwd_ret_10d"] = np.nan
        df.loc[0, "fill_status"] = "pending"
        rep = rpt.build_report(df, all_reasons=True, today=FAR)
        g = next(x for x in rep["groups"] if x["name"] == "reason=runup_20d_above_max")
        assert g["control"]["unresolved_pending"] == 1

    def test_kelly_strata_unmeasured_and_tie_note(self):
        df = _study_df(45, 3)
        df["kelly_target"] = 0.05  # all tied
        df.loc[df.index[:30], "kelly_target"] = None
        rep = rpt.build_report(df, study="s1", today=FAR)
        ks = rep["study"]["kelly_strata"]
        names = [k["stratum"] for k in ks["strata"]]
        assert "unmeasured" in names and ks["strata_formed"] == 1 and "only 1" in ks["note"]
        um = next(k for k in ks["strata"] if k["stratum"] == "unmeasured")
        assert um["n_thinned_treated"] + um["n_thinned_control"] == 30

    def test_empty_frame(self):
        assert rpt.build_report(pd.DataFrame())["collapsed_rows"] == 0

    def test_not_evaluated_verdict_is_neither_treated_nor_control(self):
        d = pd.DataFrame({
            "outcome": ["skipped", "skipped", "taken", "taken"],
            "reason": ["kill_switch", "runup_20d_above_max", "submitted", "submitted"],
            "rule_runup": ["not_evaluated", "runup_20d_above_max", None, "not_evaluated"],
        })
        g = next(x for x in rpt._groups(d) if x["name"] == "rule_runup: would withhold vs pass")
        assert list(g["treated"]) == [False, True, False, False]
        assert list(g["control"]) == [False, False, True, False]


class TestReplay:
    def test_roc20_uses_only_bars_before_decision_day(self):
        c = _closes(40, holidays=())
        d = c.index[30]
        base = replay.roc20_before(c, d)
        assert base == pytest.approx(c.iloc[29] / c.iloc[9] - 1)
        c2 = c.copy()
        c2.iloc[30:] = 1e6  # decision day and later must not matter
        assert replay.roc20_before(c2, d) == base
        assert replay.roc20_before(c, c.index[10]) is None  # < 21 prior bars

    def test_load_buy_rows_first_per_day_and_classify(self, tmp_path):
        for ts, act in (("2026-11-02T15:00:00+00:00", "HOLD"), ("2026-11-02T16:00:00+00:00", "BUY"),
                        ("2026-11-02T17:00:00+00:00", "BUY")):
            name = "state_snapshot_" + ts.replace("-", "").replace(":", "")[:15] + "Z.json"
            (tmp_path / name).write_text(json.dumps({"timestamp": ts, "signals": [
                {"symbol": "AAA", "action": act, "kelly_target": 0.1, "sector": "Tech"}]}))
        buys = replay.load_buy_rows(str(tmp_path))
        assert len(buys) == 1 and buys.iloc[0]["snap_ts"].startswith("2026-11-02 16:00")
        c = _closes(60, holidays=())
        spy = _closes(60, holidays=()) * 1.0
        buys = pd.DataFrame({"trading_date": [c.index[30].strftime("%Y-%m-%d")], "symbol": ["AAA"], "outcome": ["taken"]})
        out = replay.replay(buys, {"AAA": c}, spy, 0.10, FAR)
        assert out["buy_rows"] == 1
        assert "NOT the registered S1 read" in out["caveat"] and "outside S1's sample" in out["caveat"]
        doc = " ".join(replay.__doc__.split())
        assert "does not count toward S1's planned n and does not substitute for S1's read" in doc

    def test_load_buy_rows_keeps_strong_buy_like_live_entries(self, tmp_path):
        ts = "2026-11-02T16:00:00+00:00"
        (tmp_path / "state_snapshot_20261102T160000Z.json").write_text(json.dumps({"timestamp": ts, "signals": [
            {"symbol": "AAA", "action": "STRONG BUY"}, {"symbol": "BBB", "action": "BUY"},
            {"symbol": "CCC", "action": "HOLD"}, {"symbol": "DDD", "action": "RISK REDUCE"}]}))
        assert sorted(replay.load_buy_rows(str(tmp_path))["symbol"]) == ["AAA", "BBB"]

    def test_threshold_required_when_cap_is_off(self, monkeypatch, capsys):
        from settings import settings

        monkeypatch.setattr(settings, "PAPER_PIPELINE_MAX_RUNUP_20D", 0.0)
        assert replay.main([]) == 2
        assert "pass --threshold explicitly" in capsys.readouterr().err
