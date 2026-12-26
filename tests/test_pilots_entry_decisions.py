"""Tests for ``pilots/entry_decisions.py::compute_entry_decisions`` (``GET /strategy/entry-decisions``).

S1 withheld until its gate, the exploratory groups, ``fill_freshness``,
``registered_studies``, an empty log, null-not-zero and never raising.
"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from data import entry_decision_store as eds
from execution import entry_decision_read as edr
from pilots import entry_decisions as ped
from tests.test_entry_decision_outcomes import FAR, _study_df


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    ped.clear_cache()
    monkeypatch.setattr(edr, "_today_et", lambda: FAR)
    monkeypatch.setattr(edr, "_load_sessions", lambda df, today: None)  # NYSE business days, no store
    yield
    ped.clear_cache()


def _unretire_s1(monkeypatch):
    """S1 as it was before 2026-11-27, to test the gate of an active study."""
    from execution.entry_decision_stats import REGISTERED_STUDIES

    monkeypatch.delitem(REGISTERED_STUDIES["s1"], "retired_on")


def _feed(monkeypatch, df):
    monkeypatch.setattr(eds.EntryDecisionStore, "read_frame", lambda self, since_trading_date=None, **k: df)
    monkeypatch.setattr(eds.EntryDecisionStore, "_table_columns", lambda self: set(eds.FRAME_COLUMNS))


def _get(since=None):
    out = ped.compute_entry_decisions(since=since)
    json.dumps(out, allow_nan=False)  # strict JSON: no NaN/inf anywhere
    return out


def _s1_group(out):
    return next(g for g in out["groups"] if g["name"] == "reason=runup_20d_above_max")


def test_s1_is_withheld_until_the_gate(monkeypatch):
    _feed(monkeypatch, _study_df(10, 3))
    out = _get()
    assert out["error"] is None and out["study"]["study"] == "s1"
    assert out["study"]["gate_met"] is False and out["study"]["gate_failures"]
    assert "pooled" not in out["study"] and "kelly_strata" not in out["study"]
    g = _s1_group(out)
    assert "withheld" in g and "by_horizon" not in g
    runup = next(x for x in out["groups"] if x["name"].startswith("rule_runup"))
    assert "withheld" in runup and "by_horizon" not in runup
    assert "EXPLORATORY" in out["exploratory_header"]


def test_a_retired_s1_is_never_shown_even_if_its_gate_is_met(monkeypatch):
    _feed(monkeypatch, _study_df(45, 3))
    out = _get()
    assert out["study"]["gate_met"] is True and "pooled" not in out["study"]
    g = _s1_group(out)
    assert "by_horizon" not in g and "retired on 2026-11-27" in g["withheld"]


def test_s1_result_shown_once_the_gate_is_met(monkeypatch):
    _unretire_s1(monkeypatch)
    _feed(monkeypatch, _study_df(45, 3))
    out = _get()
    assert out["study"]["gate_met"] is True and out["study"]["pooled"]["diff"] is not None
    g = _s1_group(out)
    assert "withheld" not in g and set(g["by_horizon"]) == {"5", "10", "20"}


def test_exploratory_groups_carry_stats_for_unregistered_reasons(monkeypatch):
    df = _study_df(10, 3)
    extra = df[df["outcome"] == "skipped"].head(6).copy()
    extra["reason"] = "earnings_blackout"
    extra["rule_runup"] = None
    extra["symbol"] = [f"E{i}" for i in range(len(extra))]
    extra["id"] = range(10_000, 10_000 + len(extra))
    _feed(monkeypatch, pd.concat([df, extra], ignore_index=True))
    out = _get()
    g = next(x for x in out["groups"] if x["name"] == "reason=earnings_blackout")
    assert "withheld" not in g and "pooled" in g["by_horizon"]["10"]
    assert "withheld" in _s1_group(out)  # still no peeking at S1


def test_fill_freshness_and_registered_studies(monkeypatch):
    df = _study_df(10, 3)
    df["filled_at"] = None
    df.loc[0, "filled_at"] = pd.Timestamp("2026-03-01 21:00")
    df.loc[1, "filled_at"] = pd.Timestamp("2026-03-02 21:00")
    df.loc[2, "fill_status"] = "pending"
    df.loc[3, "fill_status"] = None
    df.loc[4, "fill_status"] = "no_bars"
    _feed(monkeypatch, df)
    ff = _get()["fill_freshness"]
    assert ff["last_filled_at"].startswith("2026-03-02T21:00")
    assert ff["pending_rows"] == 2 and ff["no_bars_rows"] == 1 and ff["filled_rows"] == len(df) - 3
    reg = _get()["registered_studies"]["s1"]
    assert reg == {"reason": "runup_20d_above_max", "rule_column": "rule_runup", "horizon": 10,
                   "min_dates": 40, "min_rows": 100, "max_no_bars_share": 0.10,
                   "doc": "docs/experiments/s1_runup_cap.md", "retired_on": "2026-11-27",
                   "retired_reason": reg["retired_reason"]}
    assert "run-up cap has been off" in reg["retired_reason"]


def test_never_filled_has_null_last_filled_at(monkeypatch):
    df = _study_df(3, 1)
    df["fill_status"] = None
    df["filled_at"] = None
    _feed(monkeypatch, df)
    ff = _get()["fill_freshness"]
    assert ff["last_filled_at"] is None and ff["pending_rows"] == len(df) and ff["filled_rows"] == 0


def test_since_filters_the_full_log_read(monkeypatch):
    """The store is read in full (the S1 gate needs the whole log); ``since``
    filters the descriptive view in pandas with the store's own semantics."""
    seen = {}
    df = _study_df(3, 1)

    def read(self, since_trading_date=None, **k):
        seen["since"], seen["strict"] = since_trading_date, k.get("strict")
        return df

    monkeypatch.setattr(eds.EntryDecisionStore, "read_frame", read)
    monkeypatch.setattr(eds.EntryDecisionStore, "_table_columns", lambda self: set(eds.FRAME_COLUMNS))
    last = sorted(df["trading_date"].unique())[-1]
    out = _get(since=last)
    assert seen == {"since": None, "strict": True} and out["since"] == last
    assert out["raw_rows"] == int((df["trading_date"] >= last).sum())


