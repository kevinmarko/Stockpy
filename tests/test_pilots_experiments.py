"""tests/test_pilots_experiments.py -- pilots/experiments.py (contract C-5).

Two kinds of test:

* :func:`pilots.experiments.build_experiments` on injected source payloads (pure);
* the real reads against the root conftest's per-test temp paper DB and temp lab DB
  (``_isolate_paper_and_transactions_db_in_tests`` / ``_isolate_paper_lab_db_in_tests``):
  never the operator's live database.
"""
from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone

import pytest

from pilots import experiments as ex

NOW = datetime(2026, 11, 26, 15, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# fake source payloads
# ---------------------------------------------------------------------------
def _strategy(sid, family, n, *, win=0.58, exp=0.009, sharpe=1.31, pnl=212.4, n_open=2, reason=None):
    return {"strategy_id": sid, "family": family, "n_closed": n, "n_open": n_open, "win_rate": win,
            "expectancy_pct": exp, "median_hold_days": 2.0, "sharpe_proxy": sharpe,
            "trades_per_day": 0.5, "total_realized_pnl": pnl, "first_trade": None, "last_trade": None,
            "reason": reason}


def _paper_outcomes():
    return {
        "generated_at": "2026-11-26T14:00:00+00:00", "since": None,
        "min_n": {"stats": 5, "sharpe": 10, "ic": 10},
        "strategies": [
            _strategy("main_pipeline", "main_pipeline", 99, win=0.55, exp=0.012),
            _strategy("module/momentum", "module_sleeve", 31),
            _strategy("module/control_random", "module_sleeve", 12, win=0.5, exp=0.005),
            _strategy("module/value", "module_sleeve", 4, win=None, exp=None, sharpe=None,
                      reason="n=4 < min 5 for win rate / expectancy / hold time"),
            _strategy("macd-trend/MACD_LongOnly", "forward_test", 3, win=None, exp=None, sharpe=None),
            _strategy("rulearm/s3_entry_rules/B", "rule_arm", 7, win=0.71, exp=0.02),
            _strategy("rulearm/s3_entry_rules/A", "rule_arm", 9, win=0.44, exp=0.001),
            _strategy("manual", "manual", 5),
        ],
        "modules": [
            {"module": "momentum", "sleeve": {"strategy_id": "module/momentum", "n_closed": 31, "win_rate": 0.58,
                                              "expectancy_pct": 0.009, "excess_vs_control_pct": 0.004,
                                              "reason": None}, "pipeline_attribution": {}},
            {"module": "value", "sleeve": {"strategy_id": "module/value", "n_closed": 4, "win_rate": None,
                                           "expectancy_pct": None, "excess_vs_control_pct": None,
                                           "reason": "sleeve n=4 below min 5"}, "pipeline_attribution": {}},
        ],
        "forward_tests": [],
    }


def _readiness(closed=38, target=50):
    return {"generated_at": "x", "freeze": {
        "available": True, "reason": None, "closed_pipeline_trades": closed, "target_trades": target,
        "open_pipeline_positions": ["AAA", "BBB"], "kelly_pace": {"status": "projected", "n_sample": 20},
        "quality": {"independence": {"effective_n": 24.0, "n_trades": 38, "reasons": []}},
    }, "track_record": {"available": True}}


def _forward_tests():
    return {"ledger_error": None, "sleeves": [
        {"strategy_id": "macd-trend/MACD_LongOnly", "strategy": "macd_trend", "closed_trades": 3, "held_qty": 0.0},
        {"strategy_id": "dip-buyer/RSI2_Gated", "strategy": "rsi2_mean_reversion", "closed_trades": 0,
         "held_qty": 5.0},
    ]}


def _eta_row(unit, n, planned, *, eta=None, reason=None, reached=False, is_control=False):
    return {"unit": unit, "n": n, "planned_n": planned, "progress": (n / planned) if planned else None,
            "reached": reached if planned else None, "eta_date": eta, "eta_unavailable_reason": reason,
            "is_control": is_control}


def _s2_card(read_state="collecting", frozen_read=None):
    return {
        "study_id": "s2_atr_stop", "doc_path": "docs/experiments/s2_atr_stop.md", "kind": "exit",
        "preregistered": {"arms": {"A": 2.5, "B": 2.0, "C": 3.5}, "control_arm": "A",
                          "starts_at": "2026-11-24T05:00:00+00:00"},
        "paused": False, "pause_reason": None, "read_state": read_state, "read_state_detail": "detail",
        "progress": {"legs_per_arm": {a: {"total": 10, "open": 4, "closed": 6, "row_lost": 0} for a in "ABC"}},
        "sample_eta": {"unit": "entries", "planned_n_field": "planned_entries", "study": {},
                       "arms": {a: _eta_row("entries", 10, 100, eta="2027-03-01", is_control=a == "A")
                                for a in "ABC"}},
        "frozen_read": frozen_read,
    }


def _s3_card():
    return {
        "study_id": "s3_entry_rules", "doc_path": "docs/experiments/s3_entry_rules.md", "kind": "entry",
        "preregistered": {"arms": {"A": 2.5, "B": 2.5}, "control_arm": "A",
                          "starts_at": "2026-11-25T15:00:00+00:00"},
        "paused": True, "pause_reason": "control setting drifted", "read_state": "collecting",
        "read_state_detail": None,
        "progress": {"legs_per_arm": {"A": {"total": 9, "open": 3, "closed": 6, "row_lost": 0},
                                      "B": {"total": 7, "open": 2, "closed": 5, "row_lost": 0}}},
        "sample_eta": {"unit": "sessions", "planned_n_field": "planned_days",
                       "study": _eta_row("sessions", 2, 60),
                       "arms": {a: _eta_row("legs", 7, None, reason="no per-arm planned n: every arm reads at "
                                                                   "the study's 60 planned observed sessions")
                                for a in "AB"}},
        "frozen_read": None,
    }


def _rule_studies(*cards):
    return {"generated_at": "x", "error": None, "studies": list(cards) or [_s2_card(), _s3_card()]}


def _promotions(rows=()):
    return {"error": None, "rows": list(rows)}


def _lab(stats=None, opened=None, started=False):
    stats = stats if stats is not None else {}
    opened = opened if opened is not None else {}
    return {"status": {"ledger": "lab", "available": True, "reason": None, "start_date": "2027-01-04",
                       "started": started, "arm_cash": 5000.0},
            "store_open": True, "stats": stats, "open": opened, "ids": sorted(set(stats) | set(opened))}


def _m1_collecting(**over):
    blk = ex._m1_unavailable("x")
    blk.update(read_state="collecting", read_state_detail=None,
               progress={"sleeves": [{"strategy_id": "module/momentum", "n": 7},
                                     {"strategy_id": "module/control_random", "n": 9}]})
    blk.update(over)
    return blk


def _payloads(**over):
    base = {"paper_outcomes": _paper_outcomes(), "readiness": _readiness(), "forward_tests": _forward_tests(),
            "rule_studies": _rule_studies(), "promotions": _promotions(), "lab": _lab(),
            "module_sleeve_targets": {"sleeves": {}, "session_date": None, "note": None},
            "rule_arm_registry": {"arms": []}, "lab_registry": {"sleeves": []},
            "m1": _m1_collecting()}
    base.update(over)
    return base


def _build(**over):
    payloads = _payloads(**over)
    errors = {k: None for k in payloads}
    return ex.build_experiments(payloads, errors, NOW)


def _row(out, sid):
    return next(r for r in out["rows"] if r["sleeve_id"] == sid)


# ---------------------------------------------------------------------------
# list payload (pure)
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# auto-discovery: a new strategy, sleeve or arm appears without editing a list
# ---------------------------------------------------------------------------
def test_a_strategy_no_family_claims_is_shown_as_other_never_dropped():
    po = _paper_outcomes()
    po["strategies"] += [_strategy("newfam/alpha_v1", "other", 12, win=0.6, exp=0.01),
                         _strategy("untagged", "other", 3)]  # not an experiment
    out = _build(paper_outcomes=po)
    row = _row(out, "newfam/alpha_v1")
    assert row["family"] == "other" and row["group"] == "newfam" and row["ledger"] == "main"
    assert row["n_closed"] == 12 and row["win_rate"] == pytest.approx(0.6)
    assert row["control"]["reason"] and row["status"] == "ready"  # 12 >= min_n.sharpe 10
    assert all(r["sleeve_id"] not in ("untagged", "manual") for r in out["rows"])


def test_every_row_family_is_named_in_families():
    po = _paper_outcomes()
    po["strategies"].append(_strategy("newfam/x", "other", 1))
    out = _build(paper_outcomes=po)
    fams = {f["id"]: f for f in out["families"]}
    assert [f["id"] for f in out["families"]][: len(ex.FAMILIES)] == list(ex.FAMILIES)
    for r in out["rows"]:
        assert r["family"] in fams and fams[r["family"]]["label"]
    # A family the backend table does not name (a future builder) is still listed.
    assert ex._families([{"family": "brand_new"}])[-1] == {"id": "brand_new", "label": "brand_new",
                                                           "short": "brand_new"}


def test_a_planned_module_sleeve_appears_before_its_first_fill():
    out = _build(module_sleeve_targets={"sleeves": {"module/new_signal": None,
                                                    "module/quiet": "no positive scores this session",
                                                    "module/momentum": None}})
    new = _row(out, "module/new_signal")
    assert new["family"] == "module_sleeve" and new["n_closed"] == 0 and new["n_open"] == 0
    assert new["win_rate"] is None and new["metrics_reason"] == "no closed trades yet"
    assert new["control"]["sleeve_id"] == ex.CONTROL_MODULE_ID
    assert "no positive scores" in _row(out, "module/quiet")["metrics_reason"]
    assert _row(out, "module/momentum")["n_closed"] == 31  # ledger row wins, not duplicated
    assert sum(r["sleeve_id"] == "module/momentum" for r in out["rows"]) == 1


def test_a_planned_rule_arm_appears_before_its_first_fill_with_no_peek_intact():
    out = _build(rule_arm_registry={"arms": [
        {"sleeve_id": "rulearm/s3_entry_rules/F", "study_id": "s3_entry_rules", "arm": "F"},
        {"sleeve_id": "rulearm/s3_entry_rules/B", "study_id": "s3_entry_rules", "arm": "B"}]})
    f = _row(out, "rulearm/s3_entry_rules/F")
    assert f["family"] == "rule_arm" and f["group"] == "s3_entry_rules"
    assert f["n_closed"] == 0 and f["n_open"] == 0
    assert f["win_rate"] is None and "withheld" in f["metrics_reason"]  # study not frozen
    assert sum(r["sleeve_id"] == "rulearm/s3_entry_rules/B" for r in out["rows"]) == 1
    assert _row(out, "rulearm/s3_entry_rules/B")["n_closed"] == 7


def test_rule_arm_registry_loader_matches_the_sleeve_step(monkeypatch):
    """The loader lists what RuleArmSleeveStep runs: every arm of every active entry
    study except the sizing-only ones."""
    from execution.rule_studies import KIND_ENTRY, active_studies, sizing_only_arms

    arms = ex._load_rule_arm_registry()["arms"]
    want = {f"rulearm/{st.study_id}/{a}" for st in active_studies() if st.kind == KIND_ENTRY
            for a in st.arm_ids if a not in sizing_only_arms(st)}
    assert {a["sleeve_id"] for a in arms} == want


def test_module_targets_loader(tmp_path, monkeypatch):
    from settings import settings

    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path))
    assert ex._load_module_targets()["sleeves"] == {}  # not written yet: ok, empty, with a note
    d = tmp_path / ex.MODULE_TARGETS_DIRNAME
    d.mkdir()
    (d / ex.MODULE_TARGETS_FILENAME).write_text(json.dumps({
        "session_date": "2026-11-26",
        "selections": {"module/a": {"skip": None}, "module/b": {"skip": "no dispersion"}, "x/y": {}},
        "sleeves": [{"strategy_id": "module/c", "skip": None}],
    }), encoding="utf-8")
    assert ex._load_module_targets()["sleeves"] == {"module/a": None, "module/b": "no dispersion", "module/c": None}
    (d / ex.MODULE_TARGETS_FILENAME).write_text("not json", encoding="utf-8")
    with pytest.raises(ValueError):
        ex._load_module_targets()


