"""L2 (the ML ranker) in the paper lab's live machinery: the sleeve builder's
``l2`` family, eligibility (the gate plus the IC gate, and the day-after-freeze
start), and the trading step's cadence.

The live target must be the backtest's own book on the same bars (parity), and
nothing after the signal day can change it (lookahead perturbation). A partial
fetch builds no target. No network: bars, facts and the holiday calendar are
synthetic; nothing here places an order.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from execution import lab_eligibility as le
from execution import lab_sleeves
from execution.lab_registry import LAB_STUDIES
from scripts import lab_backtest as bt
from scripts import lab_sleeve_build as sb
from tests.test_lab_sleeve_build import (
    CAL,
    COST,
    FILL,
    L2_SMALL,
    NAMES,
    SIGNAL,
    FakeFetch,
    l3_inputs,
    make_bars,
    perturb_after,
    truncate,
)
from tests.test_lab_ml_ranker import make_companyfacts
from validation import lab_ml_ranker
from validation.lab_stats import LAB_GATE_BASIS


def l2_facts():
    """Synthetic trimmed EDGAR companyfacts for every name (book equity, shares, L3's concepts)."""
    return {n: make_companyfacts(500 + i, first_year=2013, last_year=2019, shares=float(1e8 + 1e7 * i))
            for i, n in enumerate(NAMES)}


def l2_inputs():
    _, fund, sectors = l3_inputs()
    return l2_facts(), fund, sectors


def l2_loader(facts, fund, sectors):
    return lambda members: (facts, fund, sectors)


def live_l2(data, facts=None):
    f, fund, sectors = l2_inputs()
    facts = f if facts is None else facts
    return sb.family_schedules("l2", truncate(data, SIGNAL), {"SPY"}, None, COST, extra_sessions=[FILL],
                               l2_loader=l2_loader(facts, fund, sectors), l2_params=L2_SMALL)


def backtest_l2(data):
    facts, fund, sectors = l2_inputs()
    u = bt.l2_universe(data, {"SPY"}, None)
    cal = u["calendar"]
    return lab_ml_ranker.build_l2_books(data["adj_close"].reindex(cal), data["raw_close"].reindex(cal),
                                        u["universe"], fund, facts, sectors, COST, params=L2_SMALL,
                                        schedules_only=True)


def test_l2_arms_are_registered_monthly_in_both_places():
    for arm in ("blend", "gbm"):
        sid = f"lab/l2_ml_ranker/{arm}"
        assert sb.ARMS[sid] == sb.ArmSpec("l2", arm, "monthly")
        assert lab_sleeves.CADENCE[sid] == "monthly"
    assert sb.FAMILIES["l2"] == ("l2", "from2009")
    assert "l2_ml_ranker" in le.LIVE_GROUPS
    # Amendment item 2: L2 starts by the default dates-move rule, not a day-after-freeze mechanism.
    assert not hasattr(le, "DAY_AFTER_FREEZE_GROUPS") or "l2_ml_ranker" not in le.DAY_AFTER_FREEZE_GROUPS


def test_live_l2_targets_equal_the_backtest_books_bit_for_bit():
    data = make_bars()
    got = live_l2(data)["schedules"]
    ref = backtest_l2(data)["schedules"]
    for arm in ("blend", "gbm"):
        assert got[arm][FILL], arm
        assert got[arm][FILL] == ref[arm][FILL]


def test_live_l2_targets_ignore_every_price_after_the_signal_day():
    data = make_bars()
    a = live_l2(data)["schedules"]
    b = sb.family_schedules("l2", truncate(perturb_after(data, SIGNAL), SIGNAL), {"SPY"}, None, COST,
                            extra_sessions=[FILL], l2_loader=l2_loader(*l2_inputs()), l2_params=L2_SMALL)
    full_a = backtest_l2(data)["schedules"]
    full_b = backtest_l2(perturb_after(data, SIGNAL))["schedules"]
    for arm in ("blend", "gbm"):
        assert a[arm][FILL] == b["schedules"][arm][FILL]
        assert full_a[arm][FILL] == full_b[arm][FILL]
        later = [f for f in full_a[arm] if f > FILL]
    assert any(full_a["gbm"][f] != full_b["gbm"][f] for f in later), "the perturbation must matter later"


def test_a_partial_edgar_fetch_builds_no_l2_target():
    facts = l2_facts()
    facts[NAMES[3]] = None        # load_symbol_cache's mark for a failed fetch
    with pytest.raises(lab_ml_ranker.L2DataError, match="EDGAR fetch failed"):
        live_l2(make_bars(), facts=facts)


# ---------------------------------------------------------------------------
# Eligibility: the gate, the IC gate and the day-after-freeze start
# ---------------------------------------------------------------------------

def weekdays(d: date):
    return d.weekday() < 5 and d != date(2027, 1, 1)


def _freeze_l2(out: Path, *, ic_passes=True, gates_pass=True, frozen_on="2026-12-10T08:00:00+00:00",
               ic=True, lightgbm_version=None):
    import lightgbm

    gate = {a: {"deployable": gates_pass if a == "blend" else True, "gate_basis": LAB_GATE_BASIS}
            for a in ("gbm", "blend", "control")}
    rep = {"study": "l2_ml_ranker", "gate": gate, "primary_read": {"d_t": {"p_better": 0.01}},
           "model": {"lightgbm_version": lightgbm_version or lightgbm.__version__, "cv": {"dsr": 0.3}}}
    if ic:
        rep["ic_gate"] = {"passes": ic_passes, "reason": "x" if not ic_passes else "ok", "months": 119,
                          "t_bar": 3.0, "gbm": {"t": 3.4 if ic_passes else 1.2, "mean": 0.03},
                          "blend": {"mean": 0.02}}
    path = out / "lab_studies" / "l2_ml_ranker_backtest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rep))
    with open(out / "lab_studies" / "lab_guards_log.jsonl", "a") as fh:
        fh.write(json.dumps({"at": frozen_on, "trigger": "l2_ml_ranker frozen"}) + "\n")


def _decide(out, pinned=date(2026, 12, 31)):
    return le.decide_all(out, pinned_end=pinned, now_utc=datetime(2027, 1, 1, 7, tzinfo=timezone.utc),
                         paper_start=date(2026, 12, 1), is_trading_day=weekdays)


def _rec(out):
    return json.loads(le.group_path(out, "l2_ml_ranker").read_text())


def test_a_december_read_starts_l2_on_2027_01_04_with_its_reads_moved_earlier(tmp_path):
    """Amendment item 2: the default dates-move rule. A read frozen in December
    2026 starts L2 on the first session of January 2027, and both registered
    reads move by start - 2027-02-01 (28 days earlier; the operator confirmed)."""
    out = tmp_path / "out"
    _freeze_l2(out)
    _decide(out)
    rec = _rec(out)
    assert rec["trades"] is True and rec["start"] == "2027-01-04"
    assert rec["start_rule"] == "first NYSE session of the month after the read (dates-move rule)"
    assert (rec["fidelity_read"], rec["edge_read"]) == ("2027-04-05", "2028-01-04")
    assert rec["extra_gate"]["passes"] is True and "IC gate passes" in rec["reason"]
    st = next(s for s in LAB_STUDIES if s.group == "l2_ml_ranker")
    assert (st.planned_start, st.fidelity_read, st.edge_read) == ("2027-02-01", "2027-05-03", "2028-02-01")
    trading = le.trading_sleeves(out)
    assert {"lab/l2_ml_ranker/blend", "lab/l2_ml_ranker/gbm"} <= set(trading)


@pytest.mark.parametrize("kw, why", [
    ({"ic_passes": False}, "IC gate: IC gate not passed"),
    ({"ic": False}, "the read has no IC gate result"),
    ({"gates_pass": False}, "blend: gate not passed"),
])
def test_l2_does_not_paper_trade_without_both_gates_and_the_ic_gate(tmp_path, kw, why):
    out = tmp_path / "out"
    _freeze_l2(out, **kw)
    _decide(out)
    rec = _rec(out)
    assert rec["trades"] is False and why in rec["reason"]
    assert not {"lab/l2_ml_ranker/blend", "lab/l2_ml_ranker/gbm"} & set(le.trading_sleeves(out))


def test_l2_waits_until_the_night_before_its_start(tmp_path):
    out = tmp_path / "out"
    _freeze_l2(out, frozen_on="2026-12-21T08:00:00+00:00")   # start 2027-01-04, decided on 12-31's pass
    _decide(out, pinned=date(2026, 12, 30))
    assert not le.group_path(out, "l2_ml_ranker").exists()
    _decide(out, pinned=date(2026, 12, 31))
    assert _rec(out)["start"] == "2027-01-04"


def test_a_january_read_moves_the_start_and_both_reads_later(tmp_path):
    out = tmp_path / "out"
    _freeze_l2(out, frozen_on="2027-01-15T08:00:00+00:00")
    le.decide_all(out, pinned_end=date(2027, 1, 29), now_utc=datetime(2027, 1, 30, 7, tzinfo=timezone.utc),
                  paper_start=date(2026, 12, 1), is_trading_day=weekdays)
    rec = _rec(out)
    assert rec["start"] == "2027-02-01" and (rec["fidelity_read"], rec["edge_read"]) == ("2027-05-03", "2028-02-01")


def test_the_ic_gate_check_is_strict():
    assert le.l2_ic_gate({"ic_gate": {"passes": True}})["passes"] is True
    for bad in ({"ic_gate": {"passes": "true"}}, {"ic_gate": {"passes": 1}}, {"ic_gate": None}, {}):
        assert le.l2_ic_gate(bad)["passes"] is False


# ---------------------------------------------------------------------------
# A builder pass writes L2's targets once it trades
# ---------------------------------------------------------------------------

def _builder(tmp_path, monkeypatch, *, frozen_version=None):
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
    facts, fund, sectors = l2_inputs()
    _freeze_l2(out, frozen_on="2019-01-10T08:00:00+00:00", lightgbm_version=frozen_version)
    b = sb.SleeveBuilder(output_dir=out, cache_dir=tmp_path / "cache",
                         now_utc=datetime(2019, 4, 1, 6, 30, tzinfo=timezone.utc),
                         candidates_file=lambda: cand, exclusions_file=lambda: excl, fetch=FakeFetch(data),
                         guards_fn=lambda _o: {}, l2_facts_fetch=lambda s: facts.get(s, {}),
                         fundamentals_reader=lambda syms: fund, sector_of=sectors, l2_params=L2_SMALL,
                         is_trading_day=lambda d: d.weekday() < 5 and pd.Timestamp(d) in CAL,
                         l2_records_dir=tmp_path / "reg" / "records",
                         l2_registry_path=tmp_path / "reg" / "registry.yaml")
    return b, out, data


def test_a_builder_pass_writes_l2_targets_equal_to_the_backtest_and_records_every_live_fit(tmp_path, monkeypatch):
    import yaml

    from ml import lgbm_ranker_panel_registry as reg

    b, out, data = _builder(tmp_path, monkeypatch)
    b.run()
    rec = _rec(out)
    assert rec["trades"] is True and rec["start"] == "2019-04-01"
    built = backtest_l2(data)
    ref = built["schedules"]
    for arm in ("blend", "gbm"):
        t = json.loads(sb.target_path(out, f"lab/l2_ml_ranker/{arm}", SIGNAL).read_text())
        assert t["fill_day"] == "2019-04-01" and t["cadence"] == "monthly"
        assert t["weights"] == ref[arm][FILL]
    # Amendment item 4: every live retrain recorded write-once, the entry at the latest.
    records = reg.read_records(tmp_path / "reg" / "records")
    assert records and all(r["source"] == "live" for r in records)
    by_day = {r["retrain_day"]: r["model_sha256"] for r in records}
    for f in built["fits"]:
        if f["retrain_day"] <= SIGNAL.strftime("%Y-%m-%d"):
            assert by_day[f["retrain_day"]] == f["model_sha256"]      # the live refit is the backtest's model
    e = yaml.safe_load((tmp_path / "reg" / "registry.yaml").read_text())["models"]["lgbm_ranker_panel"]
    assert e["trained_date"] == max(by_day) and e["cpcv_dsr"] == 0.3 and e["deployable"] is False


def test_a_live_retrain_under_another_lightgbm_version_builds_no_target(tmp_path, monkeypatch):
    b, out, _ = _builder(tmp_path, monkeypatch, frozen_version="0.0.1")
    events = b.run()
    for arm in ("blend", "gbm"):
        assert not sb.target_path(out, f"lab/l2_ml_ranker/{arm}", SIGNAL).exists()
    assert any(e.kind == "error" and "pinned 0.0.1" in e.detail for e in events)
    assert not (tmp_path / "reg" / "records").exists()


def test_a_failed_registry_write_builds_no_live_target(tmp_path, monkeypatch):
    from ml import lgbm_ranker_panel_registry as reg

    def boom(*a, **k):
        raise reg.RegistryWriteError("disk full")

    monkeypatch.setattr(reg, "record_fits", boom)
    b, out, _ = _builder(tmp_path, monkeypatch)
    events = b.run()
    assert not sb.target_path(out, "lab/l2_ml_ranker/gbm", SIGNAL).exists()
    assert any(e.kind == "error" and "disk full" in e.detail for e in events)


def test_the_scheduler_writes_eligibility_before_the_sleeve_builder_builds_targets(tmp_path, monkeypatch):
    """Verified order in one pass: the reads, then the sleeve stage, whose
    builder decides eligibility (decide_all) before it reads trading_sleeves."""
    calls = []
    real_decide, real_trading = le.decide_all, le.trading_sleeves
    monkeypatch.setattr(le, "decide_all", lambda *a, **k: calls.append("decide") or real_decide(*a, **k))
    monkeypatch.setattr(le, "trading_sleeves", lambda *a, **k: calls.append("trading") or real_trading(*a, **k))
    b, out, _ = _builder(tmp_path, monkeypatch)
    b.run()
    assert calls[:2] == ["decide", "trading"]