def test_empty_log_on_the_isolated_db():
    eds.EntryDecisionStore()  # conftest-isolated temp DB: creates the empty table
    out = _get()
    assert out["error"] is None and out["raw_rows"] == 0 and out["collapsed_rows"] == 0
    assert out["groups"] == [] and out["study"] is None
    assert out["fill_freshness"] == {"last_filled_at": None, "pending_rows": 0, "no_bars_rows": 0,
                                     "filled_rows": 0}
    assert out["registered_studies"]["s1"]["min_dates"] == 40


def test_missing_table_is_an_error_with_null_counts():
    out = _get()  # nothing created the table on the isolated DB
    assert out["error"].startswith("entry decisions unavailable:")
    assert out["raw_rows"] is None and out["collapsed_rows"] is None and out["groups"] == []
    assert set(out["fill_freshness"].values()) == {None}  # null, never 0
    assert out["registered_studies"]["s1"]["reason"] == "runup_20d_above_max"


def test_db_error_never_raises(monkeypatch):
    def boom(self, *a, **k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(eds.EntryDecisionStore, "__init__", boom)
    out = _get()
    assert "database is locked" in out["error"] and out["study"] is None


def test_nan_stats_are_null_not_zero(monkeypatch):
    df = _study_df(10, 3)
    df.loc[df["outcome"] == "skipped", "reason"] = "earnings_blackout"  # exploratory, not S1
    df["rule_runup"] = None
    df[["fwd_ret_5d", "fwd_ret_10d", "fwd_ret_20d"]] = np.nan  # nothing resolved
    _feed(monkeypatch, df)
    out = _get()
    g = next(x for x in out["groups"] if x["name"] == "reason=earnings_blackout")
    pooled = g["by_horizon"]["10"]["pooled"]
    assert g["treated"]["resolved_rows"] == 0
    assert pooled["diff"] is None and pooled["se"] is None  # unmeasurable -> null, never 0
    assert pooled["treated_summary"]["mean"] is None


def test_payload_is_cached_per_since(monkeypatch):
    _feed(monkeypatch, _study_df(3, 1))
    a = _get()["raw_rows"]
    _feed(monkeypatch, _study_df(5, 1))
    assert _get()["raw_rows"] == a
    assert _get(since="2026-01-01")["raw_rows"] == len(_study_df(5, 1))
    ped.clear_cache()
    assert _get()["raw_rows"] == len(_study_df(5, 1))


# -- review fixes ---------------------------------------------------------------
def test_a_failed_query_is_an_error_not_an_empty_log(monkeypatch):
    """The table exists but the read fails: ``error``, null counts, not cached."""
    def _boom(self, q_builder, columns, strict=False):
        if strict:
            raise RuntimeError("database is locked")
        return pd.DataFrame(columns=columns)

    monkeypatch.setattr(eds.EntryDecisionStore, "_table_columns", lambda self: set(eds.FRAME_COLUMNS))
    monkeypatch.setattr(eds.EntryDecisionStore, "_frame", _boom)
    out = _get()
    assert out["error"] and "locked" in out["error"]
    assert out["raw_rows"] is None and out["fill_freshness"]["pending_rows"] is None
    assert not ped._cache  # a failure is not cached


def test_since_never_opens_the_s1_gate(monkeypatch):
    """The gate is read on the full log: dropping early no_bars rows with ``since``
    must not reveal the S1 comparison (the gate is not monotone in ``since``)."""
    df = _study_df(60, 3)
    dates = sorted(df["trading_date"].unique())
    early = df["trading_date"].isin(dates[:12])
    df.loc[early, "fill_status"] = "no_bars"
    for c in [c for c in df.columns if c.startswith("fwd_ret_") or c.startswith("spy_ret_")]:
        df.loc[early, c] = np.nan
    _feed(monkeypatch, df)
    full = _get()
    assert full["study"]["gate_met"] is False and "pooled" not in full["study"]
    ped.clear_cache()
    out = _get(since=dates[12])
    assert out["study_scope"] == "full_log"
    assert out["study"]["gate_met"] is False and "pooled" not in out["study"]
    for name in ("reason=runup_20d_above_max", "rule_runup: would withhold vs pass"):
        g = next(x for x in out["groups"] if x["name"] == name)
        assert "withheld" in g and "by_horizon" not in g, name


def test_since_withholds_s1_groups_even_after_the_gate(monkeypatch):
    _unretire_s1(monkeypatch)
    df = _study_df(45, 3)
    _feed(monkeypatch, df)
    since = sorted(df["trading_date"].unique())[5]
    out = _get(since=since)
    assert out["study"]["gate_met"] is True and out["study"]["pooled"]["diff"] is not None  # full-log read
    g = _s1_group(out)
    assert "withheld" in g and "by_horizon" not in g  # no second look through a filter


def test_since_filter_excludes_null_trading_dates(monkeypatch):
    df = _study_df(10, 3)
    df.loc[df.index[:3], "trading_date"] = None
    _feed(monkeypatch, df)
    out = _get(since=sorted(df["trading_date"].dropna().unique())[0])
    assert out["raw_rows"] == len(df) - 3


def test_empty_log_carries_a_reason(monkeypatch):
    _feed(monkeypatch, pd.DataFrame(columns=eds.FRAME_COLUMNS))
    out = _get()
    assert out["error"] is None and out["raw_rows"] == 0 and "no main_pipeline entry decisions" in out["empty_reason"]


def test_fill_counts_are_null_on_a_table_without_fill_columns(monkeypatch):
    df = _study_df(10, 3).drop(columns=["fill_status"])
    _feed(monkeypatch, df)
    fr = _get()["fill_freshness"]
    assert fr == {"last_filled_at": None, "pending_rows": None, "no_bars_rows": None, "filled_rows": None}


# -- S1 sample size and ETA (backlog F1) ---------------------------------------------

def test_s1_sample_eta_counts_thinned_rows_toward_the_registered_floor(monkeypatch):
    from execution.entry_decision_stats import REGISTERED_STUDIES
    from shared.study_sample_eta import ETA_FIELDS

    _feed(monkeypatch, _study_df(10, 3))
    s = _get()["study"]
    eta = s["sample_eta"]
    cfg = REGISTERED_STUDIES["s1"]
    assert eta["unit"] == "thinned rows" and eta["planned_n_field"] == "min_rows"
    assert eta["lag_days"] == 15 and "10-session return" in eta["lag_note"]
    assert set(eta["groups"]) == {"skipped", "taken"}
    for name in ("skipped", "taken"):
        g = eta["groups"][name]
        assert set(ETA_FIELDS) <= set(g)
        assert g["planned_n"] == cfg["min_rows"] and g["dates_planned"] == cfg["min_dates"]
        assert g["n"] == s[name]["thinned_rows"] and g["dates_n"] == s[name]["thinned_dates"]
        assert g["is_control"] == (name == "taken")
    # FAR is long after the fixture's last decision: the log has stalled.
    assert eta["groups"]["skipped"]["eta_date"] is None


def test_s1_sample_eta_carries_no_comparison_before_the_gate(monkeypatch):
    _feed(monkeypatch, _study_df(10, 3))
    s = _get()["study"]
    assert s["gate_met"] is False

    def keys(o):
        if isinstance(o, dict):
            for k, v in o.items():
                yield k
                yield from keys(v)

    found = set(keys(s["sample_eta"]))
    for w in ("diff", "p_value", "pvalue", "se", "mean", "summary", "kelly", "pooled", "ret"):
        assert not any(k == w or w in k.split("_") for k in found), w