def test_module_targets_constants_match_the_sleeve_step():
    from execution import module_sleeves

    assert ex.MODULE_TARGETS_DIRNAME == module_sleeves.TARGETS_DIRNAME
    assert ex.MODULE_TARGETS_FILENAME == module_sleeves.TARGETS_FILENAME


def test_a_failed_registry_source_is_reported_and_ledger_rows_stay():
    payloads = _payloads()
    payloads["module_sleeve_targets"] = None
    errors = {k: None for k in payloads}
    errors["module_sleeve_targets"] = "ValueError: not json"
    out = ex.build_experiments(payloads, errors, NOW)
    assert out["sources"]["module_sleeve_targets"] == {"ok": False, "reason": "ValueError: not json"}
    assert _row(out, "module/momentum")["n_closed"] == 31


def test_detail_of_an_other_family_strategy_is_available():
    store = _main_store()
    _insert_closed(store.engine, "newfam/alpha_v1", 2, pnl=3.0)
    store.release()
    d = ex.compute_experiment_detail("newfam/alpha_v1")
    assert d["available"] is True and d["family"] == "other" and d["ledger"] == "main"
    assert len(d["trades"]) == 2 and d["control_sleeve_id"] is None


def test_contract_shape_and_json_safe():
    out = _build()
    assert set(out) == {"generated_at", "basis_note", "track_record", "ledgers", "families", "rows", "sources",
                        "m1"}
    # "sleeves": the paper-sleeves ledger's switch state (PR 2 of the ledger switch).
    assert set(out["ledgers"]) == {"main", "lab", "shadow", "sleeves"}
    assert set(out["ledgers"]["sleeves"]) == {"available", "reason", "switch_date", "switched",
                                              "switched_at_utc"}
    assert set(out["ledgers"]["lab"]) == {"available", "reason", "started", "start_date", "arm_cash"}
    json.dumps(out, allow_nan=False)
    keys = set(ex._blank_row("x", "lab", None, "lab"))
    for r in out["rows"]:
        assert set(r) == keys
        assert r["family"] in ex.FAMILIES
        assert r["status"] in ex.STATUSES
        assert r["ledger"] in ex.LEDGERS
        assert r["n_unit"] in ex.N_UNITS + (None,)
    assert all(s["ok"] for s in out["sources"].values())
    # manual trades are not an experiment
    assert not any(r["sleeve_id"] == "manual" for r in out["rows"])


