"""Wave 3 (L14 to L16): nothing is frozen from degraded, short or changed inputs (2026-12-21).

A frozen coverage pass or read is never redone, so each case here must refuse and leave the
operator a way out: vendor rows that exist but cannot be used, a STOP counted on a short
universe, a read whose window, end or rows are not its frozen coverage's, one name whose fetch
fails for good, a refusal that repeats every night, a crash inside a loader, and a blank sector
cell. Synthetic data only: no network, no real bar, no real read. Panels and fakes are
``tests/test_lab_wave3_runners.py``'s.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import pandas as pd
import pytest

from data import sneqr_quality_facts as sneqr
from scripts import lab_backtest as bt
from scripts import lab_guards as lg
from scripts import lab_scheduler as ls
from tests import test_lab_wave3_runners as w3r
from tests.test_lab_backtest import FakeHarness
from tests.test_lab_scheduler import FakeRunner, _flag
from tests.test_lab_wave3_runners import END, NAMES, SECTORS, STUDIES, WAVE3, Rows, _cover, _dividends, _reports, _run

# Fixtures of the runners' tests, used here by name.
w3, small, few_draws, measured, admits = w3r.w3, w3r.small, w3r.few_draws, w3r.measured, w3r.admits

NIGHT = datetime(2007, 11, 2, 3, 0, tzinfo=timezone.utc)  # pins 2007-10-31 (END)
NEXT = NIGHT + timedelta(days=1)  # would pin 2007-11-01


def _night(n):
    return NIGHT + timedelta(days=n)


def _out(capsys):
    return json.loads(capsys.readouterr().out)


# ---------------------------------------------------------------------------
# 1. Rows that exist but cannot be used are refused, never judged
# ---------------------------------------------------------------------------

RENAMED_DATE = Rows(lambda s: [{"symbol": s, "exDate": r["date"], "dividend": 0.5} for r in _dividends(s)])
NULL_ACTUALS = Rows(lambda s: [{**r, "eps_actual": None} for r in _reports(s)])


@pytest.mark.parametrize("study,kw,needle", [
    ("l16", {"dividends_fetch": RENAMED_DATE}, "a regular ex-dividend date: 0.0%"),
    ("l15", {"events_fetch": NULL_ACTUALS}, "a usable earnings report: 0.0%"),
    ("l15", {"events_fetch": Rows(_reports, empty=NAMES[5:])}, "below the 50% sanity floor"),
    ("l16", {"dividends_fetch": Rows(_dividends, empty=NAMES[5:])}, "below the 25% sanity floor"),
    ("l14", {"sector_of": {"S00": "x"}}, "below the 60% sanity floor"),
    ("l14", {"sector_of": dict.fromkeys(NAMES, "x")}, "the same sector"),
])
def test_unusable_vendor_rows_refuse_the_coverage_pass(w3, small, capsys, study, kw, needle):
    assert _run(w3, study, "--coverage-only", **kw) == bt.FREEZE_REFUSED_EXIT
    out = _out(capsys)
    assert out["coverage_refused"] is True and "stop" not in out
    assert any(needle in r for r in out["reasons"]), out["reasons"]


def test_the_floors_are_far_below_real_levels_and_pass_a_plain_input(w3, small, capsys):
    assert {k: v[1] for k, v in bt.WAVE3_INPUT_FLOORS.items()} == {"l14": 0.60, "l15": 0.50, "l16": 0.25,
                                                                  "l18": 0.50, "l19": 0.50, "l20": 0.50}
    # A third of the names pay nothing, a quarter are unlabelled: ordinary, not refused.
    assert _run(w3, "l16", "--coverage-only", dividends_fetch=Rows(_dividends, empty=NAMES[::3])) == 0
    capsys.readouterr()
    assert _run(w3, "l14", "--coverage-only", sector_of={n: s for n, s in SECTORS.items() if n not in NAMES[::4]}) == 0


def test_the_share_is_over_member_months_not_names_ever_in():
    # One month's members all have a label; ten names that were each in for one early month do not.
    universe = {pd.Timestamp("2005-01-31") + pd.offsets.MonthEnd(i): ["A", "B", "C", f"X{i}"] for i in range(10)}
    ever = {m for names in universe.values() for m in names}
    have = {"A", "B", "C"}
    assert len(ever & have) / len(ever) < 0.25
    assert bt.mean_member_share(universe, have) == pytest.approx(0.75)
    assert bt.mean_member_share({}, have) is None


@pytest.mark.parametrize("n_usable,refused", [(60, False), (59, True)])
def test_a_share_at_the_floor_passes_and_just_below_is_refused(n_usable, refused):
    names = [f"N{i:03d}" for i in range(100)]
    u = {"calendar": pd.bdate_range("2004-01-02", periods=5), "members": names,
         "universe": {pd.Timestamp("2004-01-08"): names}}
    sectors = {n: f"sec{i % 2}" for i, n in enumerate(names[:n_usable])}
    got = bt.wave3_input_problems({}, u, "2004-01-01", sector_map={"n_symbols": len(sectors)}, study="l14",
                                  sector_of=sectors)
    assert bool(got) is refused


def test_a_read_on_a_degraded_sector_map_is_refused_before_any_book(w3, small, capsys, monkeypatch):
    _cover(w3, "l14")
    w3r._no_books(monkeypatch)
    few = {n: SECTORS[n] for n in NAMES[:6]}
    assert _run(w3, "l14", "--freeze", sector_of=few) == bt.FREEZE_REFUSED_EXIT
    out = _out(capsys)
    assert out["freeze_refused"] is True and "sanity floor" in out["reasons"][0]


# ---------------------------------------------------------------------------
# 2. A STOP counted on a short universe is held, not final
# ---------------------------------------------------------------------------

def _short_stop_runner(calls, short=200):
    rep = {"study": WAVE3["l14"], "universe": {"short_rebalances": short},
           "stop": {"triggered": True, "reasons": ["0 full calendar years"], "window_start": "2005-01-01"}}

    def runner(argv):
        calls.append(list(argv))
        print(json.dumps(rep))
        return 2 if short else 0

    return runner


def _holm(w3):
    return lg.guard_report(w3["out"], family="wave3")


def test_a_stop_on_a_short_universe_waits_for_release_short(w3, capsys):
    calls, pushes = [], []

    def ready(n):
        s = w3r._scheduler(w3, _short_stop_runner(calls), pushes, _night(n))
        got = s.coverage_ready("l14")
        return got, [e for e in s.events if e.kind in ("held", "stopped")]

    (end, why), events = ready(0)
    assert end is None and why == "short coverage held"
    assert [e.kind for e in events] == ["held"]
    assert "0 full calendar years" in events[0].detail and "--release-short l14" in events[0].detail
    assert lg.coverage_stop(w3["out"], WAVE3["l14"]) is None and "stopped" not in _holm(w3)
    log = w3["out"] / "lab_studies" / ls.LOG_FILE
    assert not log.exists() or "stopped" not in log.read_text()
    # By hand too: refused, but not as a final STOP.
    assert _run(w3, "l14", "--freeze", fetch=w3r.wx.raiser("bars were loaded")) == bt.FREEZE_REFUSED_EXIT
    assert "short universe" in capsys.readouterr().err
    ready(1)
    assert len([p for p in pushes if "held" in p[0]]) == 1  # one push, however many nights
    ls.release_short(w3["out"], "l14", _night(2))
    (end, why), events = ready(2)
    assert end is None and "STOP" in why and [e.kind for e in events] == ["stopped"]
    assert _holm(w3)["stopped"] == [WAVE3["l14"]] and len(calls) == 1


def test_a_stop_on_a_full_universe_is_final_at_once_and_an_unreadable_release_is_none(w3):
    s = w3r._scheduler(w3, _short_stop_runner([], short=0), [])
    assert s.coverage_ready("l14")[0] is None
    assert [e.kind for e in s.events if e.kind in ("held", "stopped")] == ["stopped"]
    rec = json.loads(s.coverage_path("l14").read_text())
    rec["short_rebalances"] = 3
    s.coverage_path("l14").write_text(json.dumps(rec))
    (s.studies_dir / ls.RELEASES_FILE).write_text("{not json")
    assert lg.coverage_stop(w3["out"], WAVE3["l14"]) is None


# ---------------------------------------------------------------------------
# 3. The read is held to its frozen coverage
# ---------------------------------------------------------------------------

def _edit_coverage(w3, study, edit):
    path = lg.coverage_path(w3["out"], WAVE3[study])
    rec = json.loads(path.read_text())
    edit(rec)
    path.write_text(json.dumps(rec))


@pytest.mark.parametrize("study", STUDIES)
@pytest.mark.parametrize("edit,needle", [
    (None, "no frozen coverage pass"),
    ("garbage", "unreadable"),
    (lambda r: r.pop("report"), "unreadable"),
    (lambda r: r["report"]["stop"].update(triggered=0), "no STOP verdict"),
    (lambda r: r["report"]["stop"].update(triggered=None), "no STOP verdict"),
    (lambda r: r["report"]["stop"].update(window_start=None), "no window start"),
    (lambda r: r["report"].update(study="l5_short_term_reversal"), "is l5_short_term_reversal's"),
])
def test_a_read_without_a_readable_coverage_that_did_not_stop_is_refused(w3, small, measured, capsys, study, edit,
                                                                         needle):
    if edit is not None:
        _cover(w3, study)
        if edit == "garbage":
            lg.coverage_path(w3["out"], WAVE3[study]).write_text("{")
        else:
            _edit_coverage(w3, study, edit)
    capsys.readouterr()
    assert _run(w3, study, "--freeze", fetch=w3r.wx.raiser("bars were loaded")) == bt.FREEZE_REFUSED_EXIT
    out = _out(capsys)
    assert len(out["reasons"]) == 1 and needle in out["reasons"][0], out["reasons"]
    assert not w3r._frozen(w3, study).exists()


def test_a_read_whose_window_moved_is_refused_before_any_book(w3, small, measured, capsys, monkeypatch):
    # The reviewers' case: the read sees fewer early reports than the coverage did.
    start = _cover(w3, "l15")["stop"]["window_start"]
    late = Rows(lambda s: [x for x in _reports(s) if x["event_date"] > "2004-06-01"])
    w3r._no_books(monkeypatch)
    assert _run(w3, "l15", "--freeze", events_fetch=late) == bt.FREEZE_REFUSED_EXIT
    reasons = _out(capsys)["reasons"]
    assert any("window starts" in r and start in r for r in reasons), reasons
    assert not w3r._frozen(w3, "l15").exists()


def test_a_read_to_another_end_is_refused_before_any_vendor_request(w3, small, measured, capsys):
    _cover(w3, "l16")
    _edit_coverage(w3, "l16", lambda r: r["report"]["data"].update(end="2007-10-30"))
    capsys.readouterr()
    w3["dividends"].calls.clear()
    assert _run(w3, "l16", "--freeze") == bt.FREEZE_REFUSED_EXIT
    reasons = _out(capsys)["reasons"]
    assert "data to 2007-10-31, its frozen coverage to 2007-10-30" in reasons[0]
    assert w3["dividends"].calls == []


def _store(path, names, tag):
    path.write_text(json.dumps({"tag": tag}))
    return {n: {"fetched_on": END, "rows": [{**r, "source": tag} for r in _reports(n)]} for n in names}


@pytest.fixture()
def sources(monkeypatch, admits, tmp_path):
    """L13's cache holds S00, the reuse store S01, and S02 must be fetched."""
    from scripts import lab_sleeve_build as sb

    peer, own, store = tmp_path / "l13.pkl", tmp_path / "l15.pkl", tmp_path / "store.json"
    bt.load_l13_events(["S00"], END, fetch=Rows(_reports), cache=peer)
    state = {"store": _store(store, ["S01"], "coverage night")}
    monkeypatch.setattr(sb, "read_l7_store", lambda p: state["store"])
    monkeypatch.setattr(bt.lab_events, "l7_reuse_plan",
                        lambda todo, stored, end: ([s for s in todo if s in stored],
                                                   {s: "new" for s in todo if s not in stored}))
    return {"peer": peer, "own": own, "store": store, "state": state}


