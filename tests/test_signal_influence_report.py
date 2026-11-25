"""Tests for scripts/signal_influence_report.py and signals/influence_stats.py."""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import signal_influence_report as sir  # noqa: E402
from signals.influence_stats import influence_table  # noqa: E402


def _panel(n_sessions=3, n_sym=40, seed=0):
    rng = np.random.default_rng(seed)
    rows = []
    for d in range(n_sessions):
        date = pd.Timestamp("2026-10-01") + pd.Timedelta(days=d)
        for i in range(n_sym):
            s = f"S{i}"
            rows += [
                (date, s, "wide", float(np.clip(rng.normal(0, 0.5), -1, 1))),
                (date, s, "narrow", float(np.clip(rng.normal(0, 0.05), -1, 1))),
                (date, s, "const_pos", 0.4),
                (date, s, "zero", 0.0),
                (date, s, "neg_only", -abs(float(rng.normal(0, 0.1))) - 0.01),
            ]
    return pd.DataFrame(rows, columns=["trading_date", "symbol", "module", "raw_score"])


W = {"wide": 10.0, "narrow": 40.0, "const_pos": 30.0, "zero": 20.0, "neg_only": 10.0}


def _by(rows):
    return {r["module"]: r for r in rows}


def test_constant_module_zero_ranking_share_nonzero_level_shift():
    r = _by(influence_table(_panel(), W))
    assert r["const_pos"]["reason"] == "constant"
    assert r["const_pos"]["influence_share"] == 0.0
    assert r["const_pos"]["var_share"] == 0.0
    assert math.isclose(r["const_pos"]["level_shift"], 12.0)
    assert r["zero"]["level_shift"] == 0.0 and r["zero"]["zero_pct"] == 1.0
    assert r["zero"]["note"] == "always exactly 0: inert"
    assert r["neg_only"]["note"] == "never positive: pure penalty"
    assert r["neg_only"]["pos_pct"] == 0.0


def test_variance_shares_sum_to_one_and_weight_is_not_influence():
    rows = influence_table(_panel(), W)
    assert math.isclose(sum(r["var_share"] for r in rows), 1.0, abs_tol=1e-9)
    assert math.isclose(sum(r["influence_share"] for r in rows), 1.0, abs_tol=1e-9)
    r = _by(rows)
    # narrow has 4x the weight of wide but ~10x smaller spread
    assert r["narrow"]["weight_share"] > r["wide"]["weight_share"]
    assert r["narrow"]["var_share"] < r["wide"]["var_share"]


def test_missing_rows_and_single_symbol_sessions_are_honest():
    p = _panel(n_sessions=1, n_sym=1)
    r = _by(influence_table(p, W))
    assert math.isnan(r["wide"]["sd"]) and r["wide"]["reason"] == "unmeasurable"
    assert math.isnan(r["wide"]["var_share"])
    p2 = _panel(n_sessions=2, n_sym=10)
    p2 = p2[~((p2["module"] == "wide") & (p2["symbol"].isin(["S0", "S1", "S2", "S3", "S4"])))]
    r2 = _by(influence_table(p2, W))
    assert math.isclose(r2["wide"]["missing_pct"], 0.5)
    assert math.isclose(r2["narrow"]["missing_pct"], 0.0)
    assert influence_table(pd.DataFrame(columns=sir_cols()), W) == []


def sir_cols():
    return ["trading_date", "symbol", "module", "raw_score"]


def test_report_json_and_by_session():
    rep = sir.build_report(_panel(), W, by_session=True)
    assert len(rep["sessions"]) == 3 and len(rep["by_session"]) == 3
    json.dumps(rep)
    txt = sir.render_text(rep)
    assert "const_pos" in txt and "constant" in txt
    assert "No panel rows" in sir.render_text(sir.build_report(pd.DataFrame(columns=sir_cols()), W))


def test_main_reads_db_read_only(tmp_path, capsys):
    from data.signal_score_panel_store import SignalScorePanelStore

    db = tmp_path / "p.db"
    store = SignalScorePanelStore(f"sqlite:///{db}")
    p = _panel(n_sessions=2, n_sym=6)
    for d, sub in p.groupby("trading_date"):
        store.write_day(d, list(zip(sub["symbol"], sub["module"], sub["raw_score"])))
    assert sir.main(["--db", str(db), "--json", "--since", "2026-10-02"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["sessions"] == ["2026-10-02"]
