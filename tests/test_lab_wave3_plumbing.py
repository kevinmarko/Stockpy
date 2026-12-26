"""Wave 3's shared plumbing (L14 to L16; lab_README.md, note "wave 3 registered", 2026-12-21).

The guard, scheduler and pre-freeze code treat wave 3 like wave 2: its own Holm family
(m = 3), the same registered 200-draw lottery under ``guard_inputs.wave2_lottery``, its own
guards-log key and family-final line, and a refused freeze for a broken read, a triggered
STOP or an unmeasurable registered window. The mutation tests drop wave 3 from
``OWN_LOTTERY_FAMILIES`` and show the behaviour goes with it. The runners, loaders and the
permanent STOP are in ``test_lab_wave3_runners.py``. Synthetic reports only: no network, no
real read.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pytest

from scripts import lab_backtest as bt
from scripts import lab_guards as lg
from scripts import lab_scheduler as ls
from tests.test_lab_backtest import FakeHarness, env  # noqa: F401  (env is a fixture)
from tests.test_lab_scheduler import FakeRunner, _flag

NOW = datetime(2026, 12, 23, 3, 0, tzinfo=timezone.utc)
WAVE3 = {"l14": "l14_residual_reversal", "l15": "l15_earnings_cycle", "l16": "l16_dividend_month"}
WAVE2 = ("l11_net_issuance", "l12_residual_momentum", "l13_announcement_return")
_GATE = {"deployable": False, "dsr": 0.5, "sharpe": 0.3, "max_drawdown": -0.2}


@pytest.fixture()
def without_wave3(monkeypatch):
    """The mutation: wave 3 left out of the one tuple that names these families."""
    monkeypatch.setattr(lg, "OWN_LOTTERY_FAMILIES", ("wave2",))


def _clean(study="l14") -> dict:
    """A synthetic wave-3 read that passes every pre-freeze check (no real figure)."""
    rep = {
        "study": WAVE3[study],
        "labels": {"treatment": "t", "control": "c"},
        "comparison_start": "2008-01-04",
        "stop": {"triggered": False, "reasons": [], "window_start": "2008-01-01"},
        "primary_read": {"metric": "raw_d_t", "d_t": {"p_better": 0.5, "mean_annualized": 0.0, "end": "2020-12-31"}},
        "universe": {"rebalances": 10, "short_rebalances": 0, "rule": {"size": 500}, "min_size": 500},
        "guard_inputs": {"wave2_lottery": {"status": "measured", "measurable": True, "passes": False,
                                           "e_t_mean_annualized": 0.0, "lottery_p90": 0.01, "n_measured": 200,
                                           "table": {"table_registered": True}}},
        "gate": {"t": dict(_GATE), "c": dict(_GATE)},
    }
    if study == "l14":
        rep["sector_map"] = {"n_symbols": 30, "source": "injected"}
    return rep


def _freeze_p(out, name, p):
    path = lg.frozen_path(out, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"primary_read": {"d_t": {"p_better": p}}}), encoding="utf-8")


def _log(out):
    path = Path(out) / "lab_studies" / ls.LOG_FILE
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def _sched(tmp_path, pushes=None, **kw):
    kw.setdefault("now_utc", NOW)
    return ls.Scheduler(output_dir=tmp_path / "out", cache_dir=tmp_path / "cache",
                        notifier=(lambda t, m, p: pushes.append((t, m))) if pushes is not None else None,
                        candidates_reader=lambda: ["AAA", "BBB"], sleeve_stage=lambda s: [], **kw)


# ---------------------------------------------------------------------------
# lab_guards
# ---------------------------------------------------------------------------

def test_the_families_are_fixed_and_disjoint():
    assert lg.WAVE3_GROUP_FILES == tuple(WAVE3.values()) and lg.WAVE2_GROUP_FILES == WAVE2
    assert lg.FAMILIES == {"wave1": lg.GUARD_GROUP_FILES, "wave2": WAVE2, "wave3": tuple(WAVE3.values()),
                           "wave4": ("l17_low_turnover_reversal",),
                           "wave5": ("l18_cash_profitability", "l19_volume_trend", "l20_profitable_low_issuance")}
    names = [n for fam in lg.FAMILIES.values() for n in fam]
    assert len(names) == len(set(names)) == 8 + 3 + 3 + 1 + 3
    assert lg.OWN_LOTTERY_FAMILIES == ("wave2", "wave3", "wave4", "wave5")
    for name in WAVE3.values():
        assert lg.family_of(name) == "wave3" and lg.carries_own_lottery(name)
        assert (Path(__file__).resolve().parent.parent / "docs" / "experiments" / f"{name}.md").exists()
    assert not lg.carries_own_lottery("l1_momentum") and not lg.carries_own_lottery(lg.LOTTERY_FILE)
    assert not lg.carries_own_lottery(None)


def test_the_bounds_line_covers_three_families():
    assert lg.BOUNDS_LINE == ("false-adoption bound: within a family <= 5% (Holm, alpha 0.05); across the three "
                              "families (L1 to L8, L11 to L13 and L14 to L16) <= 15% (union bound)")
    # A read frozen before this keeps printing the bound stored in it.
    g = {**lg.guard_report(Path("/nonexistent"), family="wave2"), "bounds": "the stored 10% line"}
    text = "\n".join(lg.guard_lines(g))
    assert "the stored 10% line" in text and "15%" not in text
    # Wave 5 states its own, over five families.
    assert lg.FAMILY_BOUNDS["wave5"] == (
        "false-adoption bound: within the family <= 5% (Holm, alpha 0.05); across the five families (L1 to L8, "
        "L11 to L13, L14 to L16, L17 and L18 to L20) <= 21.7% (union bound). Neither covers the screen of 206 "
        "published signals these three came from")


def _wave3_lottery_row(tmp_path):
    rep = _clean("l15")
    rep["primary_read"]["d_t"]["p_better"] = 0.01
    rep["guard_inputs"]["wave2_lottery"].update(e_t_mean_annualized=0.06, lottery_p90=0.03, percentile_rank=0.97)
    g = lg.guard_report(tmp_path, current=(WAVE3["l15"], rep))
    return g, g["groups"][WAVE3["l15"]]


def test_a_wave3_read_is_judged_in_its_own_family_of_three_on_the_wave2_lottery_key(tmp_path):
    for name in WAVE2:                                      # wave 2's reads never enter wave 3's Holm
        _freeze_p(tmp_path, name, 0.0001)
    g, row = _wave3_lottery_row(tmp_path)
    assert g["wave"] == "wave3" and g["m"] == 3 and g["family"] == list(WAVE3.values()) and g["n_read"] == 1
    assert g["thresholds"] == pytest.approx([0.05 / 3, 0.05 / 2, 0.05])
    assert row["holm"]["passes"] and row["lottery"]["passes"] and row["both_pass"]
    assert row["lottery"]["metric"] == "alpha_vs_equal_weight" and row["holm_label"] == "provisional (1 of 3 frozen)"
    assert g["lottery_read"] == "200 seeded random strategies, carried in each read"
    line = [x for x in lg.guard_lines(g) if x.strip().startswith(WAVE3["l15"])][0]
    assert "[measured, provisional (1 of 3 frozen)]" in line and "alpha 6.00% vs 90th pct 3.00%" in line
    assert "Holm pass [provisional (1 of 3 frozen)], lottery pass" in ls.guard_summary(row)


def test_mutation_without_wave3_in_the_tuple_the_guard_labels_and_lottery_are_lost(tmp_path, without_wave3):
    g, row = _wave3_lottery_row(tmp_path)
    assert row["lottery"]["measurable"] is False and row["both_pass"] is False
    assert "provisional" not in "\n".join(lg.guard_lines(g)) and "provisional" not in ls.guard_summary(row)


def test_wave3_holm_turns_final_and_each_family_ignores_the_others(tmp_path):
    for name in WAVE3.values():
        _freeze_p(tmp_path, name, 0.01)
    g = lg.guard_report(tmp_path, family="wave3")
    assert g["holm_final"] is True and all(r["holm_label"] == "final" for r in g["groups"].values())
    assert "provisional" not in ls.guard_summary(g["groups"][WAVE3["l14"]])
    assert lg.guard_report(tmp_path, family="wave2")["n_read"] == 0
    assert lg.guard_report(tmp_path)["n_read"] == 0 and lg.guard_report(tmp_path)["m"] == 8
    with pytest.raises(ValueError):
        lg.guard_report(tmp_path, current=(WAVE3["l14"], {}), family="wave2")


def test_the_cli_prints_wave3(tmp_path, capsys):
    _freeze_p(tmp_path, WAVE3["l16"], 0.3)
    assert lg.main(["--output-dir", str(tmp_path), "--json", "--family", "wave3"]) == 0
    g = json.loads(capsys.readouterr().out)
    assert g["wave"] == "wave3" and g["m"] == 3 and g["holm_label"] == "provisional (1 of 3 frozen)"


# ---------------------------------------------------------------------------
# lab_scheduler
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("family,names,label,title", [
    ("wave2", WAVE2, "wave 2", "Lab WAVE2: guards"),
    ("wave3", tuple(WAVE3.values()), "wave 3", "Lab WAVE3: guards"),
])
def test_each_family_gets_one_final_line_with_its_own_key(tmp_path, family, names, label, title):
    pushes = []
    s = _sched(tmp_path, pushes)
    for name in names[:2]:
        _freeze_p(tmp_path / "out", name, 0.3)
    s.maybe_family_final(family)
    assert _log(tmp_path / "out") == [] and pushes == []
    _freeze_p(tmp_path / "out", names[2], 0.3)
    s.maybe_family_final(family)
    s.maybe_family_final(family)
    lines = _log(tmp_path / "out")
    assert [x["trigger"] for x in lines] == [f"{family} Holm family final"]
    assert set(lines[0]) == {"at", "trigger", "guards", f"{family}_guards"}
    assert lines[0]["guards"]["wave"] == "wave1" and lines[0][f"{family}_guards"]["wave"] == family
    assert len(pushes) == 1 and pushes[0][0] == title
    assert pushes[0][1].startswith(f"{label}'s Holm family is final (all three reads frozen): {names[0]}: Holm fail")


def test_wave2s_family_final_already_logged_does_not_stop_wave3s(tmp_path):
    out = tmp_path / "out"
    for name in (*WAVE2, *WAVE3.values()):
        _freeze_p(out, name, 0.3)
    (out / "lab_studies" / ls.LOG_FILE).write_text(json.dumps({"trigger": "wave2 Holm family final"}) + "\n")
    s = _sched(tmp_path)
    for family in lg.OWN_LOTTERY_FAMILIES:
        s.maybe_family_final(family)
    assert [x["trigger"] for x in _log(out)] == ["wave2 Holm family final", "wave3 Holm family final"]


@pytest.mark.parametrize("broken", ["wave2", "wave3"])
def test_one_family_failing_never_stops_the_other(tmp_path, monkeypatch, broken):
    other = {"wave2": "wave3", "wave3": "wave2"}[broken]
    out = tmp_path / "out"
    for name in (*WAVE2, *WAVE3.values()):
        _freeze_p(out, name, 0.3)
    real = lg.guard_report

    def report(output_dir, current=None, family=None):
        if family == broken:
            raise RuntimeError("broken family")
        return real(output_dir, current=current, family=family)

    monkeypatch.setattr(lg, "guard_report", report)
    monkeypatch.setattr(ls, "GROUP_ORDER", ())
    s = _sched(tmp_path, runner=lambda argv: 1)
    s.run_pass()
    assert [x["trigger"] for x in _log(out)] == [f"{other} Holm family final"]
    assert [(e.study, e.kind) for e in s.events if e.study in ("wave2", "wave3")] == \
        [(f, "error" if f == broken else "guards") for f in ("wave2", "wave3")]


def test_an_unreadable_wave3_read_holds_only_wave3s_final_line(tmp_path):
    out = tmp_path / "out"
    for name in (*WAVE2, *WAVE3.values()):
        _freeze_p(out, name, 0.3)
    lg.frozen_path(out, WAVE3["l15"]).write_text("{not json", encoding="utf-8")
    s = _sched(tmp_path)
    for family in lg.OWN_LOTTERY_FAMILIES:
        s.maybe_family_final(family)
    assert [x["trigger"] for x in _log(out)] == ["wave2 Holm family final"]


def _pass_without_l9(tmp_path):
    out = tmp_path / "out"
    runner = FakeRunner(out)
    runner.fail = {"l9"}                                    # L9's coverage never freezes
    s = _sched(tmp_path, runner=runner)
    s.run_pass()
    return out, runner, s


def test_a_pass_freezes_wave3_without_l9_and_logs_its_own_guards(tmp_path):
    out, runner, s = _pass_without_l9(tmp_path)
    log = _log(out)
    for study, name in WAVE3.items():
        assert lg.frozen_path(out, name).exists() and (out / "lab_studies" / f"{name}_note.md").exists()
        assert not lg.lottery_window_path(out, name).exists()
        read = [c for c in runner.calls if _flag(c, "--study") == study and "--freeze" in c]
        assert len(read) == 1 and "--guard-window-start" not in read[0]
        mine = [x for x in log if x["trigger"].startswith(name)]
        assert [x["trigger"] for x in mine] == [f"{name} frozen", f"{name} lottery window"]
        assert mine[1]["wave3_guards"]["wave"] == "wave3" and name in mine[1]["wave3_guards"]["groups"]
        assert "wave2_guards" not in mine[1] and mine[1]["guards"]["wave"] == "wave1"
    for name in WAVE2:                                      # wave 2's lines keep their one key
        line = [x for x in log if x["trigger"] == f"{name} lottery window"][0]
        assert line["wave2_guards"]["wave"] == "wave2" and "wave3_guards" not in line
    assert [x["trigger"] for x in log][-3:] == ["wave2 Holm family final", "wave3 Holm family final",
                                               "wave5 Holm family final"]
    assert not any(_flag(c, "--lottery-window-for") in WAVE3.values() for c in runner.calls)
    assert "l1_momentum frozen" not in [x["trigger"] for x in log]          # wave 1 still waits for L9


def test_mutation_without_wave3_in_the_tuple_the_reads_wait_for_l9(tmp_path, without_wave3):
    out, _, s = _pass_without_l9(tmp_path)
    assert not any(lg.frozen_path(out, name).exists() for name in WAVE3.values())
    assert all(lg.frozen_path(out, name).exists() for name in WAVE2)
    assert [x["trigger"] for x in _log(out)][-1] == "wave2 Holm family final"


def _released_argv(tmp_path):
    calls = []
    s = _sched(tmp_path, runner=lambda argv: calls.append(list(argv)) or bt.FREEZE_REFUSED_EXIT)
    s.studies_dir.mkdir(parents=True, exist_ok=True)
    s.coverage_path("l16").write_text(json.dumps({"short_rebalances": 4}), encoding="utf-8")
    s.freeze_read("l16", NOW.date(), None)
    ls.release_short(tmp_path / "out", "l16", NOW)
    s.freeze_read("l16", NOW.date(), None)
    return calls


def test_release_short_carries_into_a_wave3_read(tmp_path):
    before, after = _released_argv(tmp_path)
    assert "--released-short-rebalances" not in before
    assert _flag(after, "--released-short-rebalances") == "4"


def test_mutation_without_wave3_in_the_tuple_the_release_is_dropped(tmp_path, without_wave3):
    assert "--released-short-rebalances" not in _released_argv(tmp_path)[1]


@pytest.mark.parametrize("study,text", [("l12", "a wave-2 pre-freeze check failed (why)"),
                                        ("l15", "a wave-3 pre-freeze check failed (why)")])
def test_a_refusal_event_names_the_right_wave(tmp_path, study, text):
    s = _sched(tmp_path)
    s.log_freeze_refused(study, {"freeze_refused": True, "reasons": ["why"]})
    assert s.events[-1].detail == f"freeze refused: {text}; nothing frozen, retried next pass"
    assert _log(tmp_path / "out")[0]["trigger"] == f"{bt.STUDY_FILES[study]} freeze refused"


# ---------------------------------------------------------------------------
# lab_backtest: the pre-freeze check
# ---------------------------------------------------------------------------

def test_the_check_covers_waves_2_and_3_only():
    assert sorted(s for s in bt.STUDIES if bt.takes_prefreeze_check(s)) == ["l11", "l12", "l13", "l14", "l15", "l16", "l17", "l18", "l19", "l20"]
    assert bt.WAVE2_STUDIES == ("l11", "l12", "l13")


@pytest.mark.parametrize("study", list(WAVE3))
def test_a_clean_wave3_read_has_no_problem(study):
    assert bt.wave2_freeze_problems(study, _clean(study)) == []
    rep = _clean(study)
    rep["stop"]["triggered"] = np.bool_(False)              # numpy's bool is a bool here
    assert bt.wave2_freeze_problems(study, rep) == []


STOP_CASES = [
    ({"triggered": True, "reasons": ["8 full years, fewer than 10"]}, "STOP rule triggered at read time (8 full years"),
    ({"triggered": True, "reasons": []}, "STOP rule triggered at read time (no reason recorded)"),
    ({"triggered": np.bool_(True)}, "STOP rule triggered"),
    ({"triggered": None}, "no STOP verdict"),
    ({"triggered": "false"}, "no STOP verdict"),
    ({"triggered": 0}, "no STOP verdict"),
    ({"window_start": None}, "registered window is not measurable at read time"),
    ({"window_start": "soon"}, "registered window is not measurable"),
    ({"window_start": float("nan")}, "registered window is not measurable"),
    ({"window_start": "2009-01-01"}, "comparison starts 2008-01-04, before its registered window (2009-01-01)"),
]


@pytest.mark.parametrize("study", list(WAVE3))
@pytest.mark.parametrize("change,needle", STOP_CASES)
def test_a_stop_or_an_unmeasurable_window_refuses(study, change, needle):
    rep = _clean(study)
    rep["stop"].update(change)
    reasons = bt.wave2_freeze_problems(study, rep)
    assert len(reasons) == 1 and needle in reasons[0] and reasons[0].startswith(study.upper()), reasons


@pytest.mark.parametrize("study", list(WAVE3))
def test_a_missing_stop_block_window_key_or_comparison_start_refuses(study):
    rep = _clean(study)
    del rep["stop"]
    assert ["no STOP verdict" in r for r in bt.wave2_freeze_problems(study, rep)] == [True]
    # Other studies' shapes are not wave 3's convention and never pass for it.
    rep["stop_rule"] = {"stop": False, "reasons": []}
    rep["window_recomputed"] = {"study_start": "2008-01-01"}
    assert len(bt.wave2_freeze_problems(study, rep)) == 1
    rep["stop"] = {"stop": False, "reasons": []}
    assert len(bt.wave2_freeze_problems(study, rep)) == 1
    rep["stop"] = {"triggered": False, "reasons": []}
    assert ["not measurable" in r for r in bt.wave2_freeze_problems(study, rep)] == [True]
    rep = _clean(study)
    rep["comparison_start"] = None
    assert ["no comparison start" in r for r in bt.wave2_freeze_problems(study, rep)] == [True]


def test_wave2_reads_are_not_asked_for_wave3s_stop_block():
    from tests.test_lab_wave2_freeze_safety import _clean as clean2

    for study in ("l11", "l12", "l13"):
        assert "stop" not in clean2(study) and bt.wave2_freeze_problems(study, clean2(study)) == []


def test_l14_needs_its_sector_map_and_l15_l16_do_not():
    for bad in (None, {"n_symbols": 0}):
        rep = _clean("l14")
        rep["sector_map"] = bad
        assert ["sector map is empty" in r for r in bt.wave2_freeze_problems("l14", rep)] == [True]
    assert "sector_map" not in _clean("l15") and bt.wave2_freeze_problems("l15", _clean("l15")) == []


@pytest.mark.parametrize("path,value,needle", [
    (("gate", "t"), {"error": "disk full"}, "errored (disk full)"),
    (("guard_inputs", "wave2_lottery", "status"), "unavailable", "not measured"),
    (("guard_inputs", "wave2_lottery", "table", "table_registered"), False, "not the registered R01 to R200"),
    (("primary_read", "d_t", "p_better"), None, "no finite one-sided p"),
    (("universe", "short_rebalances"), 2, "2 rebalances short of 500"),
])
def test_the_wave2_checks_apply_to_wave3(path, value, needle):
    rep = _clean("l16")
    d = rep
    for k in path[:-1]:
        d = d[k]
    d[path[-1]] = value
    reasons = bt.wave2_freeze_problems("l16", rep)
    assert len(reasons) == 1 and needle in reasons[0], reasons


def test_the_refusal_record_names_its_wave(capsys):
    rep = _clean("l15")
    rep["stop"]["triggered"] = True
    assert bt._refuse_freeze_wave2("l15", rep, True) == bt.FREEZE_REFUSED_EXIT
    assert json.loads(capsys.readouterr().out)["reason"] == "a wave-3 pre-freeze check failed"
    assert bt._refuse_freeze_wave2("l12", {}, True) == bt.FREEZE_REFUSED_EXIT
    assert json.loads(capsys.readouterr().out)["reason"] == "a wave-2 pre-freeze check failed"
    assert bt._refuse_freeze_wave2("l1", {}, True) is None


def test_mutation_without_wave3_in_the_tuple_a_stopped_read_would_freeze(without_wave3):
    rep = _clean("l15")
    rep["stop"]["triggered"] = True
    assert bt._refuse_freeze_wave2("l15", rep, True) is None and not bt.takes_prefreeze_check("l15")


# -- main() with run_l15 replaced by a canned report --------------------------------------------------

def _main(env, monkeypatch, rep, *extra):  # noqa: F811
    monkeypatch.setattr(bt, "run_l15", lambda *a, **k: rep)
    monkeypatch.setattr(bt, "wave3_input_problems", lambda *a, **k: [])  # its rows are canned too
    path = lg.coverage_path(env["out"], WAVE3["l15"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"report": {"stop": {"triggered": False, "window_start": "2008-01-01"},
                                           "data": {"end": "2018-06-30"}}}))
    argv = ["--study", "l15", "--end", "2018-06-30", "--db", str(env["db"]), "--exclude-file", str(env["exclude"]),
            "--output-dir", str(env["out"]), "--json", "--freeze", *extra]
    code = bt.main(argv, fetch=env["fetch"], harness_cls=FakeHarness, events_fetch=lambda s: [])
    return code, lg.frozen_path(env["out"], WAVE3["l15"])


def test_main_freezes_a_clean_wave3_read_with_its_family_guards(env, monkeypatch):  # noqa: F811
    code, path = _main(env, monkeypatch, _clean("l15"))
    assert code in (0, 2) and path.exists()
    guards = json.loads(path.read_text())["guards"]
    assert guards["wave"] == "wave3" and guards["bounds"] == lg.BOUNDS_LINE
    assert guards["holm_label"] == "provisional (1 of 3 frozen)"


def test_main_refuses_a_stopped_wave3_read_and_writes_nothing(env, monkeypatch, capsys):  # noqa: F811
    rep = _clean("l15")
    rep["stop"].update(triggered=True, reasons=["7 years, fewer than 10"], window_start=None)
    code, path = _main(env, monkeypatch, rep)
    assert code == bt.FREEZE_REFUSED_EXIT and not path.exists()
    out = json.loads(capsys.readouterr().out)
    assert out["freeze_refused"] is True and len(out["reasons"]) == 2 and "primary_read" not in out


def test_main_applies_the_freeze_argument_guard_to_wave3(env, monkeypatch, capsys):  # noqa: F811
    for extra, text in ((("--no-gate",), "must be gated"), (("--start", "2015-01-01"), "registered data start")):
        code, path = _main(env, monkeypatch, _clean("l15"), *extra)
        assert code == 1 and not path.exists() and text in capsys.readouterr().err