def test_the_coverage_pass_keeps_every_row_it_used_so_the_read_uses_the_same(sources):
    def load(fetch):
        return bt.load_l13_events(NAMES[:3], END, fetch=fetch, cache=sources["own"], store=sources["store"],
                                  study="l15", peer_cache=sources["peer"])

    first = load(Rows(_reports))
    assert first["stats"]["fetched"] == 1 and set(pd.read_pickle(sources["own"])["items"]) == set(NAMES[:3])
    # Between the two runs the store is refreshed and L13's file goes away.
    sources["state"]["store"] = _store(sources["store"], NAMES[:3], "read night")
    sources["peer"].unlink()
    again = Rows(_reports)
    second = load(again)
    assert again.calls == [] and second["rows"] == first["rows"]


def test_l13s_own_cache_still_holds_only_what_it_fetched(sources, tmp_path):
    cache = tmp_path / "l13_own.pkl"
    bt.load_l13_events(NAMES[1:3], END, fetch=Rows(_reports), cache=cache, store=sources["store"])
    assert set(pd.read_pickle(cache)["items"]) == {"S02"}


# ---------------------------------------------------------------------------
# 4. A name that fails for good: pinned end, one push a reason, operator release
# ---------------------------------------------------------------------------

def _real_runner(w3, calls=None, **kw):
    def runner(argv):
        if calls is not None:
            calls.append(list(argv))
        kwargs = {"fetch": w3["fetch"], "events_fetch": w3["events"], "dividends_fetch": w3["dividends"],
                  "sector_of": SECTORS, **kw}
        return bt.main(argv, harness_cls=FakeHarness, **kwargs)
    return runner


