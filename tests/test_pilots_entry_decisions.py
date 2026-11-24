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


def test_s1_result_shown_once_the_gate_is_met(monkeypatch):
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
                   "doc": "docs/experiments/s1_runup_cap.md"}


def test_never_filled_has_null_last_filled_at(monkeypatch):
    df = _study_df(3, 1)
    df["fill_status"] = None
    df["filled_at"] = None
    _feed(monkeypatch, df)
    ff = _get()["fill_freshness"]
    assert ff["last_filled_at"] is None and ff["pending_rows"] == len(df) and ff["filled_rows"] == 0


def test_since_is_passed_to_the_store(monkeypatch):
    seen = {}

    def read(self, since_trading_date=None, **k):
        seen["since"] = since_trading_date
        return _study_df(3, 1)

    monkeypatch.setattr(eds.EntryDecisionStore, "read_frame", read)
    monkeypatch.setattr(eds.EntryDecisionStore, "_table_columns", lambda self: set(eds.FRAME_COLUMNS))
    out = _get(since="2026-01-06")
    assert seen["since"] == "2026-01-06" and out["since"] == "2026-01-06"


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
