"""Tests for ``pilots/testing_health.py`` (``GET /system/testing-health``).

Covers the nightly-CI ``last_status`` states (exit 0 / non-zero / deferred /
malformed / missing), the log-outside-the-directory guard, the local_ci.py summary
parse, an in-progress run, the lab scheduler's last-pass record (missing, corrupt,
redaction of blinded event text, the guard-log fallback that reads only ``at``), the
experiment steps of the last cycle, the batch-review doc parse (real batch review 13,
the footer, a missing doc) and that nothing raises. The real wrapper's output format is
pinned separately in ``tests/test_nightly_local_ci_schedule.py``.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from pilots import testing_health as th

NOW = datetime(2026, 11, 30, 15, 0, tzinfo=timezone.utc)

SUMMARY_FAIL = (
    "== summary\n"
    "   tested: abc1234 (main)\n"
    "   nightly  FAIL      9000.5s  exit 1\n"
    "   other    PASS         1.0s\n"
    "== FAILED: nightly\n"
)
SUMMARY_PASS = "== summary\n   nightly  PASS      12.0s\n== all selected steps passed\n"


def _ci_dir(root: Path) -> Path:
    d = root / "logs" / "nightly_ci"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _write_run(root: Path, code: str, log_text: str = "", *, stamp: str = "20261129_203000",
               log_path: Path | None = None) -> Path:
    d = _ci_dir(root)
    log = log_path or d / f"nightly_ci_{stamp}.log"
    if log_path is None:
        log.write_text("nightly local CI: start\n" + log_text + f"\nnightly local CI: end x exit={code}\n")
    (d / "last_status").write_text(f"{stamp} exit={code} log={log}\n")
    return log


# ---------------------------------------------------------------------------
# nightly CI
# ---------------------------------------------------------------------------

def test_exit_zero_is_ok_and_passed(tmp_path):
    _write_run(tmp_path, "0", SUMMARY_PASS)
    block, src = th.nightly_ci(tmp_path)
    assert src == {"ok": True, "reason": None}
    assert block["state"] == "ok" and block["result"] == "passed" and block["exit_code"] == 0
    assert block["stamp_local"] == "2026-11-29T20:30:00"
    assert block["failed_steps"] == [] and block["steps"] == [{"id": "nightly", "status": "PASS"}]
    assert block["log_name"] == "nightly_ci_20261129_203000.log"
    assert block["in_progress"] is False and block["reason"] is None


def test_exit_two_is_bad_with_failed_steps(tmp_path):
    _write_run(tmp_path, "2", SUMMARY_FAIL)
    block, _ = th.nightly_ci(tmp_path)
    assert block["state"] == "bad" and block["result"] == "failed" and block["exit_code"] == 2
    assert block["failed_steps"] == ["nightly"]
    assert block["steps"] == [{"id": "nightly", "status": "FAIL"}, {"id": "other", "status": "PASS"}]
    assert "exited 2" in block["reason"]


def test_deferred_is_a_warning_never_green(tmp_path):
    _write_run(tmp_path, "deferred", "nothing ran")
    block, _ = th.nightly_ci(tmp_path)
    assert block["state"] == "warn" and block["result"] == "deferred"
    assert block["exit_code"] is None and block["failed_steps"] is None
    assert "nothing ran" in block["reason"]


def test_malformed_last_status_is_unknown(tmp_path):
    (_ci_dir(tmp_path) / "last_status").write_text("garbage line\n")
    block, src = th.nightly_ci(tmp_path)
    assert block["state"] == "unknown" and block["result"] == "unknown"
    assert block["reason"] == "last_status is malformed" and src["ok"] is False
    assert block["exit_code"] is None


def test_missing_last_status_is_unknown_with_reason(tmp_path):
    block, src = th.nightly_ci(tmp_path)
    assert block["state"] == "unknown" and block["exit_code"] is None and block["age_hours"] is None
    assert "not found" in block["reason"] and src["ok"] is False


def test_a_log_outside_the_directory_is_never_read(tmp_path):
    outside = tmp_path / "elsewhere.log"
    outside.write_text(SUMMARY_FAIL)
    _write_run(tmp_path, "1", log_path=outside)
    block, _ = th.nightly_ci(tmp_path)
    assert block["state"] == "bad" and block["log_name"] is None
    assert block["failed_steps"] is None and block["steps"] is None
    assert "not inside logs/nightly_ci" in block["reason"]


def test_a_symlink_escaping_the_directory_is_never_read(tmp_path):
    outside = tmp_path / "secret.log"
    outside.write_text(SUMMARY_FAIL)
    link = _ci_dir(tmp_path) / "nightly_ci_20261129_203000.log"
    os.symlink(outside, link)
    _write_run(tmp_path, "1", log_path=link)
    block, _ = th.nightly_ci(tmp_path)
    assert block["log_name"] is None and block["failed_steps"] is None


def test_a_stale_pass_is_not_green(tmp_path):
    _write_run(tmp_path, "0", SUMMARY_PASS)
    old = time.time() - 50 * 3600
    os.utime(_ci_dir(tmp_path) / "last_status", (old, old))
    block, _ = th.nightly_ci(tmp_path)
    assert block["state"] == "warn" and block["result"] == "passed" and "h ago" in block["reason"]


def test_in_progress_when_a_newer_log_has_no_end_line(tmp_path):
    _write_run(tmp_path, "0", SUMMARY_PASS)
    old = time.time() - 3600
    os.utime(_ci_dir(tmp_path) / "last_status", (old, old))
    (_ci_dir(tmp_path) / "nightly_ci_20261130_203000.log").write_text("nightly local CI: start\n")
    block, _ = th.nightly_ci(tmp_path)
    assert block["in_progress"] is True
    assert block["state"] == "ok"      # the last finished run is still what the dot shows


def test_parse_summary_variants():
    assert th.parse_summary("no summary here") is None
    assert th.parse_summary(SUMMARY_PASS)["failed_steps"] == []
    cut = "== summary\n   nightly  ERROR      5.0s  aborted to protect the machine\n"
    assert th.parse_summary(cut) == {"steps": [{"id": "nightly", "status": "ERROR"}], "failed_steps": ["nightly"], "head": None}
    two = SUMMARY_FAIL + "\n" + SUMMARY_PASS          # the LAST block wins
    assert th.parse_summary(two)["failed_steps"] == []


def test_parse_last_status():
    assert th.parse_last_status("20261129_203000 exit=0 log=/x/y.log") == {
        "stamp_local": "2026-11-29T20:30:00", "exit": "0", "log": "/x/y.log"}
    assert th.parse_last_status("20261399_203000 exit=0 log=/x") is None   # impossible date
    assert th.parse_last_status("20261129_203000 exit=maybe log=/x") is None


# ---------------------------------------------------------------------------
# lab scheduler
# ---------------------------------------------------------------------------

LEAKS = ("+3.21%", "p=0.04", "-27.4%", "0.0123", "0.0789", "101234.5", "d_t mean", "secret_path_marker")


def _write_pass(out: Path, events, *, exit_code=0, finished=NOW - timedelta(hours=10)):
    d = out / "lab_studies"
    d.mkdir(parents=True, exist_ok=True)
    rec = {"started_at": (finished - timedelta(minutes=5)).isoformat(), "finished_at": finished.isoformat(),
           "exit_code": exit_code, "events": events}
    (d / th.LAST_PASS_FILE).write_text(json.dumps(rec))


def _ev(study, kind, detail, path=None):
    return {"study": study, "kind": kind, "detail": detail, "path": path}


def test_scheduler_record_missing_is_unknown(tmp_path):
    block, src = th.lab_scheduler(tmp_path, NOW)
    assert block["state"] == "unknown" and block["exit_code"] is None and block["counts"] == {}
    assert "no last-pass record" in block["reason"] and src["ok"] is False


def test_scheduler_record_corrupt_is_unknown(tmp_path):
    (tmp_path / "lab_studies").mkdir()
    (tmp_path / "lab_studies" / th.LAST_PASS_FILE).write_text("{not json")
    block, src = th.lab_scheduler(tmp_path, NOW)
    assert block["state"] == "unknown" and "unreadable" in block["reason"] and src["ok"] is False


def test_scheduler_ok_with_waiting_counts(tmp_path):
    _write_pass(tmp_path, [_ev(f"l{i}", "waiting", "coverage not frozen") for i in range(6)])
    block, src = th.lab_scheduler(tmp_path, NOW)
    assert block["state"] == "ok" and block["counts"] == {"waiting": 6} and block["attention"] == []
    assert block["age_hours"] == 10.0 and block["exit_code"] == 0 and src["ok"] is True


def test_scheduler_held_and_error(tmp_path):
    _write_pass(tmp_path, [_ev("l5", "held", "coverage frozen (end 2026-11-27, 3 rebalances short of 500)"),
                           _ev("l7", "error", "coverage pass failed (exit 2); retried next pass")], exit_code=1)
    block, _ = th.lab_scheduler(tmp_path, NOW)
    assert block["state"] == "bad"
    assert block["attention"] == [
        {"study": "l5", "kind": "held", "detail": "coverage frozen (end 2026-11-27, 3 rebalances short of 500)"},
        {"study": "l7", "kind": "error", "detail": "coverage pass failed (exit 2); retried next pass"}]


def test_scheduler_stale_pass_is_a_warning(tmp_path):
    _write_pass(tmp_path, [], finished=NOW - timedelta(days=5))
    block, _ = th.lab_scheduler(tmp_path, NOW)
    assert block["state"] == "warn" and "h ago" in block["reason"]


def test_blinded_event_text_never_leaves(tmp_path):
    """read_frozen / guards / lottery_frozen / sleeves_* carry returns, p-values and
    drawdowns in their detail: counted, never copied."""
    _write_pass(tmp_path, [
        _ev("l5", "read_frozen", "d_t mean +3.21%/yr, one-sided p=0.04, n 4000", "secret_path_marker/a.json"),
        _ev("l5", "guards", "Holm pass p=0.0123; draft dated note written", "secret_path_marker/n.md"),
        _ev("l9", "lottery_frozen", "L9 read 0.0789"),
        _ev("sleeves", "sleeves_paused", "lab/l5/b: PAUSED on 2026-11-28: drawdown -27.4% beyond -25%"),
        _ev("sleeves", "sleeves_marks", "lab/l5/b NAV 101234.5"),
    ])
    gl = tmp_path / "lab_studies" / th.GUARDS_LOG_FILE
    gl.write_text(json.dumps({"at": "2026-11-29T07:31:00+00:00", "trigger": "l5 frozen",
                              "guards": {"groups": {"l5": {"holm": {"p": 0.0789}}}}}) + "\n")
    block, _ = th.lab_scheduler(tmp_path, NOW)
    assert block["counts"] == {"read_frozen": 1, "guards": 1, "lottery_frozen": 1, "sleeves_paused": 1,
                               "sleeves_marks": 1}
    assert block["attention"] == [{"study": "sleeves", "kind": "sleeves_paused", "detail": None}]
    assert block["state"] == "warn"
    assert block["guards_log_last_at"] == "2026-11-29T07:31:00+00:00"
    text = json.dumps(block)
    for leak in LEAKS:
        assert leak not in text, leak


def test_the_whole_payload_never_carries_blinded_text(tmp_path, monkeypatch):
    _write_pass(tmp_path / "out", [
        _ev("l5", "read_frozen", "d_t mean +3.21%/yr, one-sided p=0.04"),
        _ev("sleeves", "sleeves_paused", "lab/l5/b: drawdown -27.4%"),
    ])
    monkeypatch.setattr("pilots.readiness.cached_readiness", lambda: {"freeze": {"available": False,
                                                                                  "reason": "x"}})
    payload = th.compute_testing_health(data_root=tmp_path, output_dir=tmp_path / "out",
                                        docs_dir=tmp_path / "docs", now=NOW)
    text = json.dumps(payload)
    for leak in ("+3.21%", "p=0.04", "-27.4%"):
        assert leak not in text


def test_guards_log_fallback_reads_only_at(tmp_path):
    d = tmp_path / "lab_studies"
    d.mkdir()
    (d / th.GUARDS_LOG_FILE).write_text(
        json.dumps({"at": "2026-11-28T07:31:00+00:00", "trigger": "x", "guards": {"p": 0.0123}}) + "\n"
        + json.dumps({"at": "2026-11-29T07:31:00+00:00", "trigger": "l5 frozen", "guards": {"p": 0.0789}})
        + "\n")
    block, _ = th.lab_scheduler(tmp_path, NOW)
    assert block["guards_log_last_at"] == "2026-11-29T07:31:00+00:00"
    assert block["state"] == "unknown"
    text = json.dumps(block)
    assert "0.0789" not in text and "l5 frozen" not in text


def test_summarize_events_tolerates_junk():
    counts, attention = th.summarize_events([None, 3, {"kind": "Robert'); DROP"}, {"kind": "error"}])
    assert counts == {"other": 1, "error": 1}
    assert attention == [{"study": "unknown", "kind": "error", "detail": None}]
    assert th.summarize_events("nope") == ({}, [])


# ---------------------------------------------------------------------------
# track record / experiment steps
# ---------------------------------------------------------------------------

def test_track_record_from_cached_readiness(monkeypatch):
    freeze = {"available": True, "closed_pipeline_trades": 38, "target_trades": 50,
              "open_pipeline_positions": ["AAA", "BBB"],
              "kelly_pace": {"status": "projected", "projected_date": "2027-01-15"}}
    monkeypatch.setattr("pilots.readiness.cached_readiness", lambda: {"freeze": freeze})
    block, src = th.track_record()
    assert block == {"closed": 38, "target": 50, "open": 2, "kelly_projected_date": "2027-01-15", "reason": None}
    assert src["ok"] is True


def test_track_record_unavailable(monkeypatch):
    monkeypatch.setattr("pilots.readiness.cached_readiness",
                        lambda: {"freeze": {"available": False, "reason": "db locked"}})
    block, src = th.track_record()
    assert block["closed"] is None and block["target"] is None and block["reason"] == "db locked"
    assert src["ok"] is False


def test_track_record_open_read_failed_is_null(monkeypatch):
    freeze = {"available": True, "closed_pipeline_trades": 0, "target_trades": 50,
              "open_pipeline_positions": None, "open_positions_error": "store down",
              "kelly_pace": {"status": "unavailable", "projected_date": None}}
    monkeypatch.setattr("pilots.readiness.cached_readiness", lambda: {"freeze": freeze})
    block, _ = th.track_record()
    assert block["closed"] == 0 and block["open"] is None and block["kelly_projected_date"] is None
    assert block["reason"] == "store down"


def test_experiment_steps_from_the_last_cycle(tmp_path):
    steps = [{"index": i, "name": n, "status": s, "error": e} for i, (n, s, e) in enumerate([
        ("data", "ran", None), ("rule_shadow", "ran", None), ("forward_test", "failed", "boom"),
        ("module_sleeves", "skipped", None), ("lab_sleeves", "timed_out", None)])]
    (tmp_path / "cycle_steps.json").write_text(json.dumps(
        {"steps": steps, "cycle_finished_at": "2026-11-30T14:00:00+00:00"}))
    block, src = th.experiment_steps(tmp_path)
    assert block["available"] is True and block["cycle_finished_at"] == "2026-11-30T14:00:00+00:00"
    assert [s["name"] for s in block["steps"]] == ["rule_shadow", "forward_test", "module_sleeves", "lab_sleeves"]
    assert block["steps"][1] == {"name": "forward_test", "status": "failed", "error": "boom"}


def test_experiment_steps_missing_record(tmp_path):
    block, src = th.experiment_steps(tmp_path)
    assert block["available"] is False and block["steps"] == [] and block["reason"] and src["ok"] is False


# ---------------------------------------------------------------------------
# batch review
# ---------------------------------------------------------------------------

def test_batch_review_reads_the_real_doc_13():
    """Pinned to the real docs/known_issues/batch_review_13_fixes_2026_11.md: H1 date,
    "raised 19 findings" (split across a line break), 18 distinct br ids (br015 is
    fixed elsewhere and only named in prose), no footer yet."""
    real = Path(th.__file__).resolve().parent.parent / "docs" / "known_issues"
    doc13 = (real / "batch_review_13_fixes_2026_11.md").read_text(encoding="utf-8")
    import shutil
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        shutil.copy2(real / "batch_review_13_fixes_2026_11.md", Path(td))
        block, src = th.batch_review(Path(td))
    assert src["ok"] is True and block["available"] is True
    assert block["number"] == 13 and block["date"] == "2026-11-30"
    assert block["findings_raised"] == 19 and block["findings_listed"] == 18
    if "batch-review:" not in doc13:
        assert block["open"] is None and block["open_reason"] == th.NO_FOOTER_REASON


def test_batch_review_picks_the_newest_and_reads_the_footer(tmp_path):
    (tmp_path / "batch_review_9_fixes_2026_10.md").write_text("# Batch review 9 fixes (2026-10-01)\n")
    (tmp_path / "batch_review_14_fixes_2026_12.md").write_text(
        "# Batch review 14 fixes (2026-12-03)\n\nA review raised 3\nfindings.\n\n"
        "| Id | x |\n|----|---|\n| br001 | a |\n| br002 | b |\n| br002 | c |\n\n"
        "<!-- batch-review: raised=3 fixed=2 open=1 -->\n")
    block, _ = th.batch_review(tmp_path)
    assert block["number"] == 14 and block["date"] == "2026-12-03"
    assert block["findings_raised"] == 3 and block["findings_listed"] == 2
    assert block["open"] == 1 and block["open_reason"] is None and block["reason"] is None


def test_batch_review_missing_doc(tmp_path):
    block, src = th.batch_review(tmp_path)
    assert block["available"] is False and block["number"] is None and block["open"] is None
    assert "no batch review doc" in block["reason"] and src["ok"] is False


# ---------------------------------------------------------------------------
# the payload
# ---------------------------------------------------------------------------

def test_payload_shape_and_sources(tmp_path, monkeypatch):
    monkeypatch.setattr("pilots.readiness.cached_readiness", lambda: {"freeze": {"available": False,
                                                                                  "reason": "x"}})
    p = th.compute_testing_health(data_root=tmp_path, output_dir=tmp_path, docs_dir=tmp_path, now=NOW)
    assert set(p) == {"generated_at", "nightly_ci", "track_record", "lab_scheduler", "experiment_steps",
                      "batch_review", "sources", "error"}
    assert set(p["sources"]) == {"nightly_ci", "track_record", "lab_scheduler", "experiment_steps",
                                 "batch_review"}
    assert p["error"] is None and p["generated_at"] == NOW.isoformat()
    assert p["nightly_ci"]["state"] == "unknown" and p["lab_scheduler"]["state"] == "unknown"
    json.dumps(p)


def test_never_raises_when_every_reader_breaks(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("kaput")

    for name in ("nightly_ci", "track_record", "lab_scheduler", "experiment_steps", "batch_review"):
        monkeypatch.setattr(th, name, boom)
    p = th.compute_testing_health(now=NOW)
    assert all(src["ok"] is False for src in p["sources"].values())
    assert p["nightly_ci"]["state"] == "unknown" and p["track_record"]["closed"] is None
    assert "RuntimeError" in p["batch_review"]["reason"]


def test_unreadable_last_status_never_raises(tmp_path, monkeypatch):
    _write_run(tmp_path, "0", SUMMARY_PASS)
    real = Path.read_text

    def guarded(self, *a, **k):
        if self.name == "last_status":
            raise PermissionError("no")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", guarded)
    block, src = th.nightly_ci(tmp_path)
    assert block["state"] == "unknown" and "unreadable" in block["reason"] and src["ok"] is False


@pytest.mark.parametrize("bad", ["", "\n\n", "20261129_203000 exit=0"])
def test_empty_or_partial_last_status_is_malformed(tmp_path, bad):
    (_ci_dir(tmp_path) / "last_status").write_text(bad)
    block, _ = th.nightly_ci(tmp_path)
    assert block["state"] == "unknown" and block["reason"] == "last_status is malformed"