CASES = [("l15", "events", "events_fetch", _reports), ("l16", "dividends", "dividends_fetch", _dividends)]


@pytest.mark.parametrize("study,key,arg,make", CASES)
def test_a_refused_coverage_pins_its_end_and_retries_only_the_failures(w3, small, study, key, arg, make):
    calls, pushes = [], []

    def night(n, fail):
        rows = Rows(make, fail=fail)
        s = w3r._scheduler(w3, _real_runner(w3, calls, **{arg: rows}), pushes, _night(n))
        rec = s.coverage_record(study) or s.freeze_coverage(study)
        return s, rec, rows

    s, rec, rows = night(0, {"S03"})
    assert rec is None and set(rows.calls) >= {"S03", "S04"}
    err = [e for e in s.events if e.kind == "error"]
    assert len(err) == 1 and "S03" in err[0].detail and f"--release-failed {study}" in err[0].detail
    assert len(pushes) == 1 and "S03" in pushes[0][1]
    # The next night would pin another end: the pass keeps the old one, asks for S03 alone, and is quiet.
    s, rec, rows = night(1, {"S03"})
    assert rec is None and rows.calls == ["S03"] and _flag(calls[-1], "--end") == END
    assert len(pushes) == 1 and [e.push for e in s.events] == [False]
    assert json.loads(s.coverage_pending_path(study).read_text())["failed_symbols"] == {"S03": 2}
    # It answers: the coverage freezes on the pinned end and the pin is gone.
    s, rec, rows = night(2, set())
    assert rows.calls == ["S03"] and rec["end"] == END and not s.coverage_pending_path(study).exists()
    assert ls.Scheduler(output_dir=w3["out"], cache_dir=w3["tmp"], now_utc=NEXT).coverage_end(study) \
        == date(2007, 11, 1)


