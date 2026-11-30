"""Tests for scripts/lab_scheduler.py, the paper lab's nightly read scheduler.

Most tests drive it with a fake ``lab_backtest`` runner that records each
argv and writes what the real one would; one test runs the real runner on the
fake bars of tests/test_lab_backtest.py. No network, no database writes.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from scripts import lab_guards
from scripts import lab_scheduler as ls

NOW = datetime(2026, 12, 1, 2, 30, tzinfo=timezone.utc)  # 2026-11-30 21:30 ET, a Monday
END = "2026-11-27"
L9_START = "2006-01-05"


def _flag(argv, name):
    return argv[argv.index(name) + 1] if name in argv else None


class FakeRunner:
    """Stands in for ``lab_backtest.main``: prints JSON and, on --freeze,
    writes the frozen file as the real script would."""

    def __init__(self, out: Path, *, short=0, fail=(), control="equal_weight", guard_inputs=True):
        self.out = Path(out)
        self.calls = []
        self.short = short
        self.fail = set(fail)
        self.control = control
        self.guard_inputs = guard_inputs

    def __call__(self, argv):
        argv = list(argv)
        self.calls.append(argv)
        study = _flag(argv, "--study")
        end = _flag(argv, "--end")
        if study in self.fail:
            print("boom")
            return 1
        if "--coverage-only" in argv:
            rep = {"study": ls.file_name(study), "coverage_only": True,
                   "universe": {"short_rebalances": self.short}}
            if study == "l9":
                rep["common_start"] = L9_START
            print(json.dumps(rep))
            return 2 if self.short else 0
        group = _flag(argv, "--lottery-window-for")
        if group:
            rep = json.loads(lab_guards.frozen_path(self.out, group).read_text())
            print(json.dumps({"comparison_start": L9_START, "windows": {group: {
                "start": max(rep["comparison_start"], L9_START), "end": rep["primary_read"]["d_t"]["end"],
                "p90_e_t_mean_annualized": 0.01}}}))
            return 0
        rep = {"study": ls.file_name(study), "labels": {"treatment": "t", "control": self.control},
               "comparison_start": "2010-02-01", "data": {"start": "2005-01-01", "end": end},
               "primary_read": {"d_t": {"mean_annualized": 0.03, "p_better": 0.001, "n": 4000, "end": end}},
               "gate": {"t": {"deployable": True}}, "universe": {"short_rebalances": 0}}
        gs = _flag(argv, "--guard-window-start")
        if self.guard_inputs and gs:
            rep["guard_inputs"] = {"e_t_vs_equal_weight": {
                "window_start": max(rep["comparison_start"], gs),
                "d_t": {"mean_annualized": 0.03, "end": end}}}
        print(json.dumps(rep))
        if "--freeze" in argv:
            path = lab_guards.frozen_path(self.out, ls.file_name(study))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(rep))
            print(f"Frozen read saved to {path}")
        return 0


@pytest.fixture()
def sched(tmp_path):
    pushes = []
    runner = FakeRunner(tmp_path / "out")

    def make(**kw):
        kw.setdefault("now_utc", NOW)
        kw.setdefault("runner", runner)
        return ls.Scheduler(output_dir=tmp_path / "out", cache_dir=tmp_path / "cache",
                            notifier=lambda t, m, p: pushes.append((t, m, p)),
                            candidates_reader=lambda: ["AAA", "BBB"], **kw)

    return {"make": make, "runner": runner, "pushes": pushes, "out": tmp_path / "out"}


def _kinds(events, study=None):
    return [e.kind for e in events if study is None or e.study == study]


# -- the end date ---------------------------------------------------------

def test_pinned_end_is_the_last_session_before_the_et_date():
    assert ls.pinned_end(NOW) == date(2026, 11, 27)                # Monday -> Friday (half day)
    fri = datetime(2026, 11, 28, 2, 0, tzinfo=timezone.utc)        # Friday 11-27 21:00 ET
    assert ls.pinned_end(fri) == date(2026, 11, 25)                # skips Thanksgiving
    assert ls.pinned_end(datetime(2026, 11, 27, 19, 0, tzinfo=timezone.utc)) == date(2026, 11, 25)


def test_pinned_end_fails_closed_without_a_calendar(monkeypatch):
    monkeypatch.setattr("shared.market_hours.is_nyse_trading_day", lambda d: None)
    with pytest.raises(RuntimeError, match="calendar is unavailable"):
        ls.pinned_end(NOW)


# -- a full pass ----------------------------------------------------------

def test_a_pass_freezes_coverage_then_the_read_then_the_window_and_guards(sched):
    events = sched["make"]().run_pass()
    out = sched["out"] / "lab_studies"
    for st in ("l1", "l3", "l5", "l6"):
        assert (out / f"{ls.file_name(st)}_backtest.json").exists()
        assert (out / "l9_windows" / f"{ls.file_name(st)}.json").exists()
        assert (out / f"{ls.file_name(st)}_note.md").exists()
    # L1 has no coverage pass; the others froze theirs first, ending on the pinned end.
    assert not (out / "l1_momentum_coverage.json").exists()
    cov = json.loads((out / "l5_short_term_reversal_coverage.json").read_text())
    assert cov["end"] == END and cov["short_rebalances"] == 0 and "--coverage-only" in cov["argv"]
    # L7 and L8 froze coverage and wait for their books.
    assert (out / "l7_earnings_drift_coverage.json").exists()
    assert not (out / "l7_earnings_drift_backtest.json").exists()
    assert "waiting" in _kinds(events, "l8")
    # Every run used the snapshot universe and the pinned end; reads used --freeze once.
    calls = sched["runner"].calls
    assert all(_flag(c, "--end") == END for c in calls)
    # L9's coverage froze first; every group read got its common start.
    assert _flag(calls[0], "--study") == "l9" and "--coverage-only" in calls[0]
    reads = [c for c in calls if "--freeze" in c and _flag(c, "--study") != "l9"]
    assert reads and all(_flag(c, "--guard-window-start") == L9_START for c in reads)
    assert all(_flag(c, "--candidates-file") == str(out / "lab_candidates.txt") for c in calls)
    assert sum(1 for c in calls if "--freeze" in c and _flag(c, "--study") == "l5") == 1
    # The guard log has one line per group, and the last sees all four reads.
    lines = [json.loads(x) for x in (out / ls.LOG_FILE).read_text().splitlines()]
    assert [x["trigger"] for x in lines] == [f"{ls.file_name(s)} frozen" for s in ("l1", "l3", "l5", "l6")]
    g5 = lines[-1]["guards"]["groups"]["l5_short_term_reversal"]
    assert g5["lottery"]["measurable"] and g5["lottery"]["passes"]     # 3% > the 1% bar
    # L2 froze its coverage and cools 7 days before its read (its amendment item 3),
    # so L9's benchmark read, which comes after every readable group, waits too.
    assert (out / "l2_ml_ranker_coverage.json").exists() and not (out / "l2_ml_ranker_backtest.json").exists()
    assert any(e.kind == "waiting" and "cooling until 2026-12-08" in e.detail for e in events if e.study == "l2")
    assert not (out / "l9_random_lottery_backtest.json").exists()
    later = sched["make"](now_utc=NOW + timedelta(days=7)).run_pass()
    lines = [json.loads(x) for x in (out / ls.LOG_FILE).read_text().splitlines()]
    assert [x["trigger"] for x in lines] == [f"{ls.file_name(s)} frozen"
                                             for s in ("l1", "l3", "l5", "l6", "l2", "l9")]
    assert (out / "l9_random_lottery_backtest.json").exists()
    assert "lottery_frozen" in _kinds(later, "l9")
    titles = [t for t, _, _ in sched["pushes"]]
    assert "Lab L5: coverage frozen" in titles and "Lab L5: read frozen" in titles and "Lab L5: guards" in titles


def test_a_second_pass_reruns_and_pushes_nothing(sched, monkeypatch):
    # About the read stage only: a start of 2026-12-01 would legitimately let the sleeve stage decide
    # the groups (and push "sleeves decided") on this second pass, so keep the start out of reach.
    from settings import settings as _settings

    monkeypatch.setattr(_settings, "PAPER_LAB_START_DATE", "2027-01-04")
    sched["make"]().run_pass()
    n_calls, n_push = len(sched["runner"].calls), len(sched["pushes"])
    before = {p: p.read_bytes() for p in (sched["out"] / "lab_studies").rglob("*.json")}
    sched["make"](now_utc=NOW + timedelta(days=1)).run_pass()
    assert len(sched["runner"].calls) == n_calls
    assert len(sched["pushes"]) == n_push
    assert {p: p.read_bytes() for p in before} == before       # nothing frozen was rewritten


def test_short_coverage_holds_the_read_pushes_once_and_release_lets_it_run(sched, tmp_path):
    sched["runner"].short = 3
    ev = sched["make"]().run_pass()
    out = sched["out"] / "lab_studies"
    assert "held" in _kinds(ev, "l5")
    assert not (out / "l5_short_term_reversal_backtest.json").exists()
    # L9's coverage is short too, so no group (not even L1, which has no
    # coverage pass of its own) is read without guard B's window.
    assert not (out / "l1_momentum_backtest.json").exists()
    held = sorted((t, p) for t, _, p in sched["pushes"] if t.endswith(": held"))
    assert ("Lab L5: held", "high") in held and ("Lab L9: held", "high") in held
    n_held = len(held)
    sched["make"]().run_pass()
    assert len([t for t, _, _ in sched["pushes"] if t.endswith(": held")]) == n_held   # pushed once each
    ls.release_short(sched["out"], "l9", NOW)
    sched["make"]().run_pass()
    assert (out / "l1_momentum_backtest.json").exists()
    assert not (out / "l5_short_term_reversal_backtest.json").exists()
    ls.release_short(sched["out"], "l5", NOW)
    sched["make"]().run_pass()
    assert (out / "l5_short_term_reversal_backtest.json").exists()


def test_cooling_days_delay_the_read_not_the_coverage(sched):
    ev = sched["make"](cooling_days=2).run_pass()
    out = sched["out"] / "lab_studies"
    assert (out / "l5_short_term_reversal_coverage.json").exists()
    assert not (out / "l5_short_term_reversal_backtest.json").exists()
    assert any(e.kind == "waiting" and "cooling until" in e.detail for e in ev if e.study == "l5")
    sched["make"](cooling_days=2, now_utc=NOW + timedelta(days=2)).run_pass()
    assert (out / "l5_short_term_reversal_backtest.json").exists()
    # The read keeps the coverage's pinned end, not the later night's.
    read_call = [c for c in sched["runner"].calls if "--freeze" in c and _flag(c, "--study") == "l5"][0]
    assert _flag(read_call, "--end") == END


def test_a_failing_run_freezes_nothing_and_is_retried(sched):
    sched["runner"].fail = {"l5"}
    ev = sched["make"]().run_pass()
    assert "error" in _kinds(ev, "l5")
    assert not (sched["out"] / "lab_studies" / "l5_short_term_reversal_coverage.json").exists()
    assert (sched["out"] / "lab_studies" / "l6_low_volatility_backtest.json").exists()  # others go on
    assert not (sched["out"] / "lab_studies" / "l9_random_lottery_backtest.json").exists()  # L5 missing
    sched["runner"].fail = set()
    sched["make"]().run_pass()
    assert (sched["out"] / "lab_studies" / "l5_short_term_reversal_backtest.json").exists()
    # L9 also waits for L2's read, which cools 7 days after its coverage (L2's amendment item 3).
    sched["make"](now_utc=NOW + timedelta(days=7)).run_pass()
    assert (sched["out"] / "lab_studies" / "l9_random_lottery_backtest.json").exists()


def test_dry_run_runs_freezes_writes_and_pushes_nothing(sched):
    ev = sched["make"](dry_run=True).run_pass()
    assert sched["runner"].calls == [] and sched["pushes"] == []
    assert not (sched["out"] / "lab_studies" / "lab_candidates.txt").exists()
    assert any("would" in e.detail for e in ev)


def test_a_group_without_e_t_still_freezes_and_its_lottery_guard_is_unavailable(sched):
    sched["runner"].control = "raw"            # an L1-style read with no guard input
    sched["runner"].guard_inputs = False
    sched["make"]().run_pass()
    lines = (sched["out"] / "lab_studies" / ls.LOG_FILE).read_text().splitlines()
    g = json.loads(lines[-1])["guards"]["groups"]["l1_momentum"]
    assert not g["lottery"]["measurable"] and "carries no e_t" in g["lottery"]["reason"]


def test_main_holds_a_lock(sched, tmp_path, monkeypatch, capsys):
    import fcntl

    out = sched["out"]
    (out / "lab_studies").mkdir(parents=True)
    with open(out / "lab_studies" / ".lab_scheduler.lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code = ls.main(["--output-dir", str(out), "--cache-dir", str(tmp_path / "c")],
                       runner=sched["runner"], notifier=lambda *a: None, now_utc=NOW)
    assert code == 0 and "another lab scheduler pass is running" in capsys.readouterr().out
    assert sched["runner"].calls == []


def test_main_exit_code_reports_errors(sched, tmp_path):
    sched["runner"].fail = {"l3"}
    code = ls.main(["--output-dir", str(sched["out"]), "--cache-dir", str(tmp_path / "c"), "--json"],
                   runner=sched["runner"], notifier=lambda *a: None, now_utc=NOW,
                   candidates_reader=lambda: ["AAA"])
    assert code == 1


def test_l2_cools_seven_days_and_no_other_group_gets_a_study_cooling(sched):
    """L2's amendment item 3: its read waits 7 days after its coverage; the
    global setting (0) still governs every other group, and a larger global
    value still applies to L2."""
    assert ls.STUDY_COOLING_DAYS == {"l2": 7}
    ev = sched["make"]().run_pass()
    out = sched["out"] / "lab_studies"
    assert (out / "l5_short_term_reversal_backtest.json").exists()      # 0 days: same pass
    assert (out / "l2_ml_ranker_coverage.json").exists() and not (out / "l2_ml_ranker_backtest.json").exists()
    assert any(e.kind == "waiting" and "cooling until 2026-12-08" in e.detail for e in ev if e.study == "l2")
    sched["make"](now_utc=NOW + timedelta(days=6, hours=23)).run_pass()
    assert not (out / "l2_ml_ranker_backtest.json").exists()
    sched["make"](now_utc=NOW + timedelta(days=7)).run_pass()
    assert (out / "l2_ml_ranker_backtest.json").exists()


def test_a_larger_global_cooling_still_applies_to_l2(sched):
    ev = sched["make"](cooling_days=10).run_pass()
    assert any(e.kind == "waiting" and "cooling until 2026-12-11" in e.detail for e in ev if e.study == "l2")
    sched["make"](cooling_days=10, now_utc=NOW + timedelta(days=7)).run_pass()
    assert not (sched["out"] / "lab_studies" / "l2_ml_ranker_backtest.json").exists()


def test_operator_hold_stops_l2s_read_during_cooling_and_unhold_lets_it_run(sched, capsys):
    """The cooling week is only useful if a bad coverage can be stopped:
    --hold freezes nothing new, pushes once, outlasts the cooling; --unhold
    lets the read run at the next pass."""
    out = sched["out"] / "lab_studies"
    sched["make"]().run_pass()                                         # night 1: coverage freezes
    assert (out / "l2_ml_ranker_coverage.json").exists()
    assert ls.main(["--output-dir", str(sched["out"]), "--hold", "l2", "--reason", "B/M thin in 2008"],
                   runner=sched["runner"], notifier=lambda *a: None, now_utc=NOW) == 0
    assert "held l2" in capsys.readouterr().out
    for days in (7, 8):
        ev = sched["make"](now_utc=NOW + timedelta(days=days)).run_pass()
        assert not (out / "l2_ml_ranker_backtest.json").exists()
        assert any(e.kind == "held" and "B/M thin in 2008" in e.detail for e in ev if e.study == "l2")
    held = [t for t, _, _ in sched["pushes"] if t == "Lab L2: held"]
    assert len(held) == 1                                              # pushed once per hold
    assert (out / "l5_short_term_reversal_backtest.json").exists()     # no other group is held
    # L9's own benchmark read waits for every readable group, L2 included.
    assert not (out / "l9_random_lottery_backtest.json").exists()
    assert ls.main(["--output-dir", str(sched["out"]), "--unhold", "l2"],
                   runner=sched["runner"], notifier=lambda *a: None, now_utc=NOW) == 0
    sched["make"](now_utc=NOW + timedelta(days=9)).run_pass()
    assert (out / "l2_ml_ranker_backtest.json").exists()
    assert (out / "l9_random_lottery_backtest.json").exists()
    read_call = [c for c in sched["runner"].calls if "--freeze" in c and _flag(c, "--study") == "l2"][0]
    assert _flag(read_call, "--end") == END                            # still the coverage's pinned end


def test_a_hold_placed_before_the_coverage_still_lets_the_coverage_freeze(sched):
    ls.hold(sched["out"], "l2", NOW, "look first")
    sched["make"](now_utc=NOW + timedelta(days=30)).run_pass()
    out = sched["out"] / "lab_studies"
    assert (out / "l2_ml_ranker_coverage.json").exists()
    assert not (out / "l2_ml_ranker_backtest.json").exists()


def test_an_unreadable_holds_file_holds_every_read(sched):
    out = sched["out"] / "lab_studies"
    out.mkdir(parents=True)
    (out / ls.HOLDS_FILE).write_text("{not json")
    ev = sched["make"]().run_pass()
    assert not any(out.glob("*_backtest.json"))
    assert any(e.kind == "held" and "unreadable" in e.detail for e in ev)
    with pytest.raises(json.JSONDecodeError):                         # the CLI changes nothing either
        ls.hold(sched["out"], "l2", NOW)
    assert (out / ls.HOLDS_FILE).read_text() == "{not json"


def test_hold_and_release_are_exclusive_and_unhold_is_idempotent(sched):
    with pytest.raises(SystemExit):
        ls.build_parser().parse_args(["--hold", "l2", "--release-short", "l2"])
    path = ls.unhold(sched["out"], "l2")                               # nothing held: no error
    assert json.loads(path.read_text()) == {}
    ls.hold(sched["out"], "l2", NOW, "a")
    ls.hold(sched["out"], "l2", NOW + timedelta(days=1), "b")          # the first hold is kept
    assert json.loads(path.read_text())["l2"]["reason"] == "a"


def test_cooling_days_setting_ships_at_zero():
    from settings import Settings

    assert Settings.model_fields["LAB_COVERAGE_COOLING_DAYS"].default == 0


# -- the real runner on fake bars ----------------------------------------

def test_real_runner_end_to_end_for_l5(tmp_path):
    from scripts import lab_backtest as bt
    from tests.test_lab_backtest import N_NAMES, FakeFetch, FakeHarness, _make_db

    symbols = [f"S{i:02d}" for i in range(N_NAMES)] + ["SPY", "QQQ"]
    fetch = FakeFetch()
    db = _make_db(tmp_path / "q.db", symbols, fetch.cal)
    exclude = tmp_path / "exclude.txt"
    exclude.write_text("QQQ\n", encoding="utf-8")
    out = tmp_path / "out"

    def runner(argv):
        return bt.main(list(argv), fetch=fetch, harness_cls=FakeHarness)

    now = datetime(2018, 7, 3, 1, 0, tzinfo=timezone.utc)          # 2018-07-02 21:00 ET
    ls.release_short(out, "l5", now)                                # 30 names is short of 500
    sched = ls.Scheduler(output_dir=out, cache_dir=tmp_path / "cache", now_utc=now, runner=runner,
                         db=db, exclude_file=exclude, notifier=None,
                         candidates_reader=lambda: symbols)
    # Only L5: the others need inputs this fixture does not build.
    ls.release_short(out, "l9", now)
    l9_start, why = sched.lottery_start()
    assert l9_start, why
    sched.coverage_ready("l5")
    assert sched.freeze_read("l5", date(2018, 6, 29), l9_start)
    sched.finish_group("l5")
    rep = json.loads((out / "lab_studies" / "l5_short_term_reversal_backtest.json").read_text())
    assert rep["data"]["end"] == "2018-06-29"
    window = json.loads((out / "lab_studies" / "l9_windows" / "l5_short_term_reversal.json").read_text())
    gi = rep["guard_inputs"]["e_t_vs_equal_weight"]
    assert gi["window_start"] == max(rep["comparison_start"], l9_start)
    # L9's coverage common start is the one its read's books give.
    assert window["window"]["start"] == gi["window_start"]
    assert window["l9_comparison_start"] == l9_start
    guards = lab_guards.guard_report(out)
    b = guards["groups"]["l5_short_term_reversal"]["lottery"]
    assert b["measurable"], b


def test_a_missing_l9_coverage_holds_every_group_read(sched):
    sched["runner"].fail = {"l9"}
    ev = sched["make"]().run_pass()
    assert not list((sched["out"] / "lab_studies").glob("*_backtest.json"))
    assert any(e.study == "l5" and e.kind == "waiting" and "L9" in e.detail for e in ev)


# -- batch review #9 ------------------------------------------------------

def test_write_once_leaves_nothing_when_the_write_fails(tmp_path, monkeypatch):
    target = tmp_path / "d" / "frozen.json"
    real_fdopen = ls.os.fdopen

    class Boom:
        def __init__(self, fh):
            self.fh = fh

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.fh.close()
            return False

        def write(self, _):
            raise OSError(28, "No space left on device")

    monkeypatch.setattr(ls.os, "fdopen", lambda fd, *a, **k: Boom(real_fdopen(fd, *a, **k)))
    with pytest.raises(OSError):
        ls.write_once(target, "{}")
    assert not target.exists() and list(target.parent.iterdir()) == []


def test_write_once_never_overwrites(tmp_path):
    target = tmp_path / "f.json"
    assert ls.write_once(target, "a") and not ls.write_once(target, "b")
    assert target.read_text() == "a" and [p.name for p in tmp_path.iterdir()] == ["f.json"]


def test_the_exclusion_list_is_snapshot_once(sched, tmp_path):
    src = tmp_path / "exclude.txt"
    src.write_text("AAA\n", encoding="utf-8")
    sched["make"](exclude_file=src).run_pass()
    snap = sched["out"] / "lab_studies" / ls.EXCLUSIONS_FILE
    assert snap.read_bytes() == b"AAA\n"
    assert all(_flag(c, "--exclude-file") == str(snap) for c in sched["runner"].calls)
    src.write_text("AAA\nBBB\n", encoding="utf-8")         # an edit after the freeze
    sched["make"](exclude_file=src, now_utc=NOW + timedelta(days=1)).run_pass()
    assert snap.read_bytes() == b"AAA\n"


def test_window_runs_and_the_l9_read_get_the_right_flags(sched):
    sched["make"]().run_pass()
    window_runs = [c for c in sched["runner"].calls if "--lottery-window-for" in c]
    assert window_runs and all("--freeze" not in c for c in window_runs)
