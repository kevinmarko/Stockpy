"""Tests for shared/research_diagnostics.py (the Diagnostics bench, contract C-6)
and its routes ``GET /diagnostics`` / ``GET /diagnostics/{id}`` on api/pilots_api.py.

Every builder gets its inputs injected (readiness loader, panel loader, sleeve /
closes loaders, a tmp ForecastTracker, a tmp paper store, a tmp artifacts dir), so
no test reaches the default database. The root conftest already redirects
OUTPUT_DIR / LOCAL_DATA_ROOT to temp dirs; tests that exercise the default
artifact / snapshot path point ``settings.OUTPUT_DIR`` at their own tmp_path.
"""
from __future__ import annotations

import ast
import functools
import json
import math
import os
import pathlib
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest import mock

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

import api.pilots_api as pilots_api
from settings import settings
from shared import research_diagnostics as rd

_REAL_M1_BLINDING = rd._m1_blinding  # captured before the autouse fixture replaces it

client = TestClient(pilots_api.app, client=("127.0.0.1", 54123))

ENVELOPE_KEYS = {"id", "group", "title", "question", "source", "available", "reason", "cached",
                 "computed_at", "sample", "headline", "how_to_produce", "detail"}
NOW = datetime(2026, 11, 26, 18, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _fresh_cache():
    rd.clear_cache()
    yield
    rd.clear_cache()


@pytest.fixture(autouse=True)
def _no_read_token():
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        yield


@pytest.fixture(autouse=True)
def _m1_frozen_by_default(monkeypatch):
    """The sleeve_ic card is withheld until M1's read is frozen (operator answer 5);
    these tests exercise the card itself, so M1 reads as frozen unless a test says
    otherwise (the blinding tests below)."""
    monkeypatch.setattr(rd, "_m1_blinding", lambda: {"blinded": False, "basis": "all_trips"})


def _reject_constant(c):
    raise ValueError(f"non-strict JSON constant {c}")


def _check_envelope(env, diag_id):
    assert set(env) == ENVELOPE_KEYS
    assert env["id"] == diag_id
    meta = rd._META[diag_id]
    assert (env["group"], env["title"], env["source"]) == (meta.group, meta.title, meta.source)
    assert set(env["sample"]) == {"n", "n_effective", "note"}
    for item in env["headline"]:
        assert set(item) == {"label", "value", "unit", "tone"}
        assert item["tone"] in (None, "good", "warn", "bad", "neutral")
    # strict JSON: NaN must already be null
    json.loads(json.dumps(env, allow_nan=False), parse_constant=_reject_constant)
    if not env["available"]:
        assert env["reason"]
    return env


def _head(env):
    return {h["label"]: h for h in env["headline"]}


# ---------------------------------------------------------------------------
# registry
# ---------------------------------------------------------------------------
def test_registry_ids_groups_and_sources():
    ids = [m.id for m in rd.REGISTRY]
    assert ids == ["independent_bets", "record_integrity", "signal_influence", "sleeve_ic", "ic_coverage",
                   "forecast_honest_n", "paper_cost_calibration", "v3x_tail_attribution", "fill_realism"]
    assert "paper_vs_backtest" not in ids
    for m in rd.REGISTRY:
        assert m.group in {"track_record", "signals", "costs"}
        assert m.source in {"computed", "artifact", "readiness", "snapshot", "store"}
        assert m.id in rd._BUILDERS
    items = rd.list_diagnostics()["items"]
    assert [i["id"] for i in items] == ids
    assert all(set(i) == {"id", "group", "title", "question", "source"} for i in items)
    assert rd.get_diagnostic("nope") is None and not rd.is_known("nope")


def test_module_level_imports_are_stdlib_only():
    """Heavy libraries are imported inside builders, never at module import."""
    tree = ast.parse(pathlib.Path(rd.__file__).read_text(encoding="utf-8"))
    roots = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            roots |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".")[0])
    assert roots <= {"__future__", "copy", "json", "logging", "math", "shlex", "statistics", "threading",
                     "time", "datetime", "pathlib", "typing"}


# ---------------------------------------------------------------------------
# independent_bets (readiness)
# ---------------------------------------------------------------------------
def _independence(**over):
    ind = {"n_trades": 38, "n_clusters": 21, "effective_n": 24.5, "effective_n_ci": {"low": 15.0, "high": 30.0},
           "design_effect": 1.55, "reasons": {}, "notes": [], "effective_n_caveat": "an upper bound",
           "mean_return": float("nan")}
    ind.update(over)
    return ind


def _readiness(ind=None, *, quality=None, freeze=None):
    if freeze is None:
        q = quality if quality is not None else {"independence": ind if ind is not None else _independence()}
        freeze = {"available": True, "reason": None, "quality": q}
    return {"generated_at": "2026-11-26T17:00:00+00:00", "freeze": freeze, "track_record": {}}


def test_independent_bets_available_with_nan_as_null():
    env = _check_envelope(rd.build_independent_bets(readiness_loader=lambda: _readiness()), "independent_bets")
    assert env["available"] is True and env["reason"] is None
    h = _head(env)
    assert list(h) == ["Closed trades", "Effective independent bets", "Entry sessions", "Design effect"]
    assert h["Closed trades"]["value"] == 38 and h["Effective independent bets"]["value"] == 24.5
    assert env["sample"]["n"] == 38 and env["sample"]["n_effective"] == 24.5
    assert "an upper bound" in env["sample"]["note"]
    assert env["detail"]["mean_return"] is None  # NaN -> null
    assert env["computed_at"] == "2026-11-26T17:00:00+00:00"


def test_independent_bets_unmeasured_effective_n_says_why():
    ind = _independence(effective_n=None, design_effect=None, reasons={"design_effect": "fewer than 2 clusters"})
    env = rd.build_independent_bets(readiness_loader=lambda: _readiness(ind))
    assert env["available"] is True
    assert _head(env)["Effective independent bets"]["value"] is None
    assert "fewer than 2 clusters" in env["sample"]["note"]


@pytest.mark.parametrize("payload,needle", [
    (_readiness(freeze={"available": False, "reason": "no paper_closed_trades table"}), "no paper_closed_trades"),
    (_readiness(quality={"error": "RuntimeError: boom"}), "Quality block failed"),
    (_readiness({"error": "ValueError: bad"}), "Independence statistics failed"),
    (_readiness(quality={}), "no independence"),
    ("not a dict", "malformed"),
])
def test_independent_bets_unavailable_branches(payload, needle):
    env = _check_envelope(rd.build_independent_bets(readiness_loader=lambda: payload), "independent_bets")
    assert env["available"] is False and needle in env["reason"]