def test_each_distinct_set_of_reasons_is_pushed_once(w3):
    pushes = []
    s = w3r._scheduler(w3, None, pushes)
    for failed in (["A"], ["B"], ["A"], ["B"], ["A", "B"]):
        s.log_coverage_refused("l15", date(2007, 10, 31), {"reasons": ["events: some fetches failed"],
                                                           "failed_symbols": failed})
    assert [e.push for e in s.events] == [True, True, False, False, True] and len(pushes) == 3


def test_a_complete_but_unusable_download_is_asked_for_again_the_next_night(w3, small):
    # Pinning its end would read the same unusable rows from the dated cache for good.
    pushes, bad = [], Rows(lambda s: [{**r, "eps_actual": None} for r in _reports(s)])
    s = w3r._scheduler(w3, _real_runner(w3, events_fetch=bad), pushes, NIGHT)
    assert s.freeze_coverage("l15") is None and "sanity floor" in s.events[-1].detail
    assert s.coverage_pending_path("l15").exists() and len(pushes) == 1
    good = w3r._scheduler(w3, None, pushes, NEXT)
    assert good.coverage_end("l15") == date(2007, 11, 1)
    # Quiet the next night, also when the end and the measured share moved a little.
    for i, share in enumerate(("0.0%", "0.4%")):
        good.log_coverage_refused("l16", date(2007, 11, 1 + i), {"reasons": [f"a regular ex-dividend date: {share}"]})
    assert [e.push for e in good.events] == [True, False]