def test_main_pipeline_counts_come_from_freeze_not_paper_outcomes():
    out = _build()
    main = _row(out, "main_pipeline")
    assert main["n_closed"] == 38 and main["n_needed"] == 50  # freeze, not paper_outcomes' 99
    assert main["n_unit"] == "trades" and main["progress"] == pytest.approx(38 / 50)
    assert main["metrics_n"] == 99  # paper_outcomes' own rows, labelled
    assert main["win_rate"] == 0.55 and main["expectancy_pct"] == 0.012
    assert main["n_open"] == 2
    assert out["track_record"] == {"closed": 38, "target": 50,
                                   "kelly_pace": {"status": "projected", "n_sample": 20}, "reason": None}


def test_main_pipeline_never_falls_back_to_paper_outcomes_count():
    out = ex.build_experiments(_payloads(readiness=None),
                               {**{k: None for k in _payloads()}, "readiness": "RuntimeError: boom"}, NOW)
    main = _row(out, "main_pipeline")
    assert main["n_closed"] is None and main["progress"] is None and main["n_needed"] is None
    assert main["status"] == "unavailable"
    assert main["metrics_n"] == 99
    assert out["track_record"]["closed"] is None and "boom" in out["track_record"]["reason"]
    assert out["sources"]["readiness"] == {"ok": False, "reason": "RuntimeError: boom"}
    # other families unaffected
    assert _row(out, "module/momentum")["n_closed"] == 31


def test_fractions_preserved_and_module_control():
    out = _build()
    mom = _row(out, "module/momentum")
    assert mom["family"] == "module_sleeve" and mom["group"] == "modules" and mom["ledger"] == "main"
    assert mom["win_rate"] == 0.58 and mom["expectancy_pct"] == 0.009 and mom["sharpe_proxy"] == 1.31
    assert mom["total_realized_pnl"] == 212.4
    assert mom["control"] == {"sleeve_id": "module/control_random", "excess_pct": 0.004, "reason": None}
    assert mom["n_needed"] == 10 and mom["n_unit"] == "trades" and mom["n_needed_basis"].startswith("min_n.sharpe")
    assert mom["progress"] == 1.0 and mom["eta_reason"] == "reached" and mom["status"] == "ready"
    assert mom["budget"] is not None
    ctl = _row(out, "module/control_random")
    assert ctl["status"] == "control" and ctl["control"]["sleeve_id"] is None
    val = _row(out, "module/value")
    assert val["control"]["excess_pct"] is None and "below min" in val["control"]["reason"]
    assert val["win_rate"] is None and val["progress"] == pytest.approx(0.4)
    assert val["status"] == "collecting"


def test_forward_tests_union_and_real_zero():
    out = _build()
    macd = _row(out, "macd-trend/MACD_LongOnly")
    assert macd["family"] == "forward_test" and macd["group"] == "macd_trend"
    assert macd["n_closed"] == 3 and macd["progress"] == pytest.approx(0.3)
    dip = _row(out, "dip-buyer/RSI2_Gated")  # registered, never traded
    assert dip["n_closed"] == 0 and dip["metrics_reason"] == "no closed trades yet"


def test_shadow_exit_study_entries_unit_progress_null():
    out = _build()
    b = _row(out, "shadow/s2_atr_stop/B")
    assert b["family"] == "shadow_arm" and b["ledger"] == "shadow" and b["group"] == "s2_atr_stop"
    assert b["n_closed"] == 6 and b["n_open"] == 4
    assert b["n_needed"] == 100 and b["n_unit"] == "entries" and "planned_entries" in b["n_needed_basis"]
    assert b["progress"] is None  # never entries / trades
    assert b["eta_date"] == "2027-03-01"
    assert b["control"]["sleeve_id"] == "shadow/s2_atr_stop/A" and b["control"]["excess_pct"] is None
    assert b["win_rate"] is None and b["budget"] is None
    assert b["doc_path"] == "docs/experiments/s2_atr_stop.md"
    assert _row(out, "shadow/s2_atr_stop/A")["status"] == "control"


def test_an_activated_s5_appears_as_three_shadow_arms_without_outcomes():
    """D2 S5 PR 2: S5's card (kind exit_rules, every arm at k_act) adds three
    shadow-arm rows on its own: counts and the planned n only, no metric."""
    card = {
        "study_id": "s5_exit_rules", "doc_path": "docs/experiments/s5_exit_rules.md", "kind": "exit_rules",
        "preregistered": {"arms": {"A": 2.0, "B": 2.0, "C": 2.0}, "control_arm": "A",
                          "starts_at": "2028-03-04T05:00:00+00:00", "activation_multiple": 2.0,
                          "exit_profiles": {"A": {"trailing": False, "time_stop_sessions": None},
                                            "B": {"trailing": True, "time_stop_sessions": None},
                                            "C": {"trailing": False, "time_stop_sessions": 20}}},
        "paused": False, "pause_reason": None, "read_state": "collecting", "read_state_detail": None,
        "progress": {"legs_per_arm": {a: {"total": 12, "open": 9, "closed": 3, "row_lost": 0} for a in "ABC"}},
        "sample_eta": {"unit": "entries", "planned_n_field": "planned_entries", "study": {},
                       "arms": {a: _eta_row("entries", 12, 120, is_control=a == "A") for a in "ABC"}},
        "frozen_read": None,
    }
    out = _build(rule_studies=_rule_studies(_s2_card(), card))
    rows = {a: _row(out, f"shadow/s5_exit_rules/{a}") for a in "ABC"}
    assert rows["A"]["status"] == "control"
    for arm in "BC":
        r = rows[arm]
        assert r["family"] == "shadow_arm" and r["group"] == "s5_exit_rules" and r["ledger"] == "shadow"
        assert (r["n_closed"], r["n_open"], r["n_needed"], r["n_unit"]) == (3, 9, 120, "entries")
        assert r["win_rate"] is None and r["expectancy_pct"] is None and r["progress"] is None
        assert r["control"]["sleeve_id"] == "shadow/s5_exit_rules/A" and r["control"]["excess_pct"] is None
        assert "frozen read" in r["metrics_reason"]


def test_days_unit_gives_null_progress():
    card = _s3_card()
    card["sample_eta"]["arms"]["B"] = _eta_row("sessions", 20, 60)
    out = _build(rule_studies=_rule_studies(_s2_card(), card))
    b = _row(out, "shadow/s3_entry_rules/B")
    assert b["n_unit"] == "days" and b["n_needed"] == 60 and b["progress"] is None


def test_entry_study_arm_without_planned_n():
    out = _build()
    b = _row(out, "shadow/s3_entry_rules/B")
    assert b["n_needed"] is None and b["n_needed_basis"] is None and b["n_unit"] == "legs"
    assert b["progress"] is None and "no per-arm planned n" in b["eta_reason"]
    assert b["status"] == "collecting" and b["status_reason"] == "control setting drifted"