def test_independent_bets_loader_raising_is_unavailable():
    def boom():
        raise RuntimeError("db locked")

    env = rd.build_independent_bets(readiness_loader=boom)
    assert env["available"] is False and "db locked" in env["reason"]


def test_independent_bets_prefers_cached_readiness(monkeypatch):
    from pilots import readiness as readiness_mod

    calls = []

    def fake_cached():
        calls.append(1)
        return _readiness()

    monkeypatch.setattr(readiness_mod, "cached_readiness", fake_cached, raising=False)
    monkeypatch.setattr(readiness_mod, "readiness", lambda *a, **k: pytest.fail("uncached readiness called"))
    env = rd.get_diagnostic("independent_bets")
    assert env["available"] is True and calls == [1]


def test_independent_bets_falls_back_to_readiness(monkeypatch):
    from pilots import readiness as readiness_mod

    monkeypatch.delattr(readiness_mod, "cached_readiness", raising=False)
    monkeypatch.setattr(readiness_mod, "readiness", lambda *a, **k: _readiness())
    assert rd.get_diagnostic("independent_bets")["available"] is True


# ---------------------------------------------------------------------------
# signal_influence (computed)
# ---------------------------------------------------------------------------
def _panel(n_sessions=3, n_sym=30, seed=0, start="2026-11-10"):
    rng = np.random.default_rng(seed)
    rows = []
    for d in range(n_sessions):
        day = pd.Timestamp(start) + pd.Timedelta(days=d)
        for i in range(n_sym):
            rows += [(day, f"S{i}", "wide", float(rng.normal(0, 0.5))),
                     (day, f"S{i}", "const_pos", 0.4)]
    return pd.DataFrame(rows, columns=["trading_date", "symbol", "module", "raw_score"])


def test_signal_influence_available():
    env = _check_envelope(rd.build_signal_influence(panel_loader=lambda start: _panel(),
                                                    weights={"wide": 10.0, "const_pos": 30.0}, now=NOW),
                          "signal_influence")
    assert env["available"] is True
    h = _head(env)
    assert list(h) == ["Sessions", "Modules", "Constant modules", "Largest variance share",
                       "Largest variance module"]
    assert h["Sessions"]["value"] == 3 and h["Modules"]["value"] == 2
    assert h["Constant modules"]["value"] == 1 and h["Constant modules"]["tone"] is None
    assert h["Largest variance module"]["value"] == "wide"
    assert h["Largest variance share"]["value"] == pytest.approx(1.0)
    assert env["sample"]["n"] == 180
    assert env["detail"]["since"] == "2026-09-27"


def test_signal_influence_unmeasurable_shares_are_null():
    one = _panel(n_sessions=1, n_sym=1)
    env = rd.build_signal_influence(panel_loader=lambda s: one, weights={"wide": 1.0, "const_pos": 1.0}, now=NOW)
    assert env["available"] is True
    assert _head(env)["Largest variance share"]["value"] is None
    assert all(r["var_share"] is None for r in env["detail"]["modules"])


def test_signal_influence_broken_store_is_not_no_data(tmp_path):
    from data.signal_score_panel_store import SignalScorePanelStore

    def broken(start):
        store = SignalScorePanelStore(f"sqlite:///{tmp_path / 'missing_dir' / 'x.db'}", readonly=True)
        return store.read_panel(start=start, raise_on_error=True)

    env = rd.build_signal_influence(panel_loader=broken, weights={}, now=NOW)
    assert env["available"] is False and env["reason"].startswith("Score panel unreadable")
    empty = rd.build_signal_influence(panel_loader=lambda s: pd.DataFrame(), weights={}, now=NOW)
    assert empty["available"] is False and empty["reason"].startswith("No score-panel rows")


def test_signal_influence_default_loader_reads_read_only(tmp_path, monkeypatch):
    import data.signal_score_panel_store as sps

    url = f"sqlite:///{tmp_path / 'panel.db'}"
    writer = sps.SignalScorePanelStore(url)
    for day, sub in _panel(start=(NOW - timedelta(days=5)).date().isoformat()).groupby("trading_date"):
        writer.write_day(day, list(zip(sub["symbol"], sub["module"], sub["raw_score"])))
    real = sps.SignalScorePanelStore
    opened = []

    def spy(db_url=None, *, readonly=False):
        opened.append(readonly)
        return real(url, readonly=readonly)

    monkeypatch.setattr(sps, "SignalScorePanelStore", spy)
    env = rd.build_signal_influence(weights={"wide": 1.0, "const_pos": 1.0}, now=NOW)
    assert opened == [True] and env["available"] is True and env["sample"]["n"] == 180


# ---------------------------------------------------------------------------
# sleeve_ic (computed)
# ---------------------------------------------------------------------------
def _planted_crosscheck():
    from signals import sleeve_ic_crosscheck as xc

    end = NOW
    exit_ts = (end - timedelta(days=3)).isoformat()
    trades = []
    for mod, ret in (("alpha", -0.02), ("beta", 0.01), ("gamma", 0.02), ("delta", 0.03)):
        trades += [{"strategy_id": f"module/{mod}", "realized_pnl_pct": ret + 0.001 * k, "exit_ts": exit_ts}
                   for k in range(6)]
    ic = {m: {"status": "ok", "mean_ic": v, "n_days": 20, "n_eff": 4.0, "t_nw": 2.0}
          for m, v in (("alpha", 0.10), ("beta", 0.02), ("gamma", 0.03), ("delta", 0.05))}
    return xc.build_crosscheck(trades, ic, window_start=end - timedelta(weeks=4), window_end=end)


def test_sleeve_ic_available_with_flags(monkeypatch):
    from signals import sleeve_ic_crosscheck as xc

    canned = _planted_crosscheck()
    seen = {}

    def fake(**kw):
        seen.update(kw)
        return canned

    monkeypatch.setattr(xc, "collect_crosscheck", fake)
    env = _check_envelope(rd.build_sleeve_ic(), "sleeve_ic")
    assert seen["weeks"] == 4
    h = _head(env)
    assert list(h) == ["Comparable modules", "Rank correlation (IC vs sleeve)", "Flagged modules"]
    assert h["Comparable modules"]["value"] == 4
    assert "alpha" in canned["flagged"]
    assert h["Flagged modules"]["value"] == len(canned["flagged"]) and h["Flagged modules"]["tone"] == "warn"
    assert env["sample"]["n"] == 4


