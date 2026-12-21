"""scripts/lab_grades_coverage.py: research-only FMP /grades coverage check.

All network is mocked: ``fetch`` is injected and ``fmp_usage.admit`` is patched.
"""
from __future__ import annotations

import gzip
import json
from datetime import date
from pathlib import Path

import pytest

from scripts import lab_grades_coverage as lg


def _row(sym, d, action="upgrade", co="GS", prev="Hold", new="Buy"):
    return {"symbol": sym, "date": d, "gradingCompany": co, "previousGrade": prev,
            "newGrade": new, "action": action}


class FakeJob:
    metered = True

    def __init__(self, refuse_after=None):
        self.closed = False
        self.calls = 0
        self.refuse_after = refuse_after

    def describe(self):
        return "fake job"

    def require_complete(self):
        return self

    def request_refusal(self):
        if self.refuse_after is not None and self.calls >= self.refuse_after:
            return "reservation used"
        return None

    def close(self):
        self.closed = True


@pytest.fixture
def env(tmp_path, monkeypatch):
    cand = tmp_path / "cand.txt"
    cand.write_text("AAA\nBBB # comment\nCCC\nDDD\n")
    snaps = tmp_path / "snaps"
    admits = []
    jobs = []

    def fake_admit(symbols, force=False):
        admits.append(list(symbols))
        job = FakeJob()
        jobs.append(job)
        return job

    monkeypatch.setattr(lg, "admit_job", fake_admit)
    return {"cand": cand, "snaps": snaps, "admits": admits, "jobs": jobs}


def _args(env, *extra):
    return ["--candidates-file", str(env["cand"]), "--snapshot-dir", str(env["snaps"]), *extra]


def _fetcher(payloads, log=None):
    def fetch(sym, job=None):
        if log is not None:
            log.append(sym)
        v = payloads[sym]
        if isinstance(v, Exception):
            raise v
        return v
    return fetch


PAYLOADS = {
    "AAA": [_row("AAA", "2013-05-01"), _row("AAA", "2013-06-01", "downgrade"),
            _row("AAA", "2014-01-02", "maintain"), "junk"],
    "BBB": [_row("BBB", "2013-07-01"), {"symbol": "BBB", "date": None, "action": "upgrade"}],
    "CCC": [],
    "DDD": RuntimeError("boom"),
}


def test_parsing_and_clean_rows():
    assert lg.parse_event_date("2013-05-01T00:00:00") == date(2013, 5, 1)
    assert lg.parse_event_date("bad") is None and lg.parse_event_date(None) is None
    assert lg.clean_rows({"error": 1}, "X") is None
    assert lg.clean_rows([], "X") == []
    rows = lg.clean_rows([{"date": "2020-01-01", "action": "Upgrade"}, 5], "X")
    assert rows[0]["symbol"] == "X" and len(rows) == 1


def test_per_year_counts_and_statuses(env, capsys):
    rc = lg.main(_args(env, "--json"), fetch=_fetcher(PAYLOADS), today=date(2026, 12, 21))
    assert rc == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["status_counts"] == {"ok": 2, "empty": 1, "fetch_failed": 1, "not_fetched": 0}
    by = {y["year"]: y for y in rep["years"]}
    assert by[2013]["events"] == 3 and by[2013]["upgrades"] == 2 and by[2013]["downgrades"] == 1
    assert by[2013]["names_with_event"] == 2
    assert by[2014]["events"] == 1 and by[2014]["upgrades"] == 0
    assert rep["undated_rows"] == 1
    assert rep["earliest_event"] == "2013-05-01"
    assert rep["per_name"]["AAA"]["earliest"] == "2013-05-01"
    assert rep["per_name"]["CCC"]["earliest"] is None


def test_failed_and_empty_never_count_as_zero_coverage(env, capsys):
    lg.main(_args(env, "--json"), fetch=_fetcher(PAYLOADS), today=date(2026, 12, 21))
    rep = json.loads(capsys.readouterr().out)
    assert rep["per_name"]["DDD"]["status"] == "fetch_failed"
    assert rep["per_name"]["CCC"]["status"] == "empty"
    assert rep["universe_size"] == 4 and rep["readable_names"] == 3
    assert rep["unavailable_names"] == ["DDD"]
    y = {y["year"]: y for y in rep["years"]}[2013]
    assert y["share_of_universe"] == 0.5          # 2 of 4
    assert y["share_of_readable"] == round(2 / 3, 4)  # failed name left out of the base