def test_rule_arm_rows_withhold_metrics_before_frozen_read():
    out = _build()
    b = _row(out, "rulearm/s3_entry_rules/B")
    assert b["family"] == "rule_arm" and b["ledger"] == "main" and b["group"] == "s3_entry_rules"
    assert b["n_closed"] == 7 and b["metrics_n"] == 7
    assert b["win_rate"] is None and b["expectancy_pct"] is None and "frozen read" in b["metrics_reason"]
    assert b["control"]["sleeve_id"] == "rulearm/s3_entry_rules/A" and b["control"]["excess_pct"] is None
    assert b["progress"] is None
    assert _row(out, "rulearm/s3_entry_rules/A")["status"] == "control"


def test_verdict_from_frozen_read_and_status_decided():
    frozen = {"study_id": "s2_atr_stop", "results": {"B": {"verdict": "KEEP", "verdict_reason": "rule not met"},
                                                       "C": {"verdict": "ADOPT", "verdict_reason": "rejects"}}}
    out = _build(rule_studies=_rule_studies(_s2_card("frozen", frozen), _s3_card()))
    b = _row(out, "shadow/s2_atr_stop/B")
    assert b["verdict"] == "KEEP" and b["verdict_reason"] == "rule not met" and b["status"] == "decided"
    assert "frozen read" in b["control"]["reason"]


def test_adopted_and_rolled_back_from_promotions():
    rows = [{"id": 2, "study_id": "s2_atr_stop", "arm": "C", "key": "PAPER_PIPELINE_ATR_STOP_MULTIPLE",
             "value_before": 2.5, "value_after": 3.5, "status": "rolled_back", "reason": "operator"},
            {"id": 1, "study_id": "s2_atr_stop", "arm": "B", "key": "PAPER_PIPELINE_ATR_STOP_MULTIPLE",
             "value_before": 2.5, "value_after": 2.0, "status": "applied", "reason": None},
            {"id": 0, "study_id": "s2_atr_stop", "arm": "B", "status": "refused"}]
    out = _build(promotions=_promotions(rows))
    assert _row(out, "shadow/s2_atr_stop/B")["status"] == "adopted"
    assert _row(out, "shadow/s2_atr_stop/C")["status"] == "rolled_back"
    assert "promotion #1" in _row(out, "shadow/s2_atr_stop/B")["status_reason"]


def test_ready_and_not_started_states():
    card = _s2_card("read_point_reached_unfrozen")
    out = _build(rule_studies=_rule_studies(card))
    assert _row(out, "shadow/s2_atr_stop/B")["status"] == "ready"
    future = _s2_card()
    future["preregistered"]["starts_at"] = (NOW + timedelta(days=3)).isoformat()
    out = _build(rule_studies=_rule_studies(future))
    assert _row(out, "shadow/s2_atr_stop/B")["status"] == "not_started"


def test_lab_rows_null_metrics_and_min_n_win_rate():
    lab = _lab(stats={"lab/l1_momentum/managed": {"n": 6, "realized_pnl": 41.0, "wins": 4, "last_exit_ts": None},
                      "lab/l2_ml_ranker/top": {"n": 3, "realized_pnl": -5.0, "wins": 1, "last_exit_ts": None},
                      "lab/control/equal_weight": {"n": 2, "realized_pnl": 1.0, "wins": 1, "last_exit_ts": None}},
               opened={"lab/l1_momentum/managed": 2})
    out = _build(lab=lab)
    m = _row(out, "lab/l1_momentum/managed")
    assert m["family"] == "lab" and m["ledger"] == "lab" and m["group"] == "l1_momentum"
    assert m["expectancy_pct"] is None and m["sharpe_proxy"] is None and m["metrics_reason"] == ex.LAB_NO_PEEK
    assert m["win_rate"] is None and m["total_realized_pnl"] is None  # no peeking: counts only
    assert m["n_closed"] == 6 and m["n_open"] == 2
    # No registry payload here: every id is "not in the lab registry", still shown (never dropped).
    assert m["n_needed"] is None and m["progress"] is None and "not in the lab registry" in m["eta_reason"]
    assert m["status"] == "not_started" and m["budget"] is not None
    small = _row(out, "lab/l2_ml_ranker/top")
    assert small["win_rate"] is None and small["metrics_reason"] == ex.LAB_NO_PEEK
    assert _row(out, "lab/control/equal_weight")["status"] == "control"
    assert out["ledgers"]["lab"]["reason"] == ex.LAB_NOT_RUNNING  # not started yet


def _lab_registry():
    from execution import lab_registry

    return {"sleeves": lab_registry.planned_sleeve_dicts()}


def test_every_registered_lab_arm_is_listed_before_the_lab_starts():
    out = _build(lab=_lab(started=False), lab_registry=_lab_registry())
    lab = {r["sleeve_id"]: r for r in out["rows"] if r["family"] == "lab"}
    assert len(lab) == 15  # lab_README's cash table
    m = lab["lab/l1_momentum/managed"]
    assert m["group"] == "l1_momentum" and m["n_closed"] == 0 and m["n_open"] == 0  # nothing can have traded
    assert m["control"]["sleeve_id"] == "lab/l1_momentum/raw"
    assert m["eta_date"] == "2027-02-26" and "L1 fidelity read (planned;" in m["eta_reason"]
    assert m["status"] == "not_started" and m["status_reason"] == "L1: paper from 2026-12-01 if both arms pass the gate"
    assert m["doc_path"] == "docs/experiments/l1_momentum.md"
    assert m["win_rate"] is None and m["metrics_reason"] == ex.LAB_NO_PEEK  # no peeking, unchanged
    raw = lab["lab/l1_momentum/raw"]
    assert raw["control"]["sleeve_id"] is None and raw["control"]["reason"].startswith("this row is the control")
    losers = lab["lab/l5_short_term_reversal/losers"]
    assert losers["control"]["sleeve_id"] == "lab/control/equal_weight"
    assert "only if the treatment arm and lab/control/equal_weight both pass the gate" in losers["status_reason"]
    eq = lab["lab/control/equal_weight"]
    assert eq["group"] == "control" and "L5" in eq["control"]["reason"] and eq["eta_date"] is None
    assert lab["lab/l2_ml_ranker/gbm"]["eta_date"] == "2027-05-03"
    # L4 is registered (operator OK 2026-11-30): it shows its paper condition, not the OK reason.
    trend = lab["lab/l4_etf_trend/trend"]
    assert trend["status"] == "not_started" and "operator's OK" not in trend["status_reason"]
    assert trend["status_reason"] == "L4: paper from 2027-01-04 if both arms pass the gate"
    assert trend["control"]["sleeve_id"] == "lab/l4_etf_trend/sixty_forty"
    # L2 is built (operator OK 2026-11-30): it shows its paper condition, which adds the IC gate.
    gbm = lab["lab/l2_ml_ranker/gbm"]
    assert gbm["status"] == "not_started" and "operator's OK" not in gbm["status_reason"]
    assert gbm["status_reason"] == ("L2: paper from 2027-02-01 only if both arms pass the gate "
                                    "and the IC gate passes")
    assert gbm["control"]["sleeve_id"] == "lab/l2_ml_ranker/blend"
    assert not [sid for sid in lab if "l9_random_lottery" in sid]  # backtest only: no sleeves
    assert out["sources"]["lab_registry"]["ok"] is True
    json.dumps(out, allow_nan=False)


