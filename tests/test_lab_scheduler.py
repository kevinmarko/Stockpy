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

from execution import lab_eligibility as le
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
    for st in ("l1", "l3", "l5", "l6", "l7", "l8"):
        assert (out / f"{ls.file_name(st)}_backtest.json").exists()
        assert (out / "l9_windows" / f"{ls.file_name(st)}.json").exists()
        assert (out / f"{ls.file_name(st)}_note.md").exists()
    # br018: L4's note is written but no L9 window is built for it (its guard B never reads one).
    assert (out / f"{ls.file_name('l4')}_note.md").exists()
    assert not (out / "l9_windows" / f"{ls.file_name('l4')}.json").exists()
    # L1 has no coverage pass; the others froze theirs first, ending on the pinned end.
    assert not (out / "l1_momentum_coverage.json").exists()
    cov = json.loads((out / "l5_short_term_reversal_coverage.json").read_text())
    assert cov["end"] == END and cov["short_rebalances"] == 0 and "--coverage-only" in cov["argv"]
    # L7 and L8 froze coverage first, then their reads (lab plan PR 4).
    assert (out / "l7_earnings_drift_coverage.json").exists() and (out / "l8_value_coverage.json").exists()
    l8_read = [c for c in sched["runner"].calls if _flag(c, "--study") == "l8" and "--freeze" in c]
    assert l8_read and "--mcap-cache" not in l8_read[0]
    assert _flag(l8_read[0], "--facts-cache").endswith(f"l8_facts_v2_{END}.pkl")
    # Every run used the snapshot universe and the pinned end; reads used --freeze once.
    calls = sched["runner"].calls
    assert all(_flag(c, "--end") == END for c in calls)
    # L9's coverage froze first; every group read got its common start.
    assert _flag(calls[0], "--study") == "l9" and "--coverage-only" in calls[0]
    reads = [c for c in calls if "--freeze" in c and _flag(c, "--study") != "l9"]
    assert reads and all(_flag(c, "--guard-window-start") == L9_START for c in reads)
    assert all(_flag(c, "--candidates-file") == str(out / "lab_candidates.txt") for c in calls)
    assert sum(1 for c in calls if "--freeze" in c and _flag(c, "--study") == "l5") == 1
    # The guard log: each group's "frozen" line is written when its read
    # freezes (it fixes the read date), then one line once L9's window exists.
    lines = [json.loads(x) for x in (out / ls.LOG_FILE).read_text().splitlines()]
    # L12, L11 and L13 (wave 2), then L14 to L16 (wave 3), L17 and L18 to L20 (wave 5) come last in the pass order;
    # like L4 they have no L9 window, but each read still gets both lines, with its own m = 3 report beside the m = 8 one.
    groups = ("l1", "l3", "l5", "l6", "l7", "l8", "l4", "l12", "l11", "l13", "l14", "l15", "l16", "l17",
              "l18", "l19", "l20")
    expect = [t for st in groups for t in (f"{ls.file_name(st)} frozen", f"{ls.file_name(st)} lottery window")]
    # Freeze safety (2026-12-21): once all three reads of wave 2 (then waves 3 and 5) are frozen, one family-final line.
    finals = ["wave2 Holm family final", "wave3 Holm family final", "wave5 Holm family final"]
    assert [x["trigger"] for x in lines] == expect + finals
    for line, key in zip(lines[-3:], ("wave2_guards", "wave3_guards", "wave5_guards")):
        assert line[key]["holm_final"] is True and line[key]["n_read"] == 3
    last = [x for x in lines if x["trigger"] == "l13_announcement_return lottery window"][0]
    assert last["wave2_guards"]["wave"] == "wave2" and last["wave2_guards"]["m"] == 3
    assert "l13_announcement_return" in last["wave2_guards"]["groups"]
    assert last["guards"]["wave"] == "wave1" and lines[-1]["guards"]["wave"] == "wave1"
    l11_line = [x for x in lines if x["trigger"] == "l11_net_issuance lottery window"][0]
    assert "l11_net_issuance" in l11_line["wave2_guards"]["groups"]
    assert not (out / "l9_windows" / "l11_net_issuance.json").exists()   # its guard B never reads L9
    assert not (out / "l9_windows" / f"{ls.file_name('l13')}.json").exists()
    l13_read = [c for c in sched["runner"].calls if _flag(c, "--study") == "l13" and "--freeze" in c]
    assert l13_read and _flag(l13_read[0], "--events-cache").endswith(f"l13_events_{END}.pkl")
    assert _flag(l13_read[0], "--events-store").endswith("l7_events_store.json")
    assert _flag(l13_read[0], "--bars-cache").endswith("from2004_bars_snapshot.pkl")
    g5 = lines[-1]["guards"]["groups"]["l5_short_term_reversal"]
    assert g5["lottery"]["measurable"] and g5["lottery"]["passes"]     # 3% > the 1% bar
    # L2 froze its coverage and cools 7 days before its read (its amendment item 3),
    # so L9's benchmark read, which comes after every readable group, waits too.
    assert (out / "l2_ml_ranker_coverage.json").exists() and not (out / "l2_ml_ranker_backtest.json").exists()
    assert any(e.kind == "waiting" and "cooling until 2026-12-08" in e.detail for e in events if e.study == "l2")
    assert not (out / "l9_random_lottery_backtest.json").exists()
    later = sched["make"](now_utc=NOW + timedelta(days=7)).run_pass()
    lines = [json.loads(x) for x in (out / ls.LOG_FILE).read_text().splitlines()]
    assert [x["trigger"] for x in lines] == expect + finals + ["l2_ml_ranker frozen", "l2_ml_ranker lottery window",
                                                               "l9_random_lottery frozen"]
    assert (out / "l9_random_lottery_backtest.json").exists()
    assert "lottery_frozen" in _kinds(later, "l9")
    titles = [t for t, _, _ in sched["pushes"]]
    assert "Lab L5: coverage frozen" in titles and "Lab L5: read frozen" in titles and "Lab L5: guards" in titles


