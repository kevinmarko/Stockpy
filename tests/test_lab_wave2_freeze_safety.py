"""Freeze safety for the paper lab's wave-2 reads (L11 to L13; lab_README.md, 2026-12-21).

A failure mode that would freeze a write-once wave-2 read is refused instead (exit
``FREEZE_REFUSED_EXIT``, nothing written; the scheduler retries it), the 200 draw alphas
are kept, L12 takes the freeze argument guard, every gate block records the DSR
single-trial setting, and wave 2's Holm verdicts say whether they are provisional.
Synthetic reports and frames only: no network, no real bars, no real return is read.
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from scripts import lab_backtest as bt
from scripts import lab_guards
from scripts import lab_scheduler as ls
from tests.test_lab_backtest import FakeHarness, env  # noqa: F401  (env is a fixture)

NOW = datetime(2026, 12, 22, 3, 0, tzinfo=timezone.utc)
L12_FILE = "l12_residual_momentum"


_GATE = {"deployable": False, "dsr": 0.5, "sharpe": 0.3, "max_drawdown": -0.2}


def _clean(study: str = "l12") -> dict:
    """A synthetic wave-2 read that passes every pre-freeze check (no real figure)."""
    rep = {
        "study": bt.STUDY_FILES[study],
        "wave": 2,
        "labels": {"treatment": "t", "control": "c"},
        "comparison_start": "2012-01-03",
        "primary_read": {"metric": "raw_d_t", "d_t": {"p_better": 0.5, "mean_annualized": 0.0,
                                                      "end": "2020-12-31"}},
        "universe": {"rebalances": 10, "short_rebalances": 0, "rule": {"size": 500}, "min_size": 500},
        "guard_inputs": {"wave2_lottery": {"status": "measured", "measurable": True, "passes": False,
                                           "e_t_mean_annualized": 0.0, "lottery_p90": 0.01,
                                           "table": {"table_registered": True}}},
        "gate": {"t": dict(_GATE), "c": dict(_GATE)},
    }
    if study == "l11":
        rep["equal_weight_universe"] = dict(rep["universe"])
        rep["stop_rule"] = {"stop": False, "reasons": []}
        rep["sector_map"] = {"n_symbols": 30, "source": "injected"}
    return rep


# ---------------------------------------------------------------------------
# The pre-freeze check
# ---------------------------------------------------------------------------

def test_wave2_studies_are_l11_to_l13():
    assert bt.WAVE2_STUDIES == ("l11", "l12", "l13")


@pytest.mark.parametrize("study", ["l11", "l12", "l13"])
def test_a_clean_read_has_no_problem(study):
    assert bt.wave2_freeze_problems(study, _clean(study)) == []


def _mutate(rep, path, value):
    *keys, last = path
    d = rep
    for k in keys:
        d = d[k]
    if value is KeyError:
        del d[last]
    else:
        d[last] = value
    return rep


@pytest.mark.parametrize("path,value,needle", [
    (("gate", "t"), {"deployable": False, "error": "disk full"}, "the gate of arm t errored (disk full)"),
    (("gate",), KeyError, "no gate verdict"),
    (("gate", "t", "dsr"), float("nan"), "the gate of arm t has no finite dsr"),
    (("gate", "t", "sharpe"), KeyError, "the gate of arm t has no finite sharpe"),
    (("gate", "t", "max_drawdown"), None, "the gate of arm t has no finite max_drawdown"),
    (("gate", "c"), {"deployable": False, "dsr": float("nan"), "sharpe": float("nan"),
                     "max_drawdown": float("nan")}, "no finite dsr, sharpe, max_drawdown"),
    (("gate",), {}, "no gate verdict"),
    (("guard_inputs", "wave2_lottery"), KeyError, "wave2_lottery is missing"),
    (("guard_inputs", "wave2_lottery", "status"), "unavailable", "lottery guard is unavailable, not measured"),
    (("guard_inputs", "wave2_lottery", "table", "table_registered"), False, "not the registered R01 to R200"),
    (("guard_inputs", "wave2_lottery", "table"), KeyError, "not the registered R01 to R200"),
    (("primary_read", "d_t", "p_better"), None, "no finite one-sided p"),
    (("primary_read", "d_t", "p_better"), float("nan"), "no finite one-sided p"),
    (("universe", "short_rebalances"), 2, "universe: 2 rebalances short of 500 at read time (no --release-short"),
    (("universe",), KeyError, "no universe block"),
])
def test_each_failure_mode_is_a_reason(path, value, needle):
    reasons = bt.wave2_freeze_problems("l12", _mutate(_clean(), path, value))
    assert len(reasons) == 1 and needle in reasons[0], reasons


@pytest.mark.parametrize("path,value,needle", [
    (("stop_rule",), {"stop": True, "reasons": ["3 usable years, fewer than 8"]}, "STOP rule triggered at read time"),
    (("stop_rule",), KeyError, "no STOP verdict"),
    (("sector_map", "n_symbols"), 0, "sector map is empty"),
    (("sector_map",), KeyError, "sector map is empty"),
    (("equal_weight_universe", "short_rebalances"), 1, "equal_weight_universe: 1 rebalances short"),
])
def test_l11_failure_modes(path, value, needle):
    reasons = bt.wave2_freeze_problems("l11", _mutate(_clean("l11"), path, value))
    assert len(reasons) == 1 and needle in reasons[0], reasons


def test_a_released_shortfall_is_not_a_reason_up_to_the_released_count():
    # The operator's --release-short carries through (the scheduler passes the coverage's own count).
    rep = _mutate(_mutate(_clean("l11"), ("universe", "short_rebalances"), 2),
                  ("equal_weight_universe", "short_rebalances"), 1)
    assert bt.wave2_freeze_problems("l11", rep, released_short=2) == []
    reasons = bt.wave2_freeze_problems("l11", rep, released_short=1)
    assert len(reasons) == 1 and "more than the 1 the operator released" in reasons[0]
    assert len(bt.wave2_freeze_problems("l11", rep)) == 2          # no release: both refuse
    assert len(bt.wave2_freeze_problems("l11", rep, released_short=0)) == 2


def test_a_wave1_study_is_never_checked(capsys):
    assert bt._refuse_freeze_wave2("l1", {}, True) is None
    assert capsys.readouterr().out == ""


def test_the_refusal_prints_reasons_not_the_read(capsys):
    rep = _mutate(_clean(), ("gate", "t"), {"error": "boom"})
    assert bt._refuse_freeze_wave2("l12", rep, True) == bt.FREEZE_REFUSED_EXIT
    cap = capsys.readouterr()
    out = json.loads(cap.out)
    assert out["freeze_refused"] is True and out["study"] == L12_FILE and "boom" in out["reasons"][0]
    assert "primary_read" not in cap.out and "--freeze refused" in cap.err


# ---------------------------------------------------------------------------
# main(): a refusal writes nothing; a clean read still freezes
# ---------------------------------------------------------------------------

def _l12_argv(env, *extra):  # noqa: F811
    return ["--study", "l12", "--end", "2018-06-30", "--db", str(env["db"]), "--exclude-file",
            str(env["exclude"]), "--output-dir", str(env["out"]), "--json", *extra]


def _frozen(env):  # noqa: F811
    return env["out"] / "lab_studies" / f"{L12_FILE}_backtest.json"


def test_a_clean_l12_read_still_freezes(env, capsys, monkeypatch):  # noqa: F811
    monkeypatch.setattr(bt, "run_l12", lambda *a, **k: _clean())
    code = bt.main(_l12_argv(env, "--freeze"), fetch=env["fetch"], harness_cls=FakeHarness)
    assert code in (0, 2) and _frozen(env).exists()
    rep = json.loads(_frozen(env).read_text())
    assert rep["guards"]["wave"] == "wave2" and rep["guards"]["holm_label"] == "provisional (1 of 3 frozen)"


@pytest.mark.parametrize("path,value", [
    (("gate", "t"), {"deployable": False, "error": "harness crashed"}),
    (("guard_inputs", "wave2_lottery", "status"), "unavailable"),
    (("guard_inputs", "wave2_lottery", "table", "table_registered"), False),
    (("primary_read", "d_t", "p_better"), None),
    (("universe", "short_rebalances"), 3),
])
def test_each_refusal_exits_with_the_refusal_code_and_writes_nothing(env, capsys, monkeypatch,  # noqa: F811
                                                                     path, value):
    monkeypatch.setattr(bt, "run_l12", lambda *a, **k: _mutate(_clean(), path, value))
    code = bt.main(_l12_argv(env, "--freeze"), fetch=env["fetch"], harness_cls=FakeHarness)
    assert code == bt.FREEZE_REFUSED_EXIT and not _frozen(env).exists()
    out = json.loads(capsys.readouterr().out)
    assert out["freeze_refused"] is True and out["reasons"]


def test_a_released_short_universe_freezes_and_a_larger_one_refuses(env, capsys, monkeypatch):  # noqa: F811
    monkeypatch.setattr(bt, "run_l12", lambda *a, **k: _mutate(_clean(), ("universe", "short_rebalances"), 3))
    code = bt.main(_l12_argv(env, "--freeze", "--released-short-rebalances", "2"), fetch=env["fetch"],
                   harness_cls=FakeHarness)
    assert code == bt.FREEZE_REFUSED_EXIT and not _frozen(env).exists()
    capsys.readouterr()
    code = bt.main(_l12_argv(env, "--freeze", "--released-short-rebalances", "3"), fetch=env["fetch"],
                   harness_cls=FakeHarness)
    assert code == 2 and _frozen(env).exists()     # frozen; still exit 2 for the short universe


def test_the_scheduler_passes_the_release_with_the_coverage_short_count(tmp_path):
    out = tmp_path / "out"
    calls = []

    def runner(argv):
        calls.append(list(argv))
        return bt.FREEZE_REFUSED_EXIT

    s = ls.Scheduler(output_dir=out, cache_dir=tmp_path / "cache", now_utc=NOW, runner=runner,
                     candidates_reader=lambda: ["AAA"])
    s.studies_dir.mkdir(parents=True, exist_ok=True)
    s.coverage_path("l12").write_text(json.dumps({"short_rebalances": 4}), encoding="utf-8")
    s.freeze_read("l12", NOW.date(), None)
    assert "--released-short-rebalances" not in calls[-1]               # not released: nothing passed
    ls.release_short(out, "l12", NOW)
    s.freeze_read("l12", NOW.date(), None)
    i = calls[-1].index("--released-short-rebalances")
    assert calls[-1][i + 1] == "4"
    s.coverage_path("l12").unlink()                                      # no coverage record: fail closed
    s.freeze_read("l12", NOW.date(), None)
    assert "--released-short-rebalances" not in calls[-1]
    ls.release_short(out, "l5", NOW)                                     # wave 1 never gets the flag
    s.coverage_path("l5").write_text(json.dumps({"short_rebalances": 4}), encoding="utf-8")
    s.freeze_read("l5", NOW.date(), None)
    assert "--released-short-rebalances" not in calls[-1]


def test_without_freeze_the_check_never_runs(env, capsys, monkeypatch):  # noqa: F811
    monkeypatch.setattr(bt, "run_l12", lambda *a, **k: _mutate(_clean(), ("gate", "t"), {"error": "x"}))
    code = bt.main(_l12_argv(env), fetch=env["fetch"], harness_cls=FakeHarness)
    assert code == 2 and "freeze_refused" not in capsys.readouterr().out and not _frozen(env).exists()


def test_l12_freeze_argument_guard(env, capsys, monkeypatch):  # noqa: F811
    def never(*a, **k):
        raise AssertionError("refused before any read")

    monkeypatch.setattr(bt, "run_l12", never)
    assert bt.main(_l12_argv(env, "--freeze", "--no-gate"), fetch=env["fetch"]) == 1
    assert bt.main(_l12_argv(env, "--freeze", "--start", "2015-01-01"), fetch=env["fetch"]) == 1
    assert "registered data start 2005-01-01" in capsys.readouterr().err
    assert not _frozen(env).exists()


def test_l11_read_time_stop_refuses_the_freeze(env, capsys):  # noqa: F811
    from tests.test_lab_backtest_coverage_studies import FakeIssuanceFacts, _groups, _sectors

    argv = ["--study", "l11", "--end", "2018-06-30", "--db", str(env["db"]), "--exclude-file",
            str(env["exclude"]), "--output-dir", str(env["out"]), "--freeze", "--json"]
    # The real STOP rule: the fake bars' six years stop it, as a changed input would at read time.
    code = bt.main(argv, fetch=env["fetch"], harness_cls=FakeHarness, sector_of=_sectors(),
                   peer_groups_fn=_groups, value_facts_fetch=FakeIssuanceFacts())
    assert code == bt.FREEZE_REFUSED_EXIT
    assert not (env["out"] / "lab_studies" / "l11_net_issuance_backtest.json").exists()
    out = json.loads(capsys.readouterr().out)
    assert any("STOP rule triggered at read time" in r for r in out["reasons"])


def test_l11_empty_sector_map_refuses_the_freeze(env, capsys):  # noqa: F811
    from tests.test_lab_backtest_coverage_studies import FakeIssuanceFacts, _groups

    argv = ["--study", "l11", "--end", "2018-06-30", "--db", str(env["db"]), "--exclude-file",
            str(env["exclude"]), "--output-dir", str(env["out"]), "--freeze", "--json"]
    code = bt.main(argv, fetch=env["fetch"], harness_cls=FakeHarness, sector_of={},
                   peer_groups_fn=_groups, value_facts_fetch=FakeIssuanceFacts())
    assert code == bt.FREEZE_REFUSED_EXIT
    out = json.loads(capsys.readouterr().out)
    assert any("sector map is empty" in r for r in out["reasons"])


def test_sector_map_record_hashes_the_csv_or_says_injected(tmp_path, monkeypatch):
    # The default path is the file data/sneqr_quality_facts.py::load_ticker_sectors reads.
    assert bt.SECTOR_CSV.parts[-3:] == ("forecasting", "data", "ticker_sectors.csv")
    rec = bt.sector_map_record({"A": "Tech"}, injected=True)
    assert rec == {"n_symbols": 1, "source": "injected"}
    csv = tmp_path / "ticker_sectors.csv"
    csv.write_text("symbol,sector\nA,Tech\n", encoding="utf-8")
    monkeypatch.setattr(bt, "SECTOR_CSV", csv)
    import hashlib

    rec = bt.sector_map_record({"A": "Tech"}, injected=False)
    assert rec["sha256"] == hashlib.sha256(csv.read_bytes()).hexdigest() and rec["n_symbols"] == 1
    monkeypatch.setattr(bt, "SECTOR_CSV", tmp_path / "missing.csv")
    rec = bt.sector_map_record({}, injected=False)
    assert rec["sha256"] is None and rec["sha256_reason"].startswith("unreadable") and rec["n_symbols"] == 0


# ---------------------------------------------------------------------------
# Item 4: the draw alphas are kept; item 6: the DSR setting is recorded
# ---------------------------------------------------------------------------

def test_a_measured_block_keeps_every_alpha_spec_and_turnover(monkeypatch):
    from validation import lab_books, lab_lottery

    class NoCost:
        def calculate_cost(self, *a, **k):
            return {"total_bps": 0.0}

    cal = pd.bdate_range("2020-01-01", periods=300)
    rng = np.random.default_rng(1)
    close = pd.DataFrame({"A": 100 * np.exp(np.cumsum(rng.normal(0, 0.01, 300))),
                          "B": 100 * np.exp(np.cumsum(rng.normal(0, 0.01, 300)))}, index=cal)
    ctrl = lab_books.simulate_book("ew", close, {cal[1]: {"A": 0.5, "B": 0.5}}, NoCost())
    table = lab_lottery.draw_wave2_strategies()
    books = {s.id: lab_books.simulate_book(s.id, close, {cal[1]: {"A": 1.0}, cal[100]: {"B": 1.0}}, NoCost())
             for s in table}
    block = bt.wave2_lottery_block(0.05, books, ctrl, cal[1])
    assert block["status"] == "measured" and set(block["alphas"]) == {s.id for s in table}
    assert all(math.isfinite(v) for v in block["alphas"].values())
    assert block["strategies"]["R200"] == table[-1].as_dict()
    assert all(v is not None and v > 0 for v in block["turnover"].values())
    assert block["table"]["table_registered"] is True
    json.dumps(bt._jsonable(block), allow_nan=False)


def test_every_gate_block_records_the_dsr_single_trial_setting(env, monkeypatch):  # noqa: F811
    from settings import settings
    from validation import lab_books

    class NoCost:
        def calculate_cost(self, *a, **k):
            return {"total_bps": 0.0}

    cal = pd.bdate_range("2020-01-01", periods=300)
    close = pd.DataFrame({"A": 100 * np.exp(np.linspace(0, 0.3, 300))}, index=cal)
    book = lab_books.simulate_book("x", close, {cal[1]: {"A": 1.0}}, NoCost())
    for value in (True, False):
        monkeypatch.setattr(settings, "VALIDATION_DSR_SINGLE_TRIAL_CORRECTION_ENABLED", value)
        rep = bt.gate_book(book, None, "l12", env["tmp"] / "rep", harness_cls=FakeHarness, cost_model=NoCost())
        assert rep["dsr_single_trial_correction_enabled"] is value

    class Boom:
        def __init__(self, **k):
            raise RuntimeError("harness down")

    rep = bt.gate_book(book, None, "l12", env["tmp"] / "rep", harness_cls=Boom, cost_model=NoCost())
    assert rep["error"] == "harness down" and rep["dsr_single_trial_correction_enabled"] is False


# ---------------------------------------------------------------------------
# Item 3: Holm provisional / final for wave 2
# ---------------------------------------------------------------------------

def _freeze_p(out, name, p):
    path = lab_guards.frozen_path(out, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"primary_read": {"d_t": {"p_better": p}}}), encoding="utf-8")


def test_holm_is_provisional_until_all_three_wave2_reads_are_frozen(tmp_path):
    out = tmp_path / "out"
    _freeze_p(out, "l11_net_issuance", 0.02)
    g = lab_guards.guard_report(out, family="wave2")
    assert g["wave"] == "wave2" and g["n_read"] == 1 and g["holm_final"] is False
    grp = g["groups"]["l11_net_issuance"]
    # Alone (siblings at p = 1), 0.02 is above alpha / 3: a fail, but only a provisional one.
    assert grp["holm"]["passes"] is False and grp["holm_label"] == "provisional (1 of 3 frozen)"
    assert "provisional (1 of 3 frozen)" in "\n".join(lab_guards.guard_lines(g))
    assert "Holm fail [provisional (1 of 3 frozen)]" in ls.guard_summary(grp)
    _freeze_p(out, "l12_residual_momentum", 0.001)
    _freeze_p(out, "l13_announcement_return", 0.01)
    g = lab_guards.guard_report(out, family="wave2")
    grp = g["groups"]["l11_net_issuance"]
    # Once all three froze the same p passes (Holm's step-down relaxes its threshold): final.
    assert g["holm_final"] is True and grp["holm_label"] == "final" and grp["holm"]["passes"] is True
    assert ls.guard_summary(grp).startswith("Holm pass, lottery")
    assert "provisional" not in "\n".join(lab_guards.guard_lines(g))


def test_wave1_text_is_unchanged_and_the_default_family_is_wave1(tmp_path):
    g = lab_guards.guard_report(tmp_path)
    assert g["wave"] == "wave1" and g["holm_final"] is False
    assert "provisional" not in "\n".join(lab_guards.guard_lines(g))
    assert "provisional" not in ls.guard_summary(g["groups"]["l1_momentum"])
    with pytest.raises(ValueError):
        lab_guards.guard_report(tmp_path, family="wave9")
    with pytest.raises(ValueError):
        lab_guards.guard_report(tmp_path, current=("l1_momentum", {}), family="wave2")


def test_lab_guards_cli_family_wave2(tmp_path, capsys):
    _freeze_p(tmp_path, "l12_residual_momentum", 0.3)
    assert lab_guards.main(["--output-dir", str(tmp_path), "--json", "--family", "wave2"]) == 0
    g = json.loads(capsys.readouterr().out)
    assert g["wave"] == "wave2" and g["m"] == 3 and g["holm_label"] == "provisional (1 of 3 frozen)"
    assert lab_guards.main(["--output-dir", str(tmp_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["wave"] == "wave1"


def test_the_scheduler_writes_one_family_final_line_and_push(tmp_path):
    out = tmp_path / "out"
    pushes = []
    s = ls.Scheduler(output_dir=out, cache_dir=tmp_path / "cache", now_utc=NOW,
                     notifier=lambda t, m, p: pushes.append((t, m)))
    _freeze_p(out, "l11_net_issuance", 0.3)
    _freeze_p(out, "l12_residual_momentum", 0.3)
    s.maybe_family_final("wave2")
    assert not (out / "lab_studies" / ls.LOG_FILE).exists() and pushes == []
    _freeze_p(out, "l13_announcement_return", 0.3)
    s.maybe_family_final("wave2")
    s.maybe_family_final("wave2")
    lines = [json.loads(x) for x in (out / "lab_studies" / ls.LOG_FILE).read_text().splitlines()]
    assert [x["trigger"] for x in lines] == ["wave2 Holm family final"]
    assert lines[0]["wave2_guards"]["holm_final"] is True and lines[0]["guards"]["wave"] == "wave1"
    assert len(pushes) == 1 and pushes[0][0] == "Lab WAVE2: guards" and "final" in pushes[0][1]
    assert "provisional" not in pushes[0][1]


def test_the_scheduler_logs_a_wave2_refusal_with_its_reasons(tmp_path):
    out = tmp_path / "out"
    s = ls.Scheduler(output_dir=out, cache_dir=tmp_path / "cache", now_utc=NOW)
    s.log_freeze_refused("l12", {"freeze_refused": True, "reasons": ["the gate of arm raw errored (x)"]})
    line = json.loads((out / "lab_studies" / ls.LOG_FILE).read_text().splitlines()[0])
    assert line["trigger"] == f"{L12_FILE} freeze refused" and line["reasons"] == ["the gate of arm raw errored (x)"]
    assert line["fetch"] == {}
    ev = s.events[-1]
    assert ev.kind == "error" and "wave-2 pre-freeze check failed" in ev.detail and "retried next pass" in ev.detail