def test_registered_and_unregistered_lab_arms_once_the_lab_trades():
    lab = _lab(stats={"lab/l1_momentum/managed": {"n": 4, "realized_pnl": 9.0, "wins": 3, "last_exit_ts": None},
                      "lab/l10_new/arm_x": {"n": 1, "realized_pnl": 1.0, "wins": 1, "last_exit_ts": None}},
               started=True)
    out = _build(lab=lab, lab_registry=_lab_registry(), )
    m = _row(out, "lab/l1_momentum/managed")
    assert m["n_closed"] == 4 and m["status"] == "collecting" and m["win_rate"] is None
    assert _row(out, "lab/l3_quality/quality")["n_closed"] == 0  # registered, not traded: a real 0
    new = _row(out, "lab/l10_new/arm_x")  # traded but not registered: shown, never dropped
    assert new["group"] == "l10_new" and "not in the lab registry" in new["eta_reason"]


def test_a_failed_lab_registry_falls_back_to_ledger_rows():
    payloads = _payloads(lab=_lab(stats={"lab/l1_momentum/managed": {"n": 2, "realized_pnl": 1.0, "wins": 1}}))
    payloads["lab_registry"] = None
    errors = {k: None for k in payloads}
    errors["lab_registry"] = "ImportError: boom"
    out = ex.build_experiments(payloads, errors, NOW)
    assert out["sources"]["lab_registry"] == {"ok": False, "reason": "ImportError: boom"}
    assert [r["sleeve_id"] for r in out["rows"] if r["family"] == "lab"] == ["lab/l1_momentum/managed"]


def test_lab_registry_loader_is_the_registry():
    from execution import lab_registry

    got = ex._load_lab_registry()["sleeves"]
    assert [p["sleeve_id"] for p in got] == [p.sleeve_id for p in lab_registry.planned_sleeves()]


def test_lab_ledger_not_running_reason_when_no_trades():
    out = _build(lab=_lab(started=True))
    assert out["ledgers"]["lab"]["reason"] == ex.LAB_NOT_RUNNING
    assert not any(r["family"] == "lab" for r in out["rows"])
    out = _build(lab=_lab(stats={"lab/l1_momentum/managed": {"n": 1, "realized_pnl": 1.0, "wins": 1}},
                          started=True))
    assert out["ledgers"]["lab"]["reason"] is None


def test_track_record_never_fed_by_sleeves_shadow_or_lab():
    """Perturbation: inflate every sleeve / rule-arm / shadow / lab number; the
    track record and the main_pipeline row's counts do not move."""
    base = _build()
    po = _paper_outcomes()
    for s in po["strategies"]:
        if s["family"] != "main_pipeline":
            s["n_closed"] = 10_000
            s["total_realized_pnl"] = 1e9
    s2 = _s2_card()
    for c in s2["progress"]["legs_per_arm"].values():
        c["closed"] = 5_000
    lab = _lab(stats={"lab/l1_momentum/managed": {"n": 7_777, "realized_pnl": 1e9, "wins": 7_000}}, started=True)
    out = _build(paper_outcomes=po, rule_studies=_rule_studies(s2, _s3_card()), lab=lab)
    assert out["track_record"] == base["track_record"]
    main, main0 = _row(out, "main_pipeline"), _row(base, "main_pipeline")
    for k in ("n_closed", "n_needed", "progress", "n_open"):
        assert main[k] == main0[k]
    assert out["track_record"]["closed"] == 38


def test_each_source_degrades_alone(monkeypatch):
    monkeypatch.setattr(ex, "_load_paper_outcomes", lambda db_url: _paper_outcomes())
    monkeypatch.setattr(ex, "_load_readiness", lambda: _readiness())
    monkeypatch.setattr(ex, "_load_forward_tests", lambda db_url: _forward_tests())
    monkeypatch.setattr(ex, "_load_promotions", lambda: _promotions())
    monkeypatch.setattr(ex, "_load_lab", lambda now=None: _lab())

    def boom():
        raise RuntimeError("shadow store locked")

    monkeypatch.setattr(ex, "_load_rule_studies", boom)
    out = ex.compute_experiments(now=NOW)
    assert out["sources"]["rule_studies"]["ok"] is False
    assert "shadow store locked" in out["sources"]["rule_studies"]["reason"]
    assert out["sources"]["paper_outcomes"]["ok"] is True
    assert not any(r["family"] == "shadow_arm" for r in out["rows"])
    assert _row(out, "module/momentum")["n_closed"] == 31
    assert _row(out, "main_pipeline")["n_closed"] == 38
    ra = _row(out, "rulearm/s3_entry_rules/B")
    assert ra["status"] == "unavailable" and "shadow store locked" in ra["status_reason"]
    assert out["ledgers"]["shadow"]["available"] is False


def test_paper_outcomes_error_payload_is_not_ok():
    po = {**_paper_outcomes(), "strategies": [], "modules": [], "error": "OperationalError: locked"}
    out = _build(paper_outcomes=po)
    assert out["sources"]["paper_outcomes"] == {"ok": False, "reason": "OperationalError: locked"}
    assert out["ledgers"]["main"] == {"available": False, "reason": "OperationalError: locked"}
    assert _row(out, "main_pipeline")["n_closed"] == 38  # freeze still there
    assert not any(r["family"] == "module_sleeve" for r in out["rows"])


def test_one_family_builder_failure_isolated(monkeypatch):
    def boom(*a, **k):
        raise ValueError("bad card")

    monkeypatch.setattr(ex, "_shadow_rows", boom)
    out = _build()
    assert out["sources"]["rows:shadow_arm"]["ok"] is False
    assert _row(out, "module/momentum")["n_closed"] == 31