def test_non_list_payload_is_fetch_failed_not_empty():
    out = lg.fetch_grades(["X"], _fetcher({"X": {"Error Message": "nope"}}))
    assert out["X"]["status"] == "fetch_failed"


def test_all_failed_exit_1(env, capsys):
    bad = {k: RuntimeError("x") for k in PAYLOADS}
    assert lg.main(_args(env), fetch=_fetcher(bad), today=date(2026, 12, 21)) == 1


def test_skipped_request_stops_remaining_as_not_fetched():
    from data.fmp_client import FMPRequestSkipped

    out = lg.fetch_grades(["A", "B", "C"], _fetcher({"A": [_row("A", "2020-01-01")],
                                                      "B": FMPRequestSkipped("no key", "no_api_key"),
                                                      "C": []}))
    assert [out[s]["status"] for s in "ABC"] == ["ok", "not_fetched", "not_fetched"]


def test_job_refusal_midway_marks_rest_not_fetched():
    job = FakeJob(refuse_after=1)

    def fetch(sym, job=None):
        job.calls += 1
        return [_row(sym, "2020-01-01")]

    out = lg.fetch_grades(["A", "B", "C"], fetch, job=job)
    assert [out[s]["status"] for s in "ABC"] == ["ok", "not_fetched", "not_fetched"]


def test_admission_refusal_exit_75_and_no_fetch(env, monkeypatch, capsys):
    from data.fmp_usage import NotAdmitted

    class Refused:
        requested = ["AAA"]
        reason = "budget"

        def describe(self):
            return "refused"

    def refuse(symbols, force=False):
        raise NotAdmitted(Refused())

    monkeypatch.setattr(lg, "admit_job", refuse)
    log = []
    rc = lg.main(_args(env), fetch=_fetcher(PAYLOADS, log), today=date(2026, 12, 21))
    assert rc == 75 and log == []
    assert not list(Path(env["snaps"]).glob("*")) if Path(env["snaps"]).exists() else True


def test_admit_job_requires_whole_list(monkeypatch):
    from data import fmp_usage

    seen = {}

    class J:
        def describe(self):
            return "d"

        def require_complete(self):
            seen["complete"] = True
            return self

    def fake(name, est, refetch_allowance_mb, force):
        seen.update(name=name, n=len(est), force=force)
        return J()

    monkeypatch.setattr(fmp_usage, "admit", fake)
    lg.admit_job(["A", "B"], force=True)
    assert seen == {"complete": True, "name": "lab_grades_coverage", "n": 2, "force": True}


def test_job_closed_and_snapshot_written(env):
    log = []
    lg.main(_args(env), fetch=_fetcher(PAYLOADS, log), today=date(2026, 12, 21))
    assert log == ["AAA", "BBB", "CCC", "DDD"]
    p = lg.snapshot_path(env["snaps"], "2026-12-21", None)
    snap = lg.load_snapshot(p)
    assert env["jobs"][0].closed
    assert snap["names"]["AAA"]["status"] == "ok" and snap["universe"] == ["AAA", "BBB", "CCC", "DDD"]


def test_same_day_snapshot_reused_no_admit_no_fetch(env):
    lg.main(_args(env), fetch=_fetcher(PAYLOADS), today=date(2026, 12, 21))
    assert len(env["admits"]) == 1
    log = []
    rc = lg.main(_args(env), fetch=_fetcher(PAYLOADS, log), today=date(2026, 12, 21))
    assert rc == 0 and log == [] and len(env["admits"]) == 1


def test_next_day_refetches_and_limit_has_own_file(env):
    lg.main(_args(env), fetch=_fetcher(PAYLOADS), today=date(2026, 12, 21))
    log = []
    lg.main(_args(env), fetch=_fetcher(PAYLOADS, log), today=date(2026, 12, 22))
    assert len(log) == 4
    log2 = []
    lg.main(_args(env, "--limit", "2"), fetch=_fetcher(PAYLOADS, log2), today=date(2026, 12, 22))
    assert log2 == ["AAA", "BBB"]
    assert lg.snapshot_path(env["snaps"], "2026-12-22", 2).exists()
    assert lg.snapshot_path(env["snaps"], "2026-12-22", None).exists()