def test_a_coverage_whose_bars_stop_before_the_asked_session_is_refused(w3, small, capsys, monkeypatch):
    real = bt.load_bars
    monkeypatch.setattr(bt, "load_bars", lambda *a, **k: {**real(*a, **k), "end": "2007-10-30"})
    assert _run(w3, "l14", "--coverage-only") == bt.FREEZE_REFUSED_EXIT
    assert "bars end 2007-10-30" in _out(capsys)["reasons"][0]


def test_an_unreadable_pin_starts_again_and_a_dry_run_pins_nothing(w3):
    s = w3r._scheduler(w3, lambda argv: pytest.fail("a dry run ran"), [], NEXT, dry_run=True)
    s.freeze_coverage("l15")
    assert not s.coverage_pending_path("l15").exists()
    s.studies_dir.mkdir(parents=True, exist_ok=True)
    s.coverage_pending_path("l15").write_text("{")
    assert s.coverage_end("l15") == date(2007, 11, 1)


@pytest.mark.parametrize("study,key,arg,make", CASES)
def test_the_operator_releases_a_failed_name_which_both_passes_list(w3, small, measured, study, key, arg, make, capsys):
    calls, rows = [], Rows(make, fail={"S03"})
    runner = _real_runner(w3, calls, **{arg: rows})
    assert w3r._scheduler(w3, runner, [], NIGHT).freeze_coverage(study) is None

    def release(symbols):
        return ls.main(["--output-dir", str(w3["out"]), "--release-failed", study, "--symbols", symbols,
                        "--reason", "delisted"], now_utc=NEXT)

    path = w3["out"] / "lab_studies" / ls.FAILED_RELEASES_FILE
    for wrong in ("S04", "S03,S04", "NOPE", ""):
        assert release(wrong) == 1 and not path.exists()  # all or none
    assert "did not fail" in capsys.readouterr().err
    assert release("s03") == 0
    entry = json.loads(path.read_text())[study]
    assert entry["symbols"] == ["S03"] and entry["end"] == END and entry["log"][0]["reason"] == "delisted"

    rows.fail.clear()  # the vendor would answer now: the released name still counts as having no rows
    rows.calls.clear()
    s = w3r._scheduler(w3, runner, [], NEXT)
    rec = s.freeze_coverage(study)
    assert rows.calls == [] and rec["report"]["released_failed_symbols"] == ["S03"]
    # The coverage is frozen: refused even if the refused pass's record were still there.
    s.log_coverage_refused(study, date.fromisoformat(END), {"reasons": ["x"], "failed_symbols": ["S03"]})
    assert release("S03") == 1 and "already frozen" in capsys.readouterr().err
    assert s.freeze_read(study, date.fromisoformat(rec["end"]), None) is True
    read = json.loads(w3r._frozen(w3, study).read_text())
    assert read["released_failed_symbols"] == ["S03"] and rows.calls == []
    assert _flag(calls[-1], "--released-failed-symbols") == "S03"


def test_a_read_releases_exactly_its_coverages_names(w3, small, measured, capsys):
    _cover(w3, "l16")
    capsys.readouterr()
    assert _run(w3, "l16", "--freeze", "--released-failed-symbols", "S03") == bt.FREEZE_REFUSED_EXIT
    assert "releases S03, its frozen coverage none" in _out(capsys)["reasons"][0]