def test_a_failed_l9_window_neither_blocks_nor_moves_a_groups_read_date(sched):
    """lr031: the read date (lab_eligibility.read_date: the first "<group>
    frozen" guard-log line) is written when the read freezes, before and
    independent of L9's window. Before the fix a failed window held the line
    back to a later pass, which could move a group's start by a month."""
    from execution import lab_eligibility as le

    class WindowFails(FakeRunner):
        def __call__(self, argv):
            if _flag(argv, "--lottery-window-for"):
                self.calls.append(list(argv))
                print("boom")
                return 1
            return super().__call__(argv)

    runner = WindowFails(sched["out"])
    events = sched["make"](runner=runner).run_pass()
    out = sched["out"]
    for st in ("l1", "l5", "l7", "l8"):
        assert lab_guards.frozen_path(out, ls.file_name(st)).exists()
        assert not (out / "lab_studies" / "l9_windows" / f"{ls.file_name(st)}.json").exists()
        assert le.read_date(out, ls.file_name(st)) == (date(2026, 11, 30), le.GUARDS_LOG)
    assert "error" in _kinds(events, "l1") and "error" in _kinds(events, "l7")
    # A later pass whose window succeeds does not move the date, and adds the guard line once.
    later = NOW + timedelta(days=3)
    sched["make"](now_utc=later).run_pass()
    for st in ("l1", "l5", "l7", "l8"):
        assert le.read_date(out, ls.file_name(st)) == (date(2026, 11, 30), le.GUARDS_LOG)
        assert (out / "lab_studies" / "l9_windows" / f"{ls.file_name(st)}.json").exists()
    triggers = [json.loads(x)["trigger"] for x in (out / "lab_studies" / ls.LOG_FILE).read_text().splitlines()]
    for name in ("l1_momentum", "l7_earnings_drift"):
        assert triggers.count(f"{name} frozen") == 1
        assert triggers.count(f"{name} lottery window") == 1


def test_a_refused_freeze_logs_a_refusal_line_never_frozen_and_is_retried(sched):
    # Operator decision 4(a), 2026-11-30: lab_backtest refuses to freeze an L7
    # read whose member fetch failed (exit FREEZE_REFUSED_EXIT, nothing written).
    from execution import lab_eligibility as le
    from scripts import lab_backtest as bt

    class Refuses(FakeRunner):
        refuse = True

        def __call__(self, argv):
            if self.refuse and _flag(argv, "--study") == "l7" and "--freeze" in argv:
                self.calls.append(list(argv))
                print(json.dumps({"study": "l7_earnings_drift", "freeze_refused": True,
                                  "fetch": {"events": {"requested": 500, "failed": 3, "failed_symbols": ["A"]}}}))
                return bt.FREEZE_REFUSED_EXIT
            return super().__call__(argv)

    runner = Refuses(sched["out"])
    events = sched["make"](runner=runner).run_pass()
    out = sched["out"]
    assert not lab_guards.frozen_path(out, "l7_earnings_drift").exists()
    lines = [json.loads(x) for x in (out / "lab_studies" / ls.LOG_FILE).read_text().splitlines()]
    refused = [x for x in lines if x["trigger"] == "l7_earnings_drift freeze refused"]
    assert refused and refused[0]["fetch"] == {"events": {"requested": 500, "failed": 3}}
    assert not [x for x in lines if x["trigger"] == "l7_earnings_drift frozen"]
    assert le.read_date(out, "l7_earnings_drift") == (None, None)       # no read date was set
    err = [e for e in events if e.study == "l7" and e.kind == "error"]
    assert err and "freeze refused" in err[0].detail and "events 3 of 500 failed" in err[0].detail
    # The next pass, whose fetches succeed, freezes the read and sets its date then.
    runner.refuse = False
    sched["make"](runner=runner, now_utc=NOW + timedelta(days=1)).run_pass()
    assert lab_guards.frozen_path(out, "l7_earnings_drift").exists()
    assert le.read_date(out, "l7_earnings_drift")[0] == date(2026, 12, 1)