def test_sleeve_ic_real_collect_with_injected_loaders_no_comparable():
    env = rd.build_sleeve_ic(
        end=NOW,
        sleeve_loader=lambda a, b: [{"strategy_id": "module/alpha", "realized_pnl_pct": 0.01,
                                     "exit_ts": (NOW - timedelta(days=1)).isoformat()}],
        panel_loader=lambda a, b, m: pd.DataFrame(columns=["trading_date", "symbol", "module", "raw_score"]),
        closes_loader=lambda s, a, b: pd.DataFrame(),
    )
    _check_envelope(env, "sleeve_ic")
    assert env["available"] is True
    h = _head(env)
    assert h["Comparable modules"]["value"] == 0
    assert h["Rank correlation (IC vs sleeve)"]["value"] is None
    assert "Rank correlation unavailable" in env["sample"]["note"]
    assert h["Flagged modules"]["tone"] is None


def test_sleeve_ic_error_is_unavailable_and_never_cached(monkeypatch):
    def boom(*a):
        raise RuntimeError("db locked")

    calls = []

    def builder(**_kw):
        calls.append(1)
        return rd.build_sleeve_ic(end=NOW, sleeve_loader=boom, panel_loader=lambda *a: pd.DataFrame(),
                                  closes_loader=lambda *a: pd.DataFrame())

    monkeypatch.setitem(rd._BUILDERS, "sleeve_ic", builder)
    first = rd.get_diagnostic("sleeve_ic")
    assert first["available"] is False and "db locked" in first["reason"]
    second = rd.get_diagnostic("sleeve_ic")
    assert second["cached"] is False and len(calls) == 2
    assert "sleeve_ic" not in rd._cache


# ---------------------------------------------------------------------------
# ic_coverage (snapshot)
# ---------------------------------------------------------------------------
def _write_snapshot(path, modules, status="ok"):
    path.write_text(json.dumps({"dynamic_signal_weights": {
        "status": status, "reason": None if status == "ok" else "evidence is stale", "mode": "on",
        "computed_for": "2026-11-25", "computed_at": "2026-11-25T21:00:00+00:00", "scope_notes": [],
        "modules": modules}}), encoding="utf-8")


IC_MODULES = [
    {"module": "alpha", "ic": {"status": "ok", "mean_ic": 0.04, "n_days": 40, "n_eff": 4.0}},
    {"module": "beta", "ic": {"status": "immature", "mean_ic": 0.01, "n_days": 12, "n_eff": 1.2}},
    {"module": "gamma", "ic": {"status": "undefined", "mean_ic": None, "n_days": 0}},
    {"module": "delta", "ic": None},
]


def test_ic_coverage_counts_and_honest_missing_note(tmp_path):
    snap = tmp_path / "state_snapshot.json"
    _write_snapshot(snap, IC_MODULES)
    env = _check_envelope(rd.build_ic_coverage(snapshot_path=str(snap)), "ic_coverage")
    h = _head(env)
    assert list(h) == ["Modules", "IC measured", "IC immature", "No IC", "Median IC days"]
    assert (h["Modules"]["value"], h["IC measured"]["value"], h["IC immature"]["value"], h["No IC"]["value"]) \
        == (4, 1, 1, 2)
    assert h["Median IC days"]["value"] == 12
    assert "cannot tell" in env["sample"]["note"] and "missing input" in env["sample"]["note"]
    assert all(r["missing_pct"] is None for r in env["detail"]["modules"])
    assert env["detail"]["missing_pct_source"] is None


def test_ic_coverage_uses_influence_missing_pct_when_available(tmp_path):
    snap = tmp_path / "state_snapshot.json"
    _write_snapshot(snap, IC_MODULES, status="stale")
    infl = {"available": True, "detail": {"modules": [{"module": "alpha", "missing_pct": 0.25},
                                                      {"module": "beta", "missing_pct": float("nan")}]}}
    env = _check_envelope(rd.build_ic_coverage(snapshot_path=str(snap), influence_payload=infl), "ic_coverage")
    rows = {r["module"]: r for r in env["detail"]["modules"]}
    assert rows["alpha"]["missing_pct"] == 0.25 and rows["beta"]["missing_pct"] is None
    assert env["detail"]["missing_pct_source"] == "signal_influence"
    assert env["reason"] == "evidence is stale"