def test_a_name_that_did_not_fail_or_was_never_asked_for_is_not_released(w3, small, admits, capsys, monkeypatch):
    cache = w3["tmp"] / "own.pkl"
    # The vendor job's reservation covers two names: the rest were never requested.
    bars, job = w3r.Job(), w3r.Job(refuse_after=2)
    monkeypatch.setattr(w3r.fmp_usage, "admit",
                        lambda name, est, **k: job if "dividends" in name else bars)
    assert _run(w3, "l16", "--coverage-only", "--dividends-cache", str(cache),
                dividends_fetch=Rows(_dividends, fail={"S01"})) == bt.FREEZE_REFUSED_EXIT
    out = _out(capsys)
    assert out["failed_symbols"] == ["S01"] and "S05" in out["not_requested_symbols"]
    for sym, needle in (("S00", "did not fail"), ("NOPE", "not a universe member")):
        assert _run(w3, "l16", "--coverage-only", "--dividends-cache", str(cache), "--released-failed-symbols",
                    sym) == bt.FREEZE_REFUSED_EXIT
        assert needle in _out(capsys)["reasons"][0]
    assert _run(w3, "l14", "--coverage-only", "--released-failed-symbols", "S01") == 1


# ---------------------------------------------------------------------------
# 5. A refusal that repeats is not run every night
# ---------------------------------------------------------------------------

class Refuses:
    """A read refused for ``reasons`` each time it runs."""

    def __init__(self, reasons=("no finite one-sided p",)):
        self.reasons, self.runs = list(reasons), 0

    def __call__(self, argv):
        self.runs += 1
        print(json.dumps({"freeze_refused": True, "reasons": self.reasons}))
        return bt.FREEZE_REFUSED_EXIT


@pytest.fixture()
def nights(tmp_path):
    out, pushes, state = tmp_path / "out", [], {"n": 0, "rev": "abc"}

    def night(runner, study="l14", end=date(2026, 12, 18)):
        state["n"] += 1
        s = ls.Scheduler(output_dir=out, cache_dir=tmp_path / "cache", runner=runner, now_utc=_night(state["n"]),
                         notifier=lambda t, m, p: pushes.append(m), candidates_reader=lambda: ["AAA"],
                         revision=lambda: state["rev"])
        assert s.freeze_read(study, end, None) is False
        return s.events

    return {"night": night, "pushes": pushes, "state": state, "out": out, "cache": tmp_path / "cache"}


@pytest.mark.parametrize("study", ["l11", "l12", "l13", "l14", "l15", "l16"])
def test_the_same_refusal_twice_stops_the_nightly_rebuild_and_says_so_once(nights, study):
    r = Refuses()
    first, second = nights["night"](r, study), nights["night"](r, study)
    assert first[0].detail.endswith("nothing frozen, retried next pass")
    assert second[0].kind == "error" and f"--release-refused {study}" in second[0].detail
    for _ in range(3):
        later = nights["night"](r, study)
        assert [(e.kind, e.push) for e in later] == [("waiting", False)]
    assert r.runs == 2 and len(nights["pushes"]) == 2
    log = (nights["out"] / "lab_studies" / ls.LOG_FILE).read_text().splitlines()
    assert [json.loads(x)["trigger"] for x in log] == [f"{ls.file_name(study)} freeze refused"] * 2


def _new_revision(nights):
    nights["state"]["rev"] = "def"


def _new_rows(nights):
    nights["cache"].mkdir(exist_ok=True)
    (nights["cache"] / "l15_events_2026-12-18.pkl").write_bytes(b"other rows")


def _new_release_short(nights):
    ls.release_short(nights["out"], "l15", NIGHT)


def _release_refused(nights):
    argv = ["--output-dir", str(nights["out"]), "--release-refused", "l15"]
    assert ls.main(argv) == 0


@pytest.mark.parametrize("change", [_new_revision, _new_rows, _new_release_short, _release_refused])
def test_a_change_of_code_or_inputs_or_the_operator_runs_it_again(nights, change):
    r = Refuses()
    for _ in range(3):
        nights["night"](r, "l15")
    assert r.runs == 2
    change(nights)
    nights["night"](r, "l15")
    assert r.runs == 3