def _l8_refusing_runner(out, code, pit, *, honor_release=False):
    from scripts import lab_backtest as bt

    class Runner(FakeRunner):
        refuse = True

        def __call__(self, argv):
            if honor_release and "--accept-pit-coverage" in argv:
                return super().__call__(argv)
            if self.refuse and _flag(argv, "--study") == "l8" and "--freeze" in argv:
                self.calls.append(list(argv))
                print(json.dumps({"study": "l8_value", "freeze_refused": True, "pit_check": pit}))
                return code
            return super().__call__(argv)

    return Runner(out), bt


def _l8_freeze_calls(runner):
    return [c for c in runner.calls if _flag(c, "--study") == "l8" and "--freeze" in c]


def test_a_pit_abort_is_recorded_once_pushed_once_and_not_retried(sched):
    # Operator decision, 2026-12-02: an L8 PIT abort is FMP's data, so the nightly pass records it
    # once and stops re-fetching (the operator removes the marker to retry); nothing is frozen.
    from execution import lab_eligibility as le
    from scripts import lab_backtest as bt

    pit = {"verdict": "abort", "reasons": ["B: 2012 mismatch rate 9.00% > 5%"]}
    runner, _ = _l8_refusing_runner(sched["out"], bt.PIT_ABORT_EXIT, pit)
    events = sched["make"](runner=runner).run_pass()
    out = sched["out"]
    assert not lab_guards.frozen_path(out, "l8_value").exists()
    lines = [json.loads(x) for x in (out / "lab_studies" / ls.LOG_FILE).read_text().splitlines()]
    aborted = [x for x in lines if x["trigger"] == "l8_value freeze refused (pit abort)"]
    assert len(aborted) == 1 and aborted[0]["reasons"] == pit["reasons"]
    assert not [x for x in lines if x["trigger"] == "l8_value frozen"]
    assert le.read_date(out, "l8_value") == (None, None)
    err = [e for e in events if e.study == "l8" and e.kind == "error"]
    assert err and err[0].push and "point-in-time" in err[0].detail and "2012 mismatch rate" in err[0].detail
    assert (out / "lab_studies" / ".pit_abort_l8_value").exists()
    pushes = len(sched["pushes"])
    # Next pass: no L8 freeze run (no re-fetch), no new log line, no new push.
    runner.refuse = False
    n = len(_l8_freeze_calls(runner))
    again = sched["make"](runner=runner, now_utc=NOW + timedelta(days=1)).run_pass()
    assert len(_l8_freeze_calls(runner)) == n
    assert not lab_guards.frozen_path(out, "l8_value").exists()
    lines = [json.loads(x) for x in (out / "lab_studies" / ls.LOG_FILE).read_text().splitlines()]
    assert len([x for x in lines if x["trigger"] == "l8_value freeze refused (pit abort)"]) == 1
    assert not [e for e in again if e.study == "l8" and e.kind == "error"]
    assert len([p for p in sched["pushes"] if "L8" in p[0]]) == len([p for p in sched["pushes"][:pushes] if "L8" in p[0]])


def test_an_unmeasurable_pit_refusal_is_retried_next_pass(sched):
    from scripts import lab_backtest as bt

    pit = {"verdict": "unmeasurable", "reasons": ["no name passed to the share check from 2010"]}
    runner, _ = _l8_refusing_runner(sched["out"], bt.FREEZE_REFUSED_EXIT, pit)
    sched["make"](runner=runner).run_pass()
    out = sched["out"]
    assert not lab_guards.frozen_path(out, "l8_value").exists()
    assert not (out / "lab_studies" / ".pit_abort_l8_value").exists()
    n = len(_l8_freeze_calls(runner))
    runner.refuse = False
    sched["make"](runner=runner, now_utc=NOW + timedelta(days=1)).run_pass()
    assert len(_l8_freeze_calls(runner)) == n + 1
    assert lab_guards.frozen_path(out, "l8_value").exists()


REVIEW_PIT = {"verdict": "bring_to_operator", "reasons": ["C: 2012 no-check rate 14.00% > 10%"]}
REVIEW_TABLE = [{"year": 2012, "no_mv_check_rate": 0.14}]


def _review_runner(out, **kw):
    from scripts import lab_backtest as bt

    runner, _ = _l8_refusing_runner(out, bt.PIT_REVIEW_EXIT, REVIEW_PIT, honor_release=True, **kw)
    return runner