def test_compute_experiments_never_raises(monkeypatch):
    monkeypatch.setattr(ex, "build_experiments", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    out = ex.compute_experiments(now=NOW)
    assert out["rows"] == [] and "experiments unavailable" in out["error"]


def test_build_does_not_mutate_inputs():
    payloads = _payloads()
    snap = copy.deepcopy(payloads)
    ex.build_experiments(payloads, {k: None for k in payloads}, NOW)
    assert payloads == snap


# ---------------------------------------------------------------------------
# real temp databases (root conftest isolation)
# ---------------------------------------------------------------------------
_T0 = datetime(2026, 11, 2, 15, 0)


def _main_store():
    from data.paper_account_store import PaperAccountStore

    return PaperAccountStore()  # the conftest's per-test temp DB


def _insert_closed(engine, sid, n, *, pnl=10.0, day0=0, ctx=None, partial=None):
    from sqlalchemy import insert

    from data.paper_account_store import PaperClosedTrade

    with engine.begin() as conn:
        for i in range(n):
            entry = _T0 + timedelta(days=day0 + i)
            vals = dict(strategy_id=sid, symbol=f"S{i}", side="sell", qty=1.0, entry_ts=entry,
                        entry_price=100.0, exit_ts=entry + timedelta(days=1), exit_price=100.0 + pnl,
                        commission=0.0, realized_pnl=pnl, realized_pnl_pct=pnl / 100.0,
                        holding_period_days=1.0, close_reason="signal_sell",
                        exit_context_json=json.dumps(ctx) if ctx is not None else None)
            conn.execute(insert(PaperClosedTrade.__table__).values(**vals))


def _insert_orders(engine, sid, statuses):
    from sqlalchemy import insert

    from data.paper_account_store import PaperOrder

    with engine.begin() as conn:
        for i, st in enumerate(statuses):
            conn.execute(insert(PaperOrder.__table__).values(
                client_order_id=f"{sid}-{i}", symbol="AAA", side="buy", qty=10.0, filled_qty=5.0,
                status=st, strategy_id=sid, timestamp=_T0))


def test_detail_filters_by_strategy_and_orders_newest_first(monkeypatch):
    store = _main_store()
    _insert_closed(store.engine, "module/momentum", 3, pnl=5.0, ctx={"exit_session": "post"})
    _insert_closed(store.engine, "module/control_random", 2, pnl=-2.0)
    _insert_closed(store.engine, "main_pipeline", 4, pnl=1.0)
    _insert_orders(store.engine, "module/momentum", ["filled", "partially_filled", "PARTIALLY_FILLED"])
    _insert_orders(store.engine, "main_pipeline", ["filled"])
    store.release()

    d = ex.compute_experiment_detail("module/momentum")
    assert d["available"] is True and d["ledger"] == "main" and d["family"] == "module_sleeve"
    assert len(d["trades"]) == 3
    assert [t["exit_ts"] for t in d["trades"]] == sorted((t["exit_ts"] for t in d["trades"]), reverse=True)
    assert all(t["realized_pnl"] == 5.0 and t["realized_pnl_pct"] == 0.05 for t in d["trades"])
    assert all(t["exit_session"] == "post" for t in d["trades"])
    assert d["equity_curve"][-1]["cum_realized_pnl"] == pytest.approx(15.0)
    assert [p["cum_realized_pnl"] for p in d["control_curve"]] == [pytest.approx(-2.0), pytest.approx(-4.0)]
    assert d["control_sleeve_id"] == "module/control_random"
    assert d["partial_fills"] == {"orders": 3, "partial": 2, "reason": None}
    # No stored fill context on these orders: a reason, never 0 bps.
    assert d["impact"]["bps"] is None and d["impact"]["orders"] == 3 and d["impact"]["measured"] == 0
    assert "recorded a fill context" in d["impact"]["reason"]
    assert d["independence"]["effective_n"] is None and d["backtest"]["sharpe"] is None
    json.dumps(d, allow_nan=False)


def test_detail_impact_from_stored_fill_contexts():
    """The drawer's impact comes from the sleeve's own filled orders' stored
    fill contexts (notional-weighted), never another sleeve's."""
    from sqlalchemy import insert

    from data.paper_account_store import PaperOrder

    store = _main_store()
    _insert_closed(store.engine, "module/momentum", 1, pnl=5.0)
    with store.engine.begin() as conn:
        for i, (sid, q, bps) in enumerate([("module/momentum", 100, 2.0), ("module/momentum", 300, 6.0),
                                           ("main_pipeline", 100, 50.0)]):
            conn.execute(insert(PaperOrder.__table__).values(
                client_order_id=f"fc-{i}", symbol="AAA", side="buy", qty=q, filled_qty=q,
                filled_avg_price=10.0, status="filled", strategy_id=sid, timestamp=_T0,
                fill_context_json=json.dumps({"impact_bps": bps, "impact_note": None,
                                              "adv_shares": 10_000, "filled_qty": q})))
    store.release()

    imp = ex.compute_experiment_detail("module/momentum")["impact"]
    assert imp["bps"] == pytest.approx(5.0) and imp["bps_median"] == pytest.approx(4.0)
    assert imp["adv_participation"] == pytest.approx(0.02)
    assert imp["measured"] == 2 and imp["orders"] == 2 and imp["reason"] is None


def test_detail_main_pipeline_independence_from_readiness(monkeypatch):
    store = _main_store()
    _insert_closed(store.engine, "main_pipeline", 2)
    store.release()
    monkeypatch.setattr(ex, "_load_readiness", lambda: _readiness())
    d = ex.compute_experiment_detail("main_pipeline")
    assert d["available"] is True and len(d["trades"]) == 2
    assert d["independence"] == {"effective_n": 24.0, "n": 38, "reason": None}
    assert d["control_curve"] == []


def test_detail_trades_capped_at_limit(monkeypatch):
    monkeypatch.setattr(ex, "TRADES_LIMIT", 3)
    store = _main_store()
    _insert_closed(store.engine, "module/momentum", 5)
    store.release()
    d = ex.compute_experiment_detail("module/momentum")
    assert len(d["trades"]) == 3 and len(d["equity_curve"]) == 5
    assert "newest 3 of 5" in d["reason"]


def test_detail_unknown_sleeve_is_unavailable_not_error():
    _main_store().release()
    for sid in ("module/nope", "manual", "", "x" * 500, "shadow/s9_none/B", None, 42):
        d = ex.compute_experiment_detail(sid)
        assert d["available"] is False, sid
        assert d["trades"] == [] and d["reason"]


def test_detail_shadow_and_registered_forward_test():
    _main_store().release()
    d = ex.compute_experiment_detail("shadow/s2_atr_stop/B")
    assert d["available"] is True and d["ledger"] == "shadow" and d["trades"] == []
    assert d["partial_fills"]["orders"] is None
    from execution.forward_test_ids import all_sleeves

    sid = all_sleeves()[0][0]
    d = ex.compute_experiment_detail(sid)
    assert d["available"] is True and d["trades"] == [] and d["family"] == "forward_test"
    assert d["partial_fills"]["orders"] == 0


def _frozen_s3():
    card = _s3_card()
    card["read_state"], card["frozen_read"] = "frozen", {"results": {}}
    return card


def _seed_rule_arm_trades():
    store = _main_store()
    _insert_closed(store.engine, "rulearm/s3_entry_rules/B", 2)
    _insert_closed(store.engine, "rulearm/s3_entry_rules/A", 2)
    store.release()


def test_detail_rule_arm_not_frozen_withholds_trades_and_curves(monkeypatch):
    """No-peek: a rule arm's trades / curve / control curve stay hidden before the frozen read."""
    _seed_rule_arm_trades()
    monkeypatch.setattr(ex, "_load_rule_studies", lambda: _rule_studies(_s3_card()))
    d = ex.compute_experiment_detail("rulearm/s3_entry_rules/B")
    assert d["available"] is True and d["family"] == "rule_arm"
    assert d["trades"] == [] and d["equity_curve"] == [] and d["control_curve"] is None
    assert "withheld until the study's frozen read" in d["reason"]
    assert d["control_curve_reason"] == d["reason"]
    json.dumps(d, allow_nan=False)


def test_detail_rule_arm_unreadable_study_fails_closed(monkeypatch):
    _seed_rule_arm_trades()

    def boom():
        raise RuntimeError("studies down")

    monkeypatch.setattr(ex, "_load_rule_studies", boom)
    d = ex.compute_experiment_detail("rulearm/s3_entry_rules/B")
    assert d["trades"] == [] and d["equity_curve"] == [] and d["control_curve"] is None
    assert "studies down" in d["reason"]


def test_detail_rule_arm_frozen_shows_trades(monkeypatch):
    _seed_rule_arm_trades()
    monkeypatch.setattr(ex, "_load_rule_studies", lambda: _rule_studies(_frozen_s3()))
    d = ex.compute_experiment_detail("rulearm/s3_entry_rules/B")
    assert d["available"] is True and len(d["trades"]) == 2 and len(d["equity_curve"]) == 2


def test_detail_lab_withholds_trades_and_curves():
    """No-peek (lab_README.md): lab detail has no trades or curves, with the lab reason."""
    from execution import paper_lab_ledger as pll

    lab = pll.open_lab_store()
    _insert_closed(lab.engine, "lab/l1_momentum/managed", 2, pnl=3.0)
    lab.release()
    main = _main_store()
    main.release()
    d = ex.compute_experiment_detail("lab/l1_momentum/managed")
    assert d["available"] is True and d["ledger"] == "lab"
    assert d["trades"] == [] and d["equity_curve"] == [] and d["control_curve"] is None
    assert d["reason"] == ex.LAB_NO_PEEK


def test_lab_list_rows_show_counts_only():
    lab = _lab(stats={"lab/l1_momentum/managed": {"n": 9, "realized_pnl": 41.0, "wins": 7, "last_exit_ts": None}},
               opened={"lab/l1_momentum/managed": 1})
    m = _row(_build(lab=lab), "lab/l1_momentum/managed")
    assert m["n_closed"] == 9 and m["n_open"] == 1 and m["budget"] is not None
    for k in ("win_rate", "total_realized_pnl", "expectancy_pct", "sharpe_proxy"):
        assert m[k] is None, k
    assert m["metrics_reason"] == ex.LAB_NO_PEEK


def test_independence_reasons_mapping_is_joined(monkeypatch):
    rd = _readiness()
    rd["freeze"]["quality"]["independence"]["reasons"] = {"design_effect": "too few clusters",
                                                          "other": "second reason"}
    monkeypatch.setattr(ex, "_load_readiness", lambda: rd)
    out = ex._independence()
    assert out["effective_n"] == 24.0 and out["reason"] == "too few clusters; second reason"
    rd["freeze"]["quality"]["independence"]["reasons"] = {}
    assert ex._independence()["reason"] is None


def test_detail_notes_when_operator_exclusions_unreadable(monkeypatch):
    store = _main_store()
    _insert_closed(store.engine, "main_pipeline", 2)
    store.release()
    monkeypatch.setattr(ex, "_load_readiness", lambda: _readiness())

    def boom(rows, **_kw):
        raise RuntimeError("no exclusions")

    # The detail applies exclusions per position round trip (the freeze rule).
    monkeypatch.setattr("execution.model_trade_policy.excluded_round_trip_flags", boom)
    d = ex.compute_experiment_detail("main_pipeline")
    assert len(d["trades"]) == 2
    assert ex.EXCLUSIONS_UNREADABLE in d["reason"]


def test_curve_reports_rows_skipped_for_null_pnl(monkeypatch):
    ts = "2026-11-01T00:00:00+00:00"
    # entry_ts before M1's cutoff: a module sleeve's rows with no entry time
    # would be withheld until M1's read is frozen (fail closed).
    rows = [{"realized_pnl": p, "exit_ts": ts, "entry_ts": "2026-10-30T15:00:00"}
            for p in (5.0, None, float("nan"), 1.0)]
    curve, skipped = ex._curve(rows)
    assert skipped == 2 and [c["cum_realized_pnl"] for c in curve] == [5.0, 6.0]
    store = _main_store()
    _insert_closed(store.engine, "module/momentum", 1)
    store.release()
    monkeypatch.setattr(ex, "_closed_rows", lambda engine, sid: (rows if sid == "module/momentum" else [], True))
    d = ex.compute_experiment_detail("module/momentum")
    assert d["curve_skipped"] == 2 and "2 closed trade(s)" in d["curve_basis"]


def test_forward_n_open_none_without_outcomes_row_or_held_qty():
    ft = {"ledger_error": None, "sleeves": [
        {"strategy_id": "macd-trend/MACD_LongOnly", "strategy": "macd_trend", "closed_trades": 3, "held_qty": 0.0},
        {"strategy_id": "dip-buyer/RSI2_Gated", "strategy": "rsi2_mean_reversion", "closed_trades": 0}]}
    dip = _row(_build(forward_tests=ft), "dip-buyer/RSI2_Gated")
    assert dip["n_closed"] == 0 and dip["n_open"] is None
    held = _row(_build(), "dip-buyer/RSI2_Gated")  # held_qty 5.0 -> a real open leg
    assert held["n_open"] == 1


def test_detail_lab_ledger_missing():
    d = ex.compute_experiment_detail("lab/l1_momentum/managed")
    assert d["available"] is False and d["ledger"] == "lab"


def test_compute_experiments_end_to_end_on_temp_db(monkeypatch):
    """Real paper_outcomes / forward_tests / lab reads on the per-test temp DBs; the
    main_pipeline row's count equals the real readiness freeze count, which counts
    main_pipeline only, never the sleeves / lab arms seeded beside it."""
    store = _main_store()
    _insert_closed(store.engine, "main_pipeline", 3)
    _insert_closed(store.engine, "module/momentum", 12, pnl=2.0)
    _insert_closed(store.engine, "module/control_random", 6, pnl=1.0)
    store.release()
    from execution import paper_lab_ledger as pll

    lab = pll.open_lab_store()
    _insert_closed(lab.engine, "lab/l1_momentum/managed", 6, pnl=4.0)
    lab.release()

    monkeypatch.setattr(ex, "_load_rule_studies", lambda: _rule_studies(_s2_card()))
    monkeypatch.setattr(ex, "_load_promotions", lambda: _promotions())
    out = ex.compute_experiments(now=NOW)
    json.dumps(out, allow_nan=False)
    for name in ("paper_outcomes", "forward_tests", "lab", "readiness"):
        assert out["sources"][name]["ok"] is True, (name, out["sources"][name])
    main = _row(out, "main_pipeline")
    assert out["track_record"]["closed"] == main["n_closed"]
    assert main["n_closed"] == 3  # main_pipeline only: 12 + 6 module trades and 6 lab trades are not in it
    mom = _row(out, "module/momentum")
    assert mom["n_closed"] == 12 and mom["win_rate"] == 1.0
    assert mom["control"]["excess_pct"] == pytest.approx(0.02 - 0.01)
    lab_row = _row(out, "lab/l1_momentum/managed")
    assert lab_row["n_closed"] == 6 and lab_row["win_rate"] is None and lab_row["expectancy_pct"] is None
    assert out["ledgers"]["lab"]["reason"] == ex.LAB_NOT_RUNNING  # PAPER_LAB_START_DATE is in the future
    assert any(r["family"] == "forward_test" and r["n_closed"] == 0 for r in out["rows"])


def test_curve_excludes_null_ts_points_and_counts_them_skipped():
    ts = "2026-11-01T00:00:00+00:00"
    rows = [{"realized_pnl": 5.0, "exit_ts": ts}, {"realized_pnl": 9.0, "exit_ts": None},
            {"realized_pnl": 1.0, "exit_ts": ts}]
    curve, skipped = ex._curve(rows)
    assert skipped == 1 and [c["cum_realized_pnl"] for c in curve] == [5.0, 6.0]
    assert all(c["ts"] is not None for c in curve)


def test_downsample_keeps_first_last_and_even_spacing():
    curve = [{"ts": str(i), "cum_realized_pnl": float(i)} for i in range(5001)]
    out, orig = ex._downsample(curve)
    assert orig == 5001 and len(out) <= ex.CURVE_MAX_POINTS
    assert out[0] == curve[0] and out[-1] == curve[-1]
    vals = [c["cum_realized_pnl"] for c in out]
    assert vals == sorted(vals)
    gaps = {int(b - a) for a, b in zip(vals, vals[1:])}
    assert max(gaps) - min(gaps) <= 1  # evenly spaced
    small = curve[:ex.CURVE_MAX_POINTS]
    same, none = ex._downsample(small)
    assert same == small and none is None


def test_detail_reports_curve_downsampled(monkeypatch):
    store = _main_store()
    _insert_closed(store.engine, "module/momentum", 1)
    store.release()
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    big = [{"trade_id": i, "symbol": "S", "entry_ts": base, "exit_ts": base + timedelta(hours=i),
            "realized_pnl": 1.0, "realized_pnl_pct": 0.01, "close_reason": "x"} for i in range(1500)]
    monkeypatch.setattr(ex, "_closed_rows", lambda engine, sid: (big if sid == "module/momentum" else [], True))
    d = ex.compute_experiment_detail("module/momentum")
    assert d["curve_downsampled"] == 1500 and len(d["equity_curve"]) <= ex.CURVE_MAX_POINTS
    assert d["equity_curve"][-1]["cum_realized_pnl"] == 1500.0
    # a short curve reports null
    monkeypatch.setattr(ex, "_closed_rows", lambda engine, sid: (big[:10] if sid == "module/momentum" else [], True))
    assert ex.compute_experiment_detail("module/momentum")["curve_downsampled"] is None


# ---------------------------------------------------------------------------
# the M1 block (docs/experiments/m1_module_sleeves.md; D1 PR 3)
# ---------------------------------------------------------------------------
def _m1_rows():
    from tests.test_module_sleeve_study import row

    # ET entry 2026-12-01 10:00, exit the next day: counted trips.
    return ([row("module/macd_momentum", datetime(2026, 12, 1, 10), datetime(2026, 12, 2, 10), 0.02)
             for _ in range(3)]
            + [row("module/control_random", datetime(2026, 12, 1, 10), datetime(2026, 12, 2, 10), 0.01)
               for _ in range(2)])


def _m1_state(**over):
    st = {"frozen": False, "state": "not_frozen", "detail": None, "read": None, "path": "/x/m1_read.json"}
    st.update(over)
    return st


_NO_RESULT_KEYS = {"mean_pct", "d_pct", "p", "p_holm", "excess", "mean_usd", "welch_p"}


def _keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from _keys(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _keys(v)


def test_m1_block_collecting_is_counts_and_dates_only():
    from datetime import date

    from execution import module_sleeve_study as m1

    blk = ex.build_m1_block(m1, today=date(2026, 12, 10), state=_m1_state(), rows_loader=_m1_rows)
    assert blk["read_state"] == "collecting" and blk["verdicts"] is None and blk["read"] is None
    sl = {s["strategy_id"]: s for s in blk["progress"]["sleeves"]}
    assert len(sl) == 19 and sl["module/macd_momentum"]["n"] == 3 and sl["module/control_random"]["n"] == 2
    assert sl["module/control_random"]["is_control"] is True and sl["module/aroon_trend"]["n"] == 0
    assert blk["progress"]["read_point"]["reached"] is False
    assert blk["progress"]["control_eta"]["planned_n"] == 120
    assert blk["planned_n"] == 120 and blk["floor_n"] == 60 and blk["hard_stop"] == "2027-11-26"
    assert blk["blinding"]["blinded"] is True and blk["blinding"]["as_of_cutoff"] == "2026-11-27"
    assert not (set(_keys(blk)) & _NO_RESULT_KEYS)  # no mean, difference or p before the freeze
    json.dumps(blk, allow_nan=False)


def test_m1_block_frozen_reads_the_file_only():
    from datetime import date

    from execution import module_sleeve_study as m1

    results = {mod: {"strategy_id": f"module/{mod}", "verdict": "NOT_DETECTED", "verdict_reason": "r",
                     "n": 70, "n_control": 120, "mean_pct": 0.5, "d_pct": 0.2, "p_holm": 0.6}
               for mod in m1.M1_MODULES}
    results["macd_momentum"].update(verdict="PASS", p_holm=0.01)
    rd = {"study": m1.STUDY_ID, "kind": "m1_read", "modules": list(m1.M1_MODULES), "results": results,
          "read_day": "2027-06-01", "passing": ["macd_momentum"], "control": {"n": 120, "mean_pct": 0.3}}

    def never():
        raise AssertionError("a frozen read never reads trades")

    blk = ex.build_m1_block(m1, today=date(2027, 6, 3), state=_m1_state(frozen=True, state="frozen", read=rd),
                            rows_loader=never)
    assert blk["read_state"] == "frozen" and blk["progress"] is None
    v = {x["module"]: x for x in blk["verdicts"]}
    assert len(v) == 18 and v["macd_momentum"]["verdict"] == "PASS" and v["macd_momentum"]["p_holm"] == 0.01
    assert blk["read"]["passing"] == ["macd_momentum"] and blk["read"]["control_n"] == 120
    assert blk["blinding"]["blinded"] is False
    # module rows pick up the verdict
    po = _paper_outcomes()
    po["strategies"].append(_strategy("module/macd_momentum", "module_sleeve", 70))
    out = _build(paper_outcomes=po, m1=blk)
    row = _row(out, "module/macd_momentum")
    assert row["m1_verdict"] == "PASS" and row["status"] == "decided" and row["verdict"] == "PASS"
    assert row["m1_trips"] == 70


def test_m1_block_frozen_unreadable_keeps_progress_and_blinding():
    from datetime import date

    from execution import module_sleeve_study as m1

    blk = ex.build_m1_block(m1, today=date(2026, 12, 10),
                            state=_m1_state(state="frozen_unreadable", detail="JSONDecodeError: x"),
                            rows_loader=_m1_rows)
    assert blk["read_state"] == "frozen_unreadable" and "JSONDecodeError" in blk["read_state_detail"]
    assert blk["progress"] is not None and blk["verdicts"] is None and blk["blinding"]["blinded"] is True


def test_m1_block_data_unavailable_is_never_zero():
    from datetime import date

    from execution import module_sleeve_study as m1

    def boom():
        raise RuntimeError("db locked")

    blk = ex.build_m1_block(m1, today=date(2026, 12, 10), state=_m1_state(), rows_loader=boom)
    assert blk["read_state"] == "data_unavailable" and "db locked" in blk["read_state_detail"]
    assert blk["progress"] is None


def test_m1_source_failure_never_blanks_the_rest():
    payloads = _payloads(m1=None)
    errors = {k: None for k in payloads}
    errors["m1"] = "RuntimeError: boom"
    out = ex.build_experiments(payloads, errors, NOW)
    assert out["m1"]["read_state"] == "data_unavailable" and "boom" in out["m1"]["read_state_detail"]
    assert out["sources"]["m1"] == {"ok": False, "reason": "RuntimeError: boom"}
    assert _row(out, "module/momentum")["n_closed"] == 31 and _row(out, "main_pipeline")


def test_module_rows_carry_m1_trips_before_the_freeze():
    out = _build()
    assert _row(out, "module/momentum")["m1_trips"] == 7
    assert _row(out, "module/control_random")["m1_trips"] == 9
    assert _row(out, "main_pipeline")["m1_trips"] is None


def test_m1_unavailable_cutoff_comes_from_the_study_module():
    from execution import module_sleeve_study as m1

    blk = ex._m1_unavailable("x")
    assert blk["blinding"]["as_of_cutoff"] == m1.BLIND_CUTOFF.isoformat() == "2026-11-27"