def test_dry_run_touches_nothing(env, capsys):
    log = []
    rc = lg.main(_args(env, "--dry-run", "--json"), fetch=_fetcher(PAYLOADS, log), today=date(2026, 12, 21))
    plan = json.loads(capsys.readouterr().out)
    assert rc == 0 and log == [] and env["admits"] == []
    assert plan["calls"] == 4 and plan["snapshot_reused"] is False
    assert not Path(env["snaps"]).exists()


def test_missing_candidates_file_exit_1(tmp_path):
    assert lg.main(["--candidates-file", str(tmp_path / "nope.txt"),
                    "--snapshot-dir", str(tmp_path)], fetch=_fetcher({})) == 1


def _snap(day, names):
    return {"date": day, "universe": list(names), "names": names}


def _ok(*rows):
    return {"status": "ok", "rows": list(rows)}


def test_diff_counts_backfilled_history():
    old = _snap("2026-12-21", {"A": _ok(_row("A", "2020-01-01")),
                               "B": _ok(_row("B", "2021-01-01")),
                               "F": {"status": "fetch_failed", "rows": []}})
    new = _snap("2027-01-20", {
        "A": _ok(_row("A", "2020-01-01"), _row("A", "2019-05-05"), _row("A", "2027-01-10")),
        "B": _ok(_row("B", "2021-01-01")),
        "F": _ok(_row("F", "2018-01-01")),
    })
    d = lg.diff_snapshots(old, new)
    assert d["gap_days"] == 30
    assert d["backfilled_events"] == 1          # A 2019-05-05 only; 2027 event is after the old date
    assert d["events_before_old_date_in_new"] == 3
    assert d["backfilled_by_year"] == {"2019": 1}
    assert d["names_skipped"] == ["F"]          # failed in old: not read as "no back-fill"
    assert d["names_compared"] == 2 and d["removed_events"] == 0
    assert "cannot prove point-in-time" in d["note"]


def test_diff_counts_removed_and_zero_case():
    old = _snap("2026-12-21", {"A": _ok(_row("A", "2020-01-01"))})
    new = _snap("2027-01-20", {"A": _ok(_row("A", "2020-02-02"))})
    d = lg.diff_snapshots(old, new)
    assert d["backfilled_events"] == 1 and d["removed_events"] == 1
    same = lg.diff_snapshots(old, _snap("2027-01-20", {"A": _ok(_row("A", "2020-01-01"))}))
    assert same["backfilled_events"] == 0


def test_diff_cli_and_report_says_one_snapshot_is_not_proof(env, capsys):
    lg.main(_args(env), fetch=_fetcher(PAYLOADS), today=date(2026, 12, 21))
    capsys.readouterr()
    old = lg.snapshot_path(env["snaps"], "2026-12-21", None)
    lg.main(_args(env), fetch=_fetcher(PAYLOADS), today=date(2026, 12, 28))
    out = capsys.readouterr().out
    assert "cannot prove point-in-time" in out
    rc = lg.main(["--snapshot-dir", str(env["snaps"]), "--diff", str(old), "--json"])
    d = json.loads(capsys.readouterr().out)
    assert rc == 0 and d["backfilled_events"] == 0 and d["gap_days"] == 7


def test_diff_rejects_unreadable_or_not_newer(env, tmp_path, capsys):
    assert lg.main(["--snapshot-dir", str(tmp_path), "--diff", str(tmp_path / "x.json.gz")]) == 1
    lg.main(_args(env), fetch=_fetcher(PAYLOADS), today=date(2026, 12, 21))
    p = lg.snapshot_path(env["snaps"], "2026-12-21", None)
    assert lg.main(["--snapshot-dir", str(env["snaps"]), "--diff", str(p)]) == 1


def test_corrupt_snapshot_is_not_reused(env):
    p = lg.snapshot_path(env["snaps"], "2026-12-21", None)
    p.parent.mkdir(parents=True)
    with gzip.open(p, "wt") as fh:
        fh.write("not json")
    log = []
    lg.main(_args(env), fetch=_fetcher(PAYLOADS, log), today=date(2026, 12, 21))
    assert len(log) == 4