def test_a_pit_coverage_flag_is_held_recorded_once_pushed_once_and_not_retried(sched):
    runner = _review_runner(sched["out"])
    events = sched["make"](runner=runner).run_pass()
    out = sched["out"]
    assert not lab_guards.frozen_path(out, "l8_value").exists()
    lines = [json.loads(x) for x in (out / "lab_studies" / ls.LOG_FILE).read_text().splitlines()]
    held = [x for x in lines if x["trigger"] == "l8_value freeze refused (pit coverage, with the operator)"]
    assert len(held) == 1 and held[0]["reasons"] == REVIEW_PIT["reasons"]
    marker = json.loads((out / "lab_studies" / ".pit_review_l8_value").read_text())
    assert marker["verdict"] == "bring_to_operator" and marker["reasons"] == REVIEW_PIT["reasons"]
    err = [e for e in events if e.study == "l8" and e.kind == "error"]
    assert err and err[0].push and "2012 no-check rate" in err[0].detail and "--release-pit-coverage l8" in err[0].detail
    n = len(_l8_freeze_calls(runner))
    again = sched["make"](runner=runner, now_utc=NOW + timedelta(days=1)).run_pass()
    assert len(_l8_freeze_calls(runner)) == n
    assert not [e for e in again if e.study == "l8" and e.kind == "error"]
    lines = [json.loads(x) for x in (out / "lab_studies" / ls.LOG_FILE).read_text().splitlines()]
    assert len([x for x in lines if "pit coverage" in x["trigger"]]) == 1


def test_after_the_operator_release_the_next_pass_freezes_l8(sched):
    runner = _review_runner(sched["out"])
    sched["make"](runner=runner).run_pass()
    out = sched["out"]
    path = ls.release_pit_coverage(out, "l8", NOW)
    assert path == out / "lab_studies" / ".pit_release_l8_value" and path.exists()
    first = path.read_text()
    ls.release_pit_coverage(out, "l8", NOW + timedelta(days=3))
    assert path.read_text() == first                      # write-once
    sched["make"](runner=runner, now_utc=NOW + timedelta(days=1)).run_pass()
    assert "--accept-pit-coverage" in _l8_freeze_calls(runner)[-1]
    assert lab_guards.frozen_path(out, "l8_value").exists()


def test_a_release_does_not_override_a_pit_abort(sched):
    from scripts import lab_backtest as bt

    runner, _ = _l8_refusing_runner(sched["out"], bt.PIT_ABORT_EXIT,
                                    {"verdict": "abort", "reasons": ["B: x"]})
    ls.release_pit_coverage(sched["out"], "l8", NOW)
    sched["make"](runner=runner).run_pass()
    out = sched["out"]
    assert "--accept-pit-coverage" in _l8_freeze_calls(runner)[-1]
    assert not lab_guards.frozen_path(out, "l8_value").exists()
    assert (out / "lab_studies" / ".pit_abort_l8_value").exists()


def test_the_release_flag_is_an_operator_only_cli_option(sched):
    assert ls.build_parser().parse_args(["--release-pit-coverage", "l8"]).release_pit_coverage == "l8"
    with pytest.raises(SystemExit):
        ls.build_parser().parse_args(["--release-pit-coverage", "l7"])


def test_the_draft_note_is_dated_by_the_et_date():
    """lr021: NOW is 2026-12-01 02:30 UTC, i.e. 2026-11-30 21:30 ET. The note
    (read_date's fallback) carries the ET date, not the UTC one."""
    text = ls.draft_note("l1", {"data": {}}, {}, Path("x.json"), NOW)
    assert text.startswith("- 2026-11-30 (backtest read")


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


def test_l4_coverage_messages_do_not_claim_a_500_name_universe(sched):
    """L4 trades its ten ETFs: its "short" count is months with an ETF data gap."""
    sched["runner"].short = 3
    ev = sched["make"]().run_pass()
    held = {e.study: e.detail for e in ev if e.kind == "held"}
    frozen = {e.study: e.detail for e in ev if e.kind == "coverage_frozen"}
    assert "500-name" in held["l5"] and "short of 500" in frozen["l5"]      # stock groups unchanged
    assert "500" not in held["l4"] and "ten ETFs" in held["l4"]
    assert "500" not in frozen["l4"] and "ETF data gap" in frozen["l4"]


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
    wave1 = [json.loads(x) for x in lines if json.loads(x)["guards"].get("wave") == "wave1"]
    g = wave1[-1]["guards"]["groups"]["l1_momentum"]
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


@pytest.mark.parametrize("injected", [True, False])
def test_main_gives_a_wall_clock_only_to_a_real_start(sched, tmp_path, monkeypatch, injected):
    """The sleeve stage's mark window needs the time now on a long pass; an
    injected start time must stay the only time."""
    seen = []
    monkeypatch.setattr(ls.Scheduler, "run_pass", lambda self: seen.append(self.clock) or [])
    ls.main(["--output-dir", str(sched["out"]), "--cache-dir", str(tmp_path / "c"), "--dry-run"],
            runner=sched["runner"], notifier=lambda *a: None, now_utc=NOW if injected else None)
    assert seen == [None if injected else ls._now_utc]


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