def test_ic_coverage_reads_the_cached_influence_card(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
    _write_snapshot(tmp_path / "state_snapshot.json", IC_MODULES)
    monkeypatch.setitem(rd._BUILDERS, "signal_influence", lambda **k: rd.build_signal_influence(
        panel_loader=lambda s: _panel(), weights={"wide": 1.0, "const_pos": 1.0}, now=NOW))
    assert rd.get_diagnostic("signal_influence")["available"] is True
    env = rd.get_diagnostic("ic_coverage")
    assert env["detail"]["missing_pct_source"] == "signal_influence"


def test_ic_coverage_missing_snapshot_is_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
    env = _check_envelope(rd.get_diagnostic("ic_coverage"), "ic_coverage")
    assert env["available"] is False and "No state snapshot" in env["reason"]


# ---------------------------------------------------------------------------
# forecast_honest_n (computed)
# ---------------------------------------------------------------------------
def _tracker_with_pairs(tmp_path, n_days=30):
    from forecasting.forecast_tracker import MODEL_ARIMA, MODEL_NAIVE, ForecastTracker

    db = str(tmp_path / "fe.db")
    ForecastTracker(db_path=db)
    base = datetime.now(timezone.utc).replace(hour=15, minute=0, second=0, microsecond=0) - timedelta(days=90)
    with closing(sqlite3.connect(db)) as conn, conn:
        for k in range(n_days):
            ts = (base + timedelta(days=k)).isoformat()
            for model, price in ((MODEL_ARIMA, 101.0 + 0.1 * (k % 3)), (MODEL_NAIVE, 100.0)):
                conn.execute(
                    "INSERT INTO forecast_errors (symbol, model_name, horizon_days, forecast_ts, forecast_price, "
                    "actual_price, squared_error, recorded_at, forecast_day) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    ("AAPL", model, 10, ts, price, 102.0, (102.0 - price) ** 2, ts, None))
    return ForecastTracker(db_path=db, readonly=True)


def test_forecast_honest_n_available(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "FORECAST_SKILL_WINDOW_DAYS", 365)
    env = _check_envelope(rd.build_forecast_honest_n(tracker=_tracker_with_pairs(tmp_path)), "forecast_honest_n")
    assert env["available"] is True
    labels = [h["label"] for h in env["headline"]]
    assert labels == ["Independent windows (10d)", "Independent windows (30d)",
                      "Independent windows (60d)", "Independent windows (90d)"]
    h10 = env["headline"][0]
    assert h10["value"] == pytest.approx(3.0) and h10["unit"] == "windows"
    assert env["headline"][1]["value"] is None  # nothing matured at 30d
    assert env["sample"]["n"] == 30 and env["sample"]["n_effective"] == pytest.approx(3.0)
    row10 = env["detail"]["horizons"][0]
    assert row10["basis"] == "matched" and row10["distinct_dates"] == 30
    assert "db_path" not in env["detail"]


def test_forecast_honest_n_empty_ledger_and_broken_tracker(tmp_path, monkeypatch):
    from forecasting.forecast_tracker import ForecastTracker

    monkeypatch.setattr(settings, "FORECAST_SKILL_WINDOW_DAYS", 365)
    db = str(tmp_path / "empty.db")
    ForecastTracker(db_path=db)
    env = _check_envelope(rd.build_forecast_honest_n(tracker=ForecastTracker(db_path=db, readonly=True)),
                          "forecast_honest_n")
    assert env["available"] is False and env["reason"].startswith("No matured forecast/naive pairs")

    class Broken:
        def skill_vs_naive(self, *a, **k):
            raise RuntimeError("ledger locked")

    env = rd.build_forecast_honest_n(tracker=Broken())
    assert env["available"] is False and "ledger locked" in env["reason"]


# ---------------------------------------------------------------------------
# artifacts
# ---------------------------------------------------------------------------
def _write(path, payload, *, age_days=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    if age_days is not None:
        t = (NOW - timedelta(days=age_days)).timestamp()
        os.utime(path, (t, t))


RECORD = {
    "generated_at": "2026-11-25T12:00:00+00:00",
    "daemon_starts": {"start_lines": 3, "mock_starts": [{"file": "x", "line": "y"}]},
    "forecast_actuals": {"available": True, "near_certain": {"rows": 0}, "ambiguous": {"rows": 2}},
    "macro_history": {"available": True, "series": {"VIXCLS": {"synthetic_rows": 4}, "T10Y2Y": {"synthetic_rows": 1}}},
    "cap_audit": {"available": False, "reason": "no sizing_cap_events table"},
    "risk_gate_blocks": {"available": True, "suspect_lines": 7},
    "test_source_rows": {"available": True, "rows_source_test": 0},
}


@pytest.mark.parametrize("diag_id,fname,cmd_needle", [
    ("record_integrity", "record_integrity.json", "scripts/audit_synthetic_data_leftovers.py --out"),
    ("paper_cost_calibration", "paper_cost_calibration.json", "scripts.paper_cost_calibration --fetch"),
    ("v3x_tail_attribution", "fmp_V3X_tail_attribution.json",
     "validation.paper_rules_tail_attribution --source fmp --out-dir"),
])
def test_artifact_missing_says_how_to_produce(tmp_path, monkeypatch, diag_id, fname, cmd_needle):
    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
    env = _check_envelope(rd.get_diagnostic(diag_id), diag_id)
    assert env["available"] is False and env["reason"] == "Not produced yet."
    assert cmd_needle in env["how_to_produce"]
    assert str(tmp_path / "diagnostics") in env["how_to_produce"]
    if diag_id == "paper_cost_calibration":
        assert f"--json-out {tmp_path / 'diagnostics' / fname}" in env["how_to_produce"]


def test_record_integrity_served_with_counts_and_tones(tmp_path):
    _write(tmp_path / "record_integrity.json", dict(RECORD, db_error="database file not found: x.db"))
    env = _check_envelope(rd.build_record_integrity(artifacts_dir=tmp_path, now=NOW), "record_integrity")
    assert env["available"] is True
    h = _head(env)
    assert list(h) == ["Mock daemon starts", "Forecast actuals at the synthetic $10 (near-certain)",
                       "Synthetic macro rows", "Likely test cap-audit rows", "Suspect risk-gate lines",
                       "source='test' rows"]
    assert h["Mock daemon starts"]["value"] == 1 and h["Mock daemon starts"]["tone"] is None
    assert h["Forecast actuals at the synthetic $10 (near-certain)"]["value"] == 0
    assert h["Forecast actuals at the synthetic $10 (near-certain)"]["tone"] is None
    assert h["Synthetic macro rows"]["value"] == 5 and h["Synthetic macro rows"]["tone"] is None
    assert h["Likely test cap-audit rows"]["value"] is None  # section did not run: null, not 0
    assert "Database checks were skipped" in env["reason"]
    assert env["computed_at"] == "2026-11-25T12:00:00+00:00"


def test_artifact_stale_is_served_with_age(tmp_path):
    _write(tmp_path / "record_integrity.json", dict(RECORD, generated_at="2026-11-16T12:00:00+00:00"))
    env = rd.build_record_integrity(artifacts_dir=tmp_path, now=NOW)
    assert env["available"] is True and "10 days old" in env["reason"] and "2026-11-16" in env["reason"]
    # no generated_at: the file mtime decides
    _write(tmp_path / "fmp_V3X_tail_attribution.json", {"data_source": "fmp", "label": "IN-SAMPLE"}, age_days=9)
    env = rd.build_v3x_tail_attribution(artifacts_dir=tmp_path, now=NOW)
    assert env["available"] is True and "9 days old" in env["reason"]


def test_artifact_corrupt_is_unavailable(tmp_path):
    (tmp_path / "paper_cost_calibration.json").write_text("{not json", encoding="utf-8")
    env = _check_envelope(rd.build_paper_cost_calibration(artifacts_dir=tmp_path, now=NOW),
                          "paper_cost_calibration")
    assert env["available"] is False and "corrupt" in env["reason"] and env["how_to_produce"]
    (tmp_path / "paper_cost_calibration.json").write_text("[1, 2]", encoding="utf-8")
    env = rd.build_paper_cost_calibration(artifacts_dir=tmp_path, now=NOW)
    assert env["available"] is False and "not a JSON object" in env["reason"]


def test_paper_cost_calibration_headline_from_the_json_out_shape(tmp_path):
    _write(tmp_path / "paper_cost_calibration.json", {
        "generated_at": "2026-11-26T10:00:00+00:00", "n_measured": 45, "n_unmeasured": 1, "params": {},
        "buckets": [{"dimension": "all", "bucket": "all fills", "n": 45, "realized_median": 6.2,
                     "model_median": None, "verdict": "model too cheap"},
                    {"dimension": "tier", "bucket": "large_cap", "n": 15, "verdict": "within noise"}],
        "measured": [], "unmeasured": []})
    env = _check_envelope(rd.build_paper_cost_calibration(artifacts_dir=tmp_path, now=NOW), "paper_cost_calibration")
    h = _head(env)
    assert list(h) == ["Measured fills", "Unmeasured fills", "Realized median (all fills)",
                       "Model median (all fills)", "Verdict (all fills)"]
    assert h["Measured fills"]["value"] == 45 and h["Realized median (all fills)"]["value"] == 6.2
    assert h["Model median (all fills)"]["value"] is None
    assert h["Verdict (all fills)"]["value"] == "model too cheap" and h["Verdict (all fills)"]["tone"] is None
    assert env["reason"] is None and env["sample"]["n"] == 45


@pytest.mark.parametrize("source", ["synthetic", None, "unknown"])
def test_v3x_never_serves_a_synthetic_payload(tmp_path, source):
    _write(tmp_path / "fmp_V3X_tail_attribution.json", {"data_source": source, "base": {"stats": {"sharpe": 9.9}}})
    _write(tmp_path / "synthetic_V3X_tail_attribution.json", {"data_source": "synthetic"})
    env = _check_envelope(rd.build_v3x_tail_attribution(artifacts_dir=tmp_path, now=NOW), "v3x_tail_attribution")
    assert env["available"] is False and env["reason"].startswith("Refused")
    assert env["headline"] == [] and env["detail"] is None


def test_v3x_synthetic_file_alone_reads_as_not_produced(tmp_path):
    _write(tmp_path / "synthetic_V3X_tail_attribution.json", {"data_source": "synthetic"})
    env = rd.build_v3x_tail_attribution(artifacts_dir=tmp_path, now=NOW)
    assert env["available"] is False and env["reason"] == "Not produced yet."


def test_v3x_fmp_payload_is_served(tmp_path):
    _write(tmp_path / "fmp_V3X_tail_attribution.json", {
        "data_source": "fmp", "label": "IN-SAMPLE DIAGNOSTIC", "replay_span": ["2005-01-03", "2026-11-20"],
        "base": {"variant": "V3X", "stats": {"sharpe": 0.33, "skew": -2.96, "excess_kurtosis": 106.0,
                                             "max_drawdown": 0.21},
                 "worst_trades": {"n_trades": 812, "tail_share_of_all_losses": 0.41}}}, age_days=1)
    env = _check_envelope(rd.build_v3x_tail_attribution(artifacts_dir=tmp_path, now=NOW), "v3x_tail_attribution")
    h = _head(env)
    assert list(h) == ["Sharpe", "Skew", "Excess kurtosis", "Max drawdown", "Worst-trade share of losses"]
    assert h["Sharpe"]["value"] == 0.33 and h["Max drawdown"]["unit"] == "fraction"
    assert env["sample"]["n"] == 812 and "IN-SAMPLE" in env["sample"]["note"]
    assert env["reason"] is None and env["available"] is True


def test_artifacts_are_read_fresh_not_cached(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
    assert rd.get_diagnostic("record_integrity")["available"] is False
    _write(tmp_path / "diagnostics" / "record_integrity.json", dict(RECORD, generated_at=NOW.isoformat()))
    env = rd.get_diagnostic("record_integrity")
    assert env["available"] is True and env["cached"] is False
    assert rd.get_diagnostic("record_integrity")["cached"] is False


# ---------------------------------------------------------------------------
# fill_realism (store)
# ---------------------------------------------------------------------------
def _paper_store_with_orders(tmp_path, orders):
    from data.paper_account_store import PaperAccountStore

    url = f"sqlite:///{tmp_path / 'paper.db'}"
    writer = PaperAccountStore(url)
    writer.release()
    with closing(sqlite3.connect(tmp_path / "paper.db")) as conn, conn:
        for i, (sid, status, ts) in enumerate(orders):
            conn.execute(
                "INSERT INTO paper_orders (client_order_id, symbol, side, qty, filled_qty, status, strategy_id, "
                "timestamp) VALUES (?, 'AAA', 'buy', 10, 10, ?, ?, ?)",
                (f"o{i}", status, sid, ts.replace(tzinfo=None).isoformat(sep=" ")))
    return PaperAccountStore(url, readonly=True)


def test_fill_realism_counts_by_strategy(tmp_path):
    recent, old = NOW - timedelta(days=2), NOW - timedelta(days=45)
    store = _paper_store_with_orders(tmp_path, [
        ("main_pipeline", "filled", recent), ("main_pipeline", "partially_filled", recent),
        ("main_pipeline", "filled", recent), ("module/alpha", "PARTIALLY_FILLED", recent),
        ("module/alpha", "rejected", recent), (None, "filled", recent),
        ("main_pipeline", "partially_filled", old),
    ])
    env = _check_envelope(rd.build_fill_realism(store=store, now=NOW), "fill_realism")
    assert env["available"] is True and env["reason"] is None
    h = _head(env)
    assert list(h) == ["Filled orders (30d)", "Partial fills", "Partial-fill share",
                       "Impact (notional-weighted)", "ADV participation (median)"]
    assert h["Filled orders (30d)"]["value"] == 5 and h["Partial fills"]["value"] == 2
    assert h["Partial-fill share"]["value"] == pytest.approx(0.4)
    # These rows carry no stored fill context: impact is a reason, never 0 bps.
    assert h["Impact (notional-weighted)"]["value"] is None
    assert h["ADV participation (median)"]["value"] is None
    d = env["detail"]
    assert d["impact_bps"] is None and d["impact_recorded"] == 0 and d["impact_measured"] == 0
    assert "none of the 5 filled orders recorded a fill context" in d["impact_reason"]
    by = {r["strategy_id"]: r for r in d["by_strategy"]}
    assert by["main_pipeline"] == {"strategy_id": "main_pipeline", "orders": 3, "partial_fills": 1,
                                   "share": pytest.approx(1 / 3), "impact_bps": None, "impact_measured": 0}
    assert by["module/alpha"]["orders"] == 1 and by[None]["orders"] == 1


def test_fill_realism_reports_impact_from_stored_fill_contexts(tmp_path):
    """Rows written with a broker fill context report notional-weighted impact
    and median ADV participation; an extended-hours fill at the touch counts as
    recorded but not measured."""
    from data.paper_account_store import PaperAccountStore

    recent = (NOW - timedelta(days=1)).replace(tzinfo=None).isoformat(sep=" ")
    url = f"sqlite:///{tmp_path / 'paper.db'}"
    PaperAccountStore(url).release()
    rows = [  # (sid, qty, price, context)
        ("main_pipeline", 100, 10.0, {"impact_bps": 2.0, "impact_note": None, "adv_shares": 10_000, "filled_qty": 100}),
        ("main_pipeline", 300, 10.0, {"impact_bps": 6.0, "impact_note": None, "adv_shares": 10_000, "filled_qty": 300}),
        ("module/alpha", 50, 20.0, {"impact_bps": None, "adv_shares": None, "filled_qty": 50,
                                    "impact_note": "not charged: fill at the displayed touch (spread_paid)"}),
        ("module/alpha", 10, 20.0, None),  # an order filled before contexts were stored
    ]
    with closing(sqlite3.connect(tmp_path / "paper.db")) as conn, conn:
        for i, (sid, q, px, fc) in enumerate(rows):
            conn.execute(
                "INSERT INTO paper_orders (client_order_id, symbol, side, qty, filled_qty, filled_avg_price, status, "
                "strategy_id, timestamp, fill_context_json) VALUES (?, 'AAA', 'buy', ?, ?, ?, 'filled', ?, ?, ?)",
                (f"o{i}", q, q, px, sid, recent, None if fc is None else json.dumps(fc)))
    store = PaperAccountStore(url, readonly=True)
    env = _check_envelope(rd.build_fill_realism(store=store, now=NOW), "fill_realism")
    h, d = _head(env), env["detail"]
    # (2 x $1,000 + 6 x $3,000) / $4,000 = 5.0 bps
    assert h["Impact (notional-weighted)"]["value"] == pytest.approx(5.0)
    assert h["ADV participation (median)"]["value"] == pytest.approx(0.02)  # median of 0.01, 0.03
    assert d["impact_measured"] == 2 and d["impact_recorded"] == 3 and d["impact_reason"] is None
    assert d["impact_bps_median"] == pytest.approx(4.0) and d["adv_participation_max"] == pytest.approx(0.03)
    by = {r["strategy_id"]: r for r in d["by_strategy"]}
    assert by["main_pipeline"]["impact_bps"] == pytest.approx(5.0)
    assert by["module/alpha"]["impact_bps"] is None and by["module/alpha"]["impact_measured"] == 0
    json.dumps(env, allow_nan=False)
    store.release()


def test_fill_realism_ledger_without_the_context_column(tmp_path):
    """A read-only ledger whose paper_orders predates the column still renders,
    with the reason instead of a number."""
    from data.paper_account_store import PaperAccountStore
    from pilots.fill_impact import NO_COLUMN_REASON

    recent = (NOW - timedelta(days=1)).replace(tzinfo=None).isoformat(sep=" ")
    with closing(sqlite3.connect(tmp_path / "old.db")) as conn, conn:
        conn.execute("CREATE TABLE paper_orders (client_order_id TEXT PRIMARY KEY, symbol TEXT, side TEXT, "
                     "qty REAL, filled_qty REAL, filled_avg_price REAL, status TEXT, strategy_id TEXT, "
                     "timestamp DATETIME)")
        conn.execute("INSERT INTO paper_orders VALUES ('o1', 'AAA', 'buy', 1, 1, 10, 'filled', 'main_pipeline', ?)",
                     (recent,))
    store = PaperAccountStore(f"sqlite:///{tmp_path / 'old.db'}", readonly=True)
    env = rd.build_fill_realism(store=store, now=NOW)
    assert env["available"] is True and _head(env)["Filled orders (30d)"]["value"] == 1
    assert env["detail"]["impact_bps"] is None and env["detail"]["impact_reason"] == NO_COLUMN_REASON
    assert env["detail"]["by_strategy"][0]["impact_bps"] is None
    store.release()


def test_fill_realism_no_orders_and_no_table(tmp_path):
    store = _paper_store_with_orders(tmp_path, [])
    env = rd.build_fill_realism(store=store, now=NOW)
    assert env["available"] is True and "No filled paper orders" in env["reason"]
    assert _head(env)["Partial-fill share"]["value"] is None
    assert _head(env)["Filled orders (30d)"]["value"] == 0

    from data.paper_account_store import PaperAccountStore

    sqlite3.connect(tmp_path / "bare.db").close()
    bare = PaperAccountStore(f"sqlite:///{tmp_path / 'bare.db'}", readonly=True)
    env = _check_envelope(rd.build_fill_realism(store=bare, now=NOW), "fill_realism")
    assert env["available"] is False and "No paper_orders table" in env["reason"]


def test_fill_realism_broken_store_is_unavailable():
    class Broken:
        @property
        def engine(self):
            raise RuntimeError("disk I/O error")

    env = rd.build_fill_realism(store=Broken(), now=NOW)
    assert env["available"] is False and "disk I/O error" in env["reason"]


# ---------------------------------------------------------------------------
# cache
# ---------------------------------------------------------------------------
def _counting_builder(available=True):
    calls = []

    def builder(**_kw):
        calls.append(1)
        meta = rd._META["signal_influence"]
        return rd._envelope(meta, available=available, reason=None if available else "nope",
                            headline=[rd._h("Sessions", float("nan"), "sessions")])

    return builder, calls


def test_cache_hit_then_clear(monkeypatch):
    builder, calls = _counting_builder()
    monkeypatch.setitem(rd._BUILDERS, "signal_influence", builder)
    first = rd.get_diagnostic("signal_influence")
    assert first["cached"] is False and first["headline"][0]["value"] is None
    second = rd.get_diagnostic("signal_influence")
    assert second["cached"] is True and len(calls) == 1
    second["headline"].clear()  # a caller mutating its copy never reaches the cache
    assert rd.get_diagnostic("signal_influence")["headline"]
    rd.clear_cache()
    assert rd.get_diagnostic("signal_influence")["cached"] is False and len(calls) == 2


def test_failure_is_not_cached(monkeypatch):
    builder, calls = _counting_builder(available=False)
    monkeypatch.setitem(rd._BUILDERS, "signal_influence", builder)
    rd.get_diagnostic("signal_influence")
    assert rd.get_diagnostic("signal_influence")["cached"] is False and len(calls) == 2


def test_cache_expires(monkeypatch):
    builder, calls = _counting_builder()
    monkeypatch.setitem(rd._BUILDERS, "signal_influence", builder)
    monkeypatch.setattr(rd, "CACHE_TTL_SECONDS", -1.0)
    rd.get_diagnostic("signal_influence")
    assert rd.get_diagnostic("signal_influence")["cached"] is False and len(calls) == 2


def test_overrides_bypass_the_cache():
    a = rd.get_diagnostic("signal_influence", panel_loader=lambda s: _panel(), weights={"wide": 1.0}, now=NOW)
    assert a["available"] is True and "signal_influence" not in rd._cache


def test_raising_builder_becomes_unavailable(monkeypatch):
    def boom(**_kw):
        raise ZeroDivisionError("x")

    monkeypatch.setitem(rd._BUILDERS, "sleeve_ic", boom)
    env = _check_envelope(rd.get_diagnostic("sleeve_ic"), "sleeve_ic")
    assert env["available"] is False and "ZeroDivisionError" in env["reason"]


# ---------------------------------------------------------------------------
# routes
# ---------------------------------------------------------------------------
@pytest.fixture
def _safe_builders(tmp_path, monkeypatch):
    """Every builder bound to injected, test-owned inputs (never the default DB)."""
    monkeypatch.setattr(settings, "FORECAST_SKILL_WINDOW_DAYS", 365)
    empty = pd.DataFrame(columns=["trading_date", "symbol", "module", "raw_score"])
    safe = {
        "independent_bets": functools.partial(rd.build_independent_bets, readiness_loader=lambda: _readiness()),
        "record_integrity": functools.partial(rd.build_record_integrity, artifacts_dir=tmp_path / "a"),
        "signal_influence": functools.partial(rd.build_signal_influence, panel_loader=lambda s: _panel(),
                                              weights={"wide": 1.0, "const_pos": 1.0}),
        "sleeve_ic": functools.partial(rd.build_sleeve_ic, sleeve_loader=lambda a, b: [],
                                       panel_loader=lambda a, b, m: empty,
                                       closes_loader=lambda s, a, b: pd.DataFrame()),
        "ic_coverage": functools.partial(rd.build_ic_coverage, snapshot_path=str(tmp_path / "none.json")),
        "forecast_honest_n": functools.partial(rd.build_forecast_honest_n, tracker=_tracker_with_pairs(tmp_path)),
        "paper_cost_calibration": functools.partial(rd.build_paper_cost_calibration, artifacts_dir=tmp_path / "a"),
        "v3x_tail_attribution": functools.partial(rd.build_v3x_tail_attribution, artifacts_dir=tmp_path / "a"),
        "fill_realism": functools.partial(rd.build_fill_realism, store=_paper_store_with_orders(tmp_path, [])),
    }
    for k, fn in safe.items():
        monkeypatch.setitem(rd._BUILDERS, k, fn)


def test_route_index():
    resp = client.get("/diagnostics")
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert len(items) == 9 and items[0]["id"] == "independent_bets"


@pytest.mark.parametrize("diag_id", [m.id for m in rd.REGISTRY])
def test_route_each_id_returns_the_envelope(diag_id, _safe_builders):
    resp = client.get(f"/diagnostics/{diag_id}")
    assert resp.status_code == 200
    _check_envelope(resp.json(), diag_id)


def test_route_expected_availability(_safe_builders):
    got = {m.id: client.get(f"/diagnostics/{m.id}").json()["available"] for m in rd.REGISTRY}
    assert got == {"independent_bets": True, "record_integrity": False, "signal_influence": True,
                   "sleeve_ic": True, "ic_coverage": False, "forecast_honest_n": True,
                   "paper_cost_calibration": False, "v3x_tail_attribution": False, "fill_realism": True}


def test_route_unknown_id_is_404():
    resp = client.get("/diagnostics/paper_vs_backtest")
    assert resp.status_code == 404 and resp.json() == {"detail": "unknown diagnostic"}


def test_route_auth_fail_open_and_wrong_token(_safe_builders):
    assert client.get("/diagnostics/independent_bets").status_code == 200  # no token configured: fail-open
    with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
        assert client.get("/diagnostics").status_code == 401
        assert client.get("/diagnostics/independent_bets",
                          headers={"Authorization": "Bearer wrong"}).status_code == 401
        ok = client.get("/diagnostics/independent_bets", headers={"Authorization": "Bearer read-tok"})
        assert ok.status_code == 200 and ok.json()["available"] is True


def test_route_never_500_when_a_builder_raises(monkeypatch):
    def boom(**_kw):
        raise RuntimeError("kaboom")

    monkeypatch.setitem(rd._BUILDERS, "fill_realism", boom)
    resp = client.get("/diagnostics/fill_realism")
    assert resp.status_code == 200
    body = _check_envelope(resp.json(), "fill_realism")
    assert body["available"] is False and "kaboom" in body["reason"]


def test_route_never_500_when_get_diagnostic_itself_raises(monkeypatch):
    def boom(*_a, **_kw):
        raise RuntimeError("worse")

    monkeypatch.setattr(rd, "get_diagnostic", boom)
    resp = client.get("/diagnostics/sleeve_ic")
    assert resp.status_code == 200
    body = _check_envelope(resp.json(), "sleeve_ic")
    assert body["available"] is False and "worse" in body["reason"]


def test_route_index_never_500(monkeypatch):
    monkeypatch.setattr(rd, "list_diagnostics", lambda: (_ for _ in ()).throw(RuntimeError("x")))
    resp = client.get("/diagnostics")
    assert resp.status_code == 200 and resp.json()["items"] == [] and resp.json()["reason"]


def test_route_serves_the_cache(monkeypatch):
    builder, calls = _counting_builder()
    monkeypatch.setitem(rd._BUILDERS, "signal_influence", builder)
    assert client.get("/diagnostics/signal_influence").json()["cached"] is False
    assert client.get("/diagnostics/signal_influence").json()["cached"] is True and len(calls) == 1


def test_nan_never_reaches_json():
    meta = rd._META["sleeve_ic"]
    env = rd._envelope(meta, available=True, sample=rd._sample(float("nan"), np.float64("inf")),
                       headline=[rd._h("x", np.float64("nan")), rd._h("y", np.int64(3))],
                       detail={"t": (1.0, float("nan")), "d": NOW})
    assert env["sample"]["n"] is None and env["sample"]["n_effective"] is None
    assert env["headline"][0]["value"] is None and env["headline"][1]["value"] == 3
    assert env["detail"] == {"t": [1.0, None], "d": NOW.isoformat()}
    assert not math.isnan(json.loads(json.dumps(env))["headline"][1]["value"])


# ---------------------------------------------------------------------------
# audit fixes
# ---------------------------------------------------------------------------
def test_record_integrity_missing_key_is_none_not_zero(tmp_path):
    rec = dict(RECORD)
    rec["daemon_starts"] = {"available": True}                       # no mock_starts key
    rec["macro_history"] = {"available": True, "series": {"A": {}, "B": {"synthetic_rows": 3}}}
    _write(tmp_path / "record_integrity.json", rec)
    h = _head(rd.build_record_integrity(artifacts_dir=tmp_path, now=NOW))
    assert h["Mock daemon starts"]["value"] is None
    assert h["Synthetic macro rows"]["value"] == 3                  # only what is present
    rec["macro_history"] = {"available": True, "series": {"A": {}}}
    _write(tmp_path / "record_integrity.json", rec)
    assert _head(rd.build_record_integrity(artifacts_dir=tmp_path, now=NOW))["Synthetic macro rows"]["value"] is None


def test_only_library_flag_sets_tone(tmp_path):
    _write(tmp_path / "record_integrity.json", RECORD)
    env = rd.build_record_integrity(artifacts_dir=tmp_path, now=NOW)
    assert all(h["tone"] is None for h in env["headline"])


def _fake_honest_report(models, indep=None):
    block = {m: {"n": n, "n_dates": 20, "independent_windows_approx": indep} for m, n in models.items()}
    return {"window_days": 365, "min_price": 1.0, "horizons": [{
        "horizon_days": 10, "matched": {"models_compared": list(models), "n_common_days": 20},
        "honest": {"matched": block, "own": {}}, "dedup": None}]}


def test_forecast_honest_n_none_independent_windows_and_matched_n(monkeypatch):
    import forecasting.forecast_skill_report as fsr

    monkeypatch.setattr(fsr, "build_report", lambda *a, **k: _fake_honest_report({"arima": 40, "naive": 40}))
    env = rd.build_forecast_honest_n()
    assert "~ unknown independent" in env["sample"]["note"] and "None" not in env["sample"]["note"]
    assert env["sample"]["n"] == 40
    monkeypatch.setattr(fsr, "build_report", lambda *a, **k: _fake_honest_report({"arima": 55, "naive": 40}, 4.0))
    env = rd.build_forecast_honest_n()
    assert env["detail"]["horizons"][0]["raw_pairs"] == 40  # the matched n, not the max over models


def test_how_to_produce_uses_real_quoted_output_dir(tmp_path, monkeypatch):
    spaced = tmp_path / "out dir"
    monkeypatch.setattr(settings, "OUTPUT_DIR", spaced)
    for diag_id in ("record_integrity", "paper_cost_calibration", "v3x_tail_attribution"):
        cmd = rd.get_diagnostic(diag_id)["how_to_produce"]
        assert "<OUTPUT_DIR>" not in cmd
        assert f"'{spaced / 'diagnostics'}" in cmd  # shlex-quoted, copy-pasteable


def test_computed_card_is_single_flight_per_id(monkeypatch):
    import threading
    import time as _t

    rd.clear_cache()
    calls = []
    gate = threading.Event()

    def builder(**_kw):
        calls.append(1)
        gate.wait(5)
        return {**rd._unavailable(rd._META["sleeve_ic"], "x"), "available": True}

    monkeypatch.setitem(rd._BUILDERS, "sleeve_ic", builder)
    out = []
    threads = [threading.Thread(target=lambda: out.append(rd.get_diagnostic("sleeve_ic"))) for _ in range(6)]
    for t in threads:
        t.start()
    deadline = _t.monotonic() + 5
    while not calls and _t.monotonic() < deadline:
        _t.sleep(0.01)
    _t.sleep(0.1)
    gate.set()
    for t in threads:
        t.join(10)
    rd.clear_cache()
    assert len(calls) == 1 and len(out) == 6
    assert sorted(o["cached"] for o in out) == [False] + [True] * 5
    assert rd._compute_lock_for("sleeve_ic") is not rd._compute_lock_for("signal_influence")


# ---------------------------------------------------------------------------
# sleeve_ic: withheld until M1's read is frozen (operator answer 5)
# ---------------------------------------------------------------------------
def test_sleeve_ic_withheld_before_m1_freeze_and_never_cached(monkeypatch, tmp_path):
    from execution import module_sleeve_study as m1

    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(rd, "_m1_blinding", m1.blinding)  # the real check: no m1_read.json
    called = []
    env = _check_envelope(rd.build_sleeve_ic(sleeve_loader=lambda a, b: called.append(1) or []), "sleeve_ic")
    assert env["available"] is False and env["reason"] == rd.M1_SLEEVE_IC_WITHHELD
    assert env["detail"]["m1_blinding"]["blinded"] is True
    assert called == []  # no sleeve trade was even read
    monkeypatch.setitem(rd._BUILDERS, "sleeve_ic", rd.build_sleeve_ic)
    rd.get_diagnostic("sleeve_ic")
    assert "sleeve_ic" not in rd._cache  # it reappears on the first request after the freeze


def test_sleeve_ic_blinding_check_failure_fails_closed(monkeypatch):
    def boom():
        raise RuntimeError("no state")

    import execution.module_sleeve_study as m1

    monkeypatch.setattr(m1, "blinding", boom)
    monkeypatch.setattr(rd, "_m1_blinding", _REAL_M1_BLINDING)
    env = rd.build_sleeve_ic(sleeve_loader=lambda a, b: [])
    assert env["available"] is False and env["reason"] == rd.M1_SLEEVE_IC_WITHHELD