def test_new_reasons_another_end_or_an_unknown_revision_keep_retrying(nights):
    r = Refuses()
    for i in range(4):
        r.reasons = [f"reason {i}"]
        nights["night"](r)
    assert r.runs == 4
    for i in range(3):
        nights["night"](r, end=date(2026, 12, 10 + i))
    assert r.runs == 7
    nights["state"]["rev"] = None
    for _ in range(4):
        nights["night"](r)
    assert r.runs == 11


def test_a_failed_vendor_fetch_and_a_wave1_refusal_are_retried_every_night(nights):
    class Fetch(Refuses):
        def __call__(self, argv):
            self.runs += 1
            print(json.dumps({"freeze_refused": True, "fetch": {"events": {"requested": 9, "failed": 1}}}))
            return bt.FREEZE_REFUSED_EXIT

    vendor, wave1 = Fetch(), Refuses()
    for _ in range(4):
        nights["night"](vendor, "l15")
        nights["night"](wave1, "l5")
    assert vendor.runs == wave1.runs == 4


def test_a_read_that_freezes_clears_the_record(tmp_path):
    out = tmp_path / "out"
    s = ls.Scheduler(output_dir=out, cache_dir=tmp_path / "c", runner=FakeRunner(out), now_utc=NIGHT,
                     candidates_reader=lambda: ["AAA"], revision=lambda: "abc")
    s.count_refusal("l14", date(2026, 12, 18), ["x"])
    assert s.freeze_read("l14", date(2026, 12, 18), None) is True and not s.refused_path("l14").exists()


def test_the_code_revision_is_none_when_git_cannot_say(monkeypatch, tmp_path):
    monkeypatch.setattr(ls.bt, "REPO_ROOT", tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    assert ls.code_revision() is None


# ---------------------------------------------------------------------------
# 6. What was fetched survives a crash inside the loop
# ---------------------------------------------------------------------------

def _interrupted(make):
    rows = Rows(make)

    def fetch(sym, job=None):
        if sym == "S02":
            raise KeyboardInterrupt
        return rows(sym, job)

    return fetch


def test_an_escaping_exception_keeps_l16s_fetched_rows(admits, tmp_path):
    cache = tmp_path / "d.pkl"
    with pytest.raises(KeyboardInterrupt):
        bt.load_l16_dividends(NAMES[:4], END, fetch=_interrupted(_dividends), cache=cache)
    assert set(pd.read_pickle(cache)["items"]) == {"S00", "S01"} and admits["job"].closed == 1


def test_an_escaping_exception_keeps_every_row_l15_resolved(admits, tmp_path, monkeypatch):
    peer, own = tmp_path / "l13.pkl", tmp_path / "l15.pkl"
    bt.load_l13_events(["S05"], END, fetch=Rows(_reports), cache=peer)
    kw = {"cache": own, "study": "l15", "peer_cache": peer}
    with pytest.raises(KeyboardInterrupt):
        bt.load_l13_events(NAMES[:6], END, fetch=_interrupted(_reports), **kw)
    assert set(pd.read_pickle(own)["items"]) == {"S00", "S01", "S05"}
    # A save that fails too never hides the first exception.
    monkeypatch.setattr(bt, "_write_pickle_atomic", w3r.wx.raiser("disk full"))
    with pytest.raises(KeyboardInterrupt):
        bt.load_l13_events(NAMES[:4], END, fetch=_interrupted(_reports), cache=tmp_path / "x.pkl", study="l15")


# ---------------------------------------------------------------------------
# 7. A blank sector cell is not a label
# ---------------------------------------------------------------------------

def test_a_blank_sector_cell_is_unlabelled(monkeypatch):
    blank = pd.DataFrame({"symbol": ["AAA", "BBB", "CCC", None], "sector": ["Energy", None, "  ", "Energy"]})
    monkeypatch.setattr(sneqr.pd, "read_csv", lambda path: blank)
    assert sneqr.load_ticker_sectors() == {"AAA": "Energy"}


def test_the_checked_in_sector_map_is_unchanged():
    df = pd.read_csv(bt.SECTOR_CSV)
    before = dict(zip(df["symbol"].astype(str), df["sector"].astype(str)))
    after = sneqr.load_ticker_sectors()
    assert after == before and list(after) == list(before) and len(after) > 400