def test_l4_writes_its_guard_line_and_note_without_an_l9_window_run(sched):
    """br018 (batch review 16): L4's guard B is its own random-rule block, never
    L9's window, so its note is written without the L9 window run. Every other
    group still needs the window."""
    class WindowFails(FakeRunner):
        def __call__(self, argv):
            if _flag(argv, "--lottery-window-for"):
                self.calls.append(list(argv))
                print("boom")
                return 1
            return super().__call__(argv)

    runner = WindowFails(sched["out"])
    events = sched["make"](runner=runner).run_pass()
    out = sched["out"]
    l4 = ls.file_name("l4")
    assert lab_guards.frozen_path(out, l4).exists()
    assert sched["make"]().note_path("l4").exists()
    assert not (out / "lab_studies" / "l9_windows" / f"{l4}.json").exists()
    window_groups = [_flag(c, "--lottery-window-for") for c in runner.calls if "--lottery-window-for" in c]
    assert l4 not in window_groups and window_groups        # the other groups still ask for it
    for st in ("l1", "l5"):                                 # unchanged: no window, no note
        assert not sched["make"]().note_path(st).exists()
    assert [e for e in events if e.study == "l4" and e.kind == "guards"]


def test_l4_dry_run_writes_no_note(sched):
    s = sched["make"](dry_run=True)
    s.finish_group("l4")
    assert not s.note_path("l4").exists()


def test_a_missing_l9_coverage_holds_every_group_read(sched):
    sched["runner"].fail = {"l9"}
    ev = sched["make"]().run_pass()
    # L11 to L20 carry their own 200-draw guard, so only wave 1's reads wait for L9.
    frozen = sorted(p.name for p in (sched["out"] / "lab_studies").glob("*_backtest.json"))
    assert frozen == ["l11_net_issuance_backtest.json", "l12_residual_momentum_backtest.json",
                      "l13_announcement_return_backtest.json", "l14_residual_reversal_backtest.json",
                      "l15_earnings_cycle_backtest.json", "l16_dividend_month_backtest.json",
                      "l17_low_turnover_reversal_backtest.json", "l18_cash_profitability_backtest.json",
                      "l19_volume_trend_backtest.json", "l20_profitable_low_issuance_backtest.json"]
    l11 = [c for c in sched["runner"].calls if _flag(c, "--study") == "l11" and "--freeze" in c]
    assert l11 and "--guard-window-start" not in l11[0]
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


# -- the last-pass record (testing health strip) ---------------------------

def _record(out):
    return json.loads((out / "lab_studies" / ls.LAST_PASS_FILE).read_text(encoding="utf-8"))


def test_main_writes_the_last_pass_record_with_exit_code_and_events(sched, tmp_path):
    sched["runner"].fail = {"l3"}
    code = ls.main(["--output-dir", str(sched["out"]), "--cache-dir", str(tmp_path / "c")],
                   runner=sched["runner"], notifier=lambda *a: None, now_utc=NOW,
                   candidates_reader=lambda: ["AAA"])
    rec = _record(sched["out"])
    assert code == 1 and rec["exit_code"] == 1
    assert set(rec) == {"started_at", "finished_at", "exit_code", "events"}
    assert rec["started_at"] <= rec["finished_at"]
    assert any(e["study"] == "l3" and e["kind"] == "error" for e in rec["events"])
    assert all(set(e) == {"study", "kind", "detail", "path"} for e in rec["events"])
    # atomic: no temp file is left beside it
    assert not [p for p in (sched["out"] / "lab_studies").iterdir() if p.name.endswith(".tmp")]


def test_a_clean_pass_records_its_exit_code(sched, tmp_path):
    code = ls.main(["--output-dir", str(sched["out"]), "--cache-dir", str(tmp_path / "c")],
                   runner=sched["runner"], notifier=lambda *a: None, now_utc=NOW,
                   candidates_reader=lambda: ["AAA"])
    assert _record(sched["out"])["exit_code"] == code


def test_the_record_is_replaced_atomically(sched, monkeypatch):
    seen = []
    real_replace = ls.os.replace

    def spy(src, dst):
        seen.append((Path(src).name, Path(dst).name))
        return real_replace(src, dst)

    monkeypatch.setattr(ls.os, "replace", spy)
    ls.write_last_pass(sched["out"], started_at=NOW, finished_at=NOW, exit_code=0,
                       events=[ls.Event("l5", "waiting", "w", push=False)])
    assert seen and seen[-1][1] == ls.LAST_PASS_FILE and seen[-1][0].endswith(".tmp")
    assert _record(sched["out"])["events"] == [{"study": "l5", "kind": "waiting", "detail": "w", "path": None}]


def test_a_failed_record_write_never_fails_the_pass(sched, monkeypatch):
    def boom(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(ls.os, "replace", boom)
    assert ls.write_last_pass(sched["out"], started_at=NOW, finished_at=NOW, exit_code=0, events=[]) is None
    assert not (sched["out"] / "lab_studies" / ls.LAST_PASS_FILE).exists()
    assert not [p for p in (sched["out"] / "lab_studies").iterdir() if p.name.endswith(".tmp")]


def test_no_record_on_dry_run(sched, tmp_path):
    ls.main(["--output-dir", str(sched["out"]), "--cache-dir", str(tmp_path / "c"), "--dry-run"],
            runner=sched["runner"], notifier=lambda *a: None, now_utc=NOW, candidates_reader=lambda: ["AAA"])
    assert not (sched["out"] / "lab_studies" / ls.LAST_PASS_FILE).exists()


def test_no_record_on_release_short(sched):
    ls.main(["--output-dir", str(sched["out"]), "--release-short", "l5"], now_utc=NOW)
    assert (sched["out"] / "lab_studies" / ls.RELEASES_FILE).exists()
    assert not (sched["out"] / "lab_studies" / ls.LAST_PASS_FILE).exists()


def test_no_record_when_the_lock_is_held(sched, tmp_path):
    import fcntl

    out = sched["out"]
    (out / "lab_studies").mkdir(parents=True)
    with open(out / "lab_studies" / ".lab_scheduler.lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        ls.main(["--output-dir", str(out), "--cache-dir", str(tmp_path / "c")],
                runner=sched["runner"], notifier=lambda *a: None, now_utc=NOW)
    assert not (out / "lab_studies" / ls.LAST_PASS_FILE).exists()


def test_a_pass_that_raises_still_records_an_error(sched, tmp_path, monkeypatch):
    def boom(self):
        raise RuntimeError("disk gone")

    monkeypatch.setattr(ls.Scheduler, "run_pass", boom)
    with pytest.raises(RuntimeError):
        ls.main(["--output-dir", str(sched["out"]), "--cache-dir", str(tmp_path / "c")],
                runner=sched["runner"], notifier=lambda *a: None, now_utc=NOW)
    rec = _record(sched["out"])
    assert rec["exit_code"] == 1
    assert rec["events"][-1] == {"study": "scheduler", "kind": "error", "detail": "RuntimeError: disk gone",
                                 "path": None}


# -- batch review 32 br024 and follow-up: every group's dated caches are pruned --

#: Newest first from END (2026-11-27): the newest 3 and anything within 7 days stay.
_KEPT_DATES = ("2026-11-20", "2026-11-23", "2026-11-24", "2026-11-25", END)
_STALE_DATES = ("2026-09-01", "2026-09-02", "2026-11-19")
_WAVE2_CACHES = ("l11_facts", "l13_events")
#: Wave 1's dated caches.
_WAVE1_CACHES = ("l2_facts_v2", "l3_facts", "l7_events", "l8_facts_v2")
#: More stale files of one stem than keep=3 protects.
_OLD_DATES = ("2026-09-01", "2026-09-02", "2026-09-03", "2026-09-04", "2026-09-05", "2026-09-08")


def _touch(cache: Path, *names: str) -> None:
    cache.mkdir(parents=True, exist_ok=True)
    for n in names:
        (cache / n).write_bytes(b"x")


def _quiet(sched, **kw):
    """A scheduler whose sleeve stage does nothing (these tests are about the reads' caches)."""
    return sched["make"](sleeve_stage=lambda s: [], **kw)


def test_a_pass_prunes_every_groups_stale_dated_caches_and_nothing_else(sched, tmp_path):
    cache = tmp_path / "cache"
    stems = _WAVE1_CACHES + _WAVE2_CACHES
    dated = [f"{n}_{d}.pkl" for n in stems for d in _KEPT_DATES + _STALE_DATES]
    others = ["l7_events_store.json", "from2005_bars_snapshot.pkl", "l4_etf_bars_snapshot.pkl",
              "l11_facts_2026-09-01.pkl.tmp", "l13_events_notadate.pkl", "xl3_facts_2026-09-01.pkl"]
    _touch(cache, *dated, *others)
    _quiet(sched).run_pass()
    for name in stems:
        left = sorted(p.name for p in cache.glob(f"{name}_2026-*.pkl"))
        assert left == [f"{name}_{d}.pkl" for d in _KEPT_DATES], name
    assert all((cache / n).exists() for n in others)


#: (study, stem) for every wave 1 group with a dated cache, and one wave 2 group.
_HELD_GROUP_CACHES = (("l2", "l2_facts_v2"), ("l3", "l3_facts"), ("l7", "l7_events"),
                      ("l8", "l8_facts_v2"), ("l13", "l13_events"))
_CACHE_FLAGS = {"l2_facts_v2": "--facts-cache", "l3_facts": "--facts-cache", "l7_events": "--events-cache",
                "l8_facts_v2": "--facts-cache", "l13_events": "--events-cache"}


@pytest.mark.parametrize("study, stem", _HELD_GROUP_CACHES)
def test_br024_a_pending_reads_cache_is_kept_however_old_and_the_freeze_uses_it(sched, tmp_path, study, stem):
    """--freeze finds its dated cache by the coverage record's ``end``, so a read held for weeks
    still needs that file after newer ones exist."""
    cache = tmp_path / "cache"
    ls.hold(sched["out"], study, NOW, "test")
    _quiet(sched).run_pass()                                     # coverage frozen at END; held
    later = ("2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24")
    _touch(cache, f"{stem}_{END}.pkl", f"{stem}_2026-09-01.pkl", *[f"{stem}_{d}.pkl" for d in later])
    month_on = datetime(2026, 12, 29, 2, 30, tzinfo=timezone.utc)
    _quiet(sched, now_utc=month_on).run_pass()
    assert (cache / f"{stem}_{END}.pkl").exists()                # pending: never removed
    assert not (cache / f"{stem}_2026-09-01.pkl").exists()       # the rest is still pruned
    ls.unhold(sched["out"], study)
    _quiet(sched, now_utc=month_on + timedelta(days=1)).run_pass()
    (freeze,) = [c for c in sched["runner"].calls if _flag(c, "--study") == study and "--freeze" in c]
    assert Path(_flag(freeze, _CACHE_FLAGS[stem])) == cache / f"{stem}_{END}.pkl"
    _quiet(sched, now_utc=month_on + timedelta(days=2)).run_pass()
    assert (cache / f"{stem}_{END}.pkl").exists()                # the frozen read's input stays


@pytest.mark.parametrize("record", ["{not json", "{}", '{"end": "soon"}', "[]", "null"])
def test_br024_an_unreadable_coverage_record_deletes_nothing_of_that_group(sched, tmp_path, record):
    cache = tmp_path / "cache"
    spared = ("l8_facts_v2", "l11_facts")    # a wave 1 group and a wave 2 group
    pruned = ("l3_facts", "l13_events")               # groups with no record
    _touch(cache, *[f"{n}_{d}.pkl" for n in spared + pruned for d in _KEPT_DATES + _STALE_DATES])
    s = _quiet(sched)
    s.studies_dir.mkdir(parents=True, exist_ok=True)
    for study in ("l8", "l11"):
        s.coverage_path(study).write_text(record)
    s.prune_group_caches()
    for stem in spared:
        assert all((cache / f"{stem}_{d}.pkl").exists() for d in _KEPT_DATES + _STALE_DATES), stem
    for stem in pruned:
        assert not (cache / f"{stem}_2026-09-01.pkl").exists(), stem


def test_br024_the_newest_three_survive_when_all_are_older_than_the_age_window(sched, tmp_path):
    cache = tmp_path / "cache"
    _touch(cache, *[f"{n}_{d}.pkl" for n in _WAVE2_CACHES for d in _OLD_DATES])
    _quiet(sched).prune_group_caches()
    for name in _WAVE2_CACHES:
        left = sorted(p.name for p in cache.glob(f"{name}_*.pkl"))
        assert left == [f"{name}_{d}.pkl" for d in _OLD_DATES[-3:]], name


def test_br024_no_calendar_deletes_nothing_and_does_not_raise(sched, tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    names = [f"{n}_{d}.pkl" for n in _WAVE2_CACHES for d in _OLD_DATES]
    _touch(cache, *names)
    monkeypatch.setattr("shared.market_hours.is_nyse_trading_day", lambda d: None)
    _quiet(sched).prune_group_caches()
    assert all((cache / n).exists() for n in names)


def _main_with_stale_caches(sched, tmp_path, monkeypatch, *args):
    """One ``main()`` pass with stale files of a wave 1 and a wave 2 cache in the shared default cache
    dir and in ``tmp_path/c``. Returns, per dir, how many of them are left."""
    from settings import settings

    monkeypatch.setattr(settings, "LOCAL_DATA_ROOT", str(tmp_path / "root"))
    monkeypatch.setattr(ls.Scheduler, "run_sleeve_stage", lambda self, **kw: None)
    dirs = {"shared": tmp_path / "root" / "lab_caches" / "scheduler", "own": tmp_path / "c"}
    names = [f"{n}_{d}.pkl" for n in ("l11_facts", "l8_facts_v2") for d in _OLD_DATES]
    for d in dirs.values():
        _touch(d, *names)
    ls.main(list(args), runner=sched["runner"], notifier=lambda *a: None, now_utc=NOW,
            candidates_reader=lambda: ["AAA"])
    return {k: sum((d / n).exists() for n in names) for k, d in dirs.items()}


def test_br024_another_output_dir_alone_never_prunes_the_shared_cache(sched, tmp_path, monkeypatch):
    """The protected ``end`` comes from the coverage records under --output-dir, so a run on another
    output dir does not know what a pending read in the real one still needs."""
    left = _main_with_stale_caches(sched, tmp_path, monkeypatch, "--output-dir", str(sched["out"]))
    assert left == {"shared": 12, "own": 12}


def test_br024_another_output_dir_with_its_own_cache_dir_still_prunes_it(sched, tmp_path, monkeypatch):
    left = _main_with_stale_caches(sched, tmp_path, monkeypatch, "--output-dir", str(sched["out"]),
                                   "--cache-dir", str(tmp_path / "c"))
    assert left == {"shared": 12, "own": 6}


def test_br024_the_nightly_job_with_no_arguments_prunes_the_shared_cache(sched, tmp_path, monkeypatch):
    monkeypatch.setattr(ls.bt, "default_output_dir", lambda: sched["out"])
    left = _main_with_stale_caches(sched, tmp_path, monkeypatch)
    assert left == {"shared": 6, "own": 12}


def test_br024_a_dry_run_deletes_nothing(sched, tmp_path):
    cache = tmp_path / "cache"
    _touch(cache, *[f"l11_facts_{d}.pkl" for d in _KEPT_DATES + _STALE_DATES])
    _quiet(sched, dry_run=True).run_pass()
    assert all((cache / f"l11_facts_{d}.pkl").exists() for d in _KEPT_DATES + _STALE_DATES)


def test_br024_a_group_that_gains_a_dated_cache_is_covered(sched, tmp_path, monkeypatch):
    """The pruner reads the scheduler's own cache tables, not a second list of names."""
    monkeypatch.setitem(ls.EXTRA_CACHES, "l12", ("--facts-cache", "l12_new"))
    monkeypatch.setitem(ls.MORE_CACHES, "l12", (("--mcap-cache", "l12_more"),))
    cache = tmp_path / "cache"
    stems = ("l12_new", "l12_more")
    _touch(cache, *[f"{n}_{d}.pkl" for n in stems for d in _KEPT_DATES + _STALE_DATES])
    _quiet(sched).prune_group_caches()
    for stem in stems:
        assert not (cache / f"{stem}_2026-09-01.pkl").exists(), stem


def test_wave3_caches_are_pruned_and_a_whole_pass_reaches_it(sched, tmp_path):
    cache = tmp_path / "cache"
    stems = ("l15_events", "l16_dividends")
    _touch(cache, *[f"{n}_{d}.pkl" for n in stems for d in _KEPT_DATES + _STALE_DATES])
    _quiet(sched).run_pass()
    for stem in stems:
        left = sorted(p.name for p in cache.glob(f"{stem}_*.pkl"))
        assert left == [f"{stem}_{d}.pkl" for d in _KEPT_DATES], stem


def test_l15_never_prunes_the_l13_cache_it_only_reads(sched, tmp_path):
    """L15 lists L13's cache as a peer. L13's record is unreadable here, so its files must all stay."""
    cache = tmp_path / "cache"
    _touch(cache, *[f"{n}_{d}.pkl" for n in ("l13_events", "l15_events") for d in _KEPT_DATES + _STALE_DATES])
    s = _quiet(sched)
    s.studies_dir.mkdir(parents=True, exist_ok=True)
    s.coverage_path("l13").write_text("{not json")
    s.prune_group_caches()
    assert all((cache / f"l13_events_{d}.pkl").exists() for d in _KEPT_DATES + _STALE_DATES)
    assert not (cache / "l15_events_2026-09-01.pkl").exists()


def test_the_cache_of_a_refused_coverages_pinned_end_is_kept(sched, tmp_path):
    cache = tmp_path / "cache"
    _touch(cache, *[f"l16_dividends_{d}.pkl" for d in _KEPT_DATES + _STALE_DATES])
    s = _quiet(sched)
    s.studies_dir.mkdir(parents=True, exist_ok=True)
    s.coverage_pending_path("l16").write_text(json.dumps({"end": "2026-09-02"}))
    s.prune_group_caches()
    assert (cache / "l16_dividends_2026-09-02.pkl").exists()
    assert not (cache / "l16_dividends_2026-09-01.pkl").exists()


# -- the sleeve stage goes before the reads (a slow read cost six sleeves a mark on 2026-12-23) -------

def _ordered(sched, order, fail_reads=False):
    def runner(argv):
        order.append("read")
        if fail_reads:
            raise RuntimeError("slow or broken read")
        return sched["runner"](argv)

    def stage(s):
        order.append("sleeves")
        return [le.Event("stops_not_current", "lab", "no mark"), le.Event("decided", "x", f"run {order.count('sleeves')}")]

    return runner, stage


def test_the_sleeve_stage_runs_before_any_read_even_when_the_reads_fail(sched):
    order = []
    runner, stage = _ordered(sched, order, fail_reads=True)
    sched["make"](runner=runner, sleeve_stage=stage).run_pass()
    assert order[0] == "sleeves" and "read" in order
    assert order.count("sleeves") == 1                                 # nothing froze: no second run


def test_a_pass_that_freezes_a_read_runs_the_stage_again_and_repeats_no_event(sched):
    order = []
    runner, stage = _ordered(sched, order)
    events = sched["make"](runner=runner, sleeve_stage=stage).run_pass()
    assert order[0] == order[-1] == "sleeves" and order.count("sleeves") == 2
    mine = [e for e in events if e.study == "sleeves"]
    assert [e.detail for e in mine] == ["lab: no mark", "x: run 1", "x: run 2"]
    order.clear()
    later = sched["make"](runner=runner, sleeve_stage=stage, now_utc=NOW + timedelta(days=30))
    later.freeze_read = lambda *a: False
    later.run_pass()
    assert order.count("sleeves") == 1
