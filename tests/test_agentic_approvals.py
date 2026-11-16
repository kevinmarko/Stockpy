"""Tests for shared/agentic_approvals.py — the webapp's pending-approvals read side.

Offline; every file is written to a tmp OUTPUT_DIR.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from execution import agentic_cycle as ac
from execution import receipts_store as rs
from shared.agentic_approvals import build_approvals_view

RUN = "20261110T150000Z"
NOW = datetime(2026, 11, 10, 16, 0, tzinfo=timezone.utc)
QUEUE = {"mode": "live", "generated_at": "2026-11-10T15:00:00+00:00", "intents": []}


def _cycle(tmp_path, valid_ids):
    ac.start_cycle(ac.GateResult(True, None, run_id=RUN, mode="live"), QUEUE, output_dir=tmp_path)
    ac.record_summary(RUN, "1 trade awaiting your approval in Robinhood", "body",
                      {"valid_thesis_ids": valid_ids}, tmp_path)
    (tmp_path / "agentic" / RUN / "theses.json").write_text(json.dumps({"theses": {
        "c-T": {"thesis": "Validated why.", "invalidation": "Below the 50-day."},
        "c-F": {"thesis": "Rejected text with 99.", "invalidation": "x"},
    }}))


def _placed(tmp_path, aid, sym, coid, run=RUN):
    rs.append_placed({"symbol": sym, "side": "buy", "qty": 7, "client_order_id": coid,
                      "approval_id": aid, "run_id": run, "ts": "2026-11-10T15:05:00+00:00"},
                     output_dir=tmp_path)


def test_empty_output_dir(tmp_path):
    v = build_approvals_view(tmp_path)
    assert v["pending"] == [] and v["recent"] == [] and v["n_pending"] == 0
    assert v["last_cycle"] is None and "last ones the Trader agent recorded" in v["note"]


def test_pending_with_validated_thesis_only(tmp_path):
    _cycle(tmp_path, ["c-T"])
    _placed(tmp_path, "a-T", "T", "c-T")
    _placed(tmp_path, "a-F", "F", "c-F")
    for aid, sym in (("a-T", "T"), ("a-F", "F")):
        rs.append_approval_event({"approval_id": aid, "state": "pending", "symbol": sym, "side": "buy",
                                  "ts": "2026-11-10T15:05:00+00:00"}, output_dir=tmp_path)
    v = build_approvals_view(tmp_path, now=NOW)
    by = {r["symbol"]: r for r in v["pending"]}
    assert v["n_pending"] == 2 and v["n_unconfirmed"] == 0
    assert by["T"]["unconfirmed"] is False
    assert by["T"]["thesis"] == "Validated why." and by["T"]["invalidation"] == "Below the 50-day."
    assert by["F"]["thesis"] is None          # not in valid_thesis_ids -> never quoted
    assert by["T"]["qty"] == 7 and by["T"]["run_id"] == RUN
    assert v["last_cycle"]["run_id"] == RUN
    assert v["last_cycle"]["summary_title"].startswith("1 trade")


def test_empty_view_has_zero_unconfirmed(tmp_path):
    assert build_approvals_view(tmp_path)["n_unconfirmed"] == 0


def test_pending_from_an_earlier_day_is_unconfirmed_and_not_counted(tmp_path):
    rs.append_approval_event({"approval_id": "old", "state": "pending", "symbol": "AAPL", "side": "buy",
                              "ts": "2026-11-09T19:00:00+00:00"}, output_dir=tmp_path)
    rs.append_approval_event({"approval_id": "new", "state": "pending", "symbol": "T", "side": "buy",
                              "ts": "2026-11-10T15:05:00+00:00"}, output_dir=tmp_path)
    v = build_approvals_view(tmp_path, now=NOW)
    by = {r["approval_id"]: r for r in v["pending"]}
    assert set(by) == {"old", "new"}                 # still listed, just flagged
    assert by["old"]["unconfirmed"] is True and by["new"]["unconfirmed"] is False
    assert v["n_pending"] == 1 and v["n_unconfirmed"] == 1


def test_pending_with_unparseable_ts_is_unconfirmed(tmp_path):
    (tmp_path / rs.APPROVALS_FILENAME).write_text(json.dumps(
        {"approval_id": "x", "state": "pending", "symbol": "T", "side": "buy", "ts": "garbage"}) + "\n")
    v = build_approvals_view(tmp_path, now=NOW)
    assert v["pending"][0]["unconfirmed"] is True
    assert v["n_pending"] == 0 and v["n_unconfirmed"] == 1


def _started_cycle(tmp_path, started_at, *, status=None):
    ac.start_cycle(ac.GateResult(True, None, run_id=RUN, mode="live"), QUEUE, now=started_at,
                   output_dir=tmp_path)
    if status is not None:
        path = ac.cycle_path(RUN, tmp_path)
        doc = json.loads(path.read_text())
        doc.update(status)
        path.write_text(json.dumps(doc))


def test_running_cycle_within_launch_timeout_is_not_stalled(tmp_path):
    _started_cycle(tmp_path, NOW - timedelta(minutes=20))
    lc = build_approvals_view(tmp_path, now=NOW)["last_cycle"]
    assert lc["status"] == "running" and lc["stalled"] is False


def test_running_cycle_past_launch_timeout_plus_margin_is_stalled(tmp_path):
    age = timedelta(seconds=ac.LAUNCH_TIMEOUT_SECONDS) + timedelta(minutes=16)
    _started_cycle(tmp_path, NOW - age)
    assert build_approvals_view(tmp_path, now=NOW)["last_cycle"]["stalled"] is True
    # Same cycle seen 14 min past the timeout (inside the 15-min margin) -> not yet stalled.
    started = NOW - age
    inside = started + timedelta(seconds=ac.LAUNCH_TIMEOUT_SECONDS) + timedelta(minutes=14)
    assert build_approvals_view(tmp_path, now=inside)["last_cycle"]["stalled"] is False


def test_finished_cycle_is_never_stalled(tmp_path):
    _started_cycle(tmp_path, NOW - timedelta(days=2), status={"status": "completed"})
    assert build_approvals_view(tmp_path, now=NOW)["last_cycle"]["stalled"] is False


def test_unparseable_started_at_is_not_stalled(tmp_path):
    _started_cycle(tmp_path, NOW - timedelta(days=2), status={"started_at": "nope"})
    lc = build_approvals_view(tmp_path, now=NOW)["last_cycle"]
    assert lc["status"] == "running" and lc["stalled"] is False and lc["started_at"] == "nope"


def test_latest_state_wins_and_moves_to_recent(tmp_path):
    rs.append_approval_event({"approval_id": "a1", "state": "pending", "symbol": "T", "side": "buy",
                              "ts": "2026-11-10T15:05:00+00:00"}, output_dir=tmp_path)
    rs.append_approval_event({"approval_id": "a1", "state": "STATE_APPROVED", "symbol": "T", "side": "buy",
                              "ts": "2026-11-10T15:20:00+00:00"}, output_dir=tmp_path)
    v = build_approvals_view(tmp_path)
    assert v["pending"] == []
    assert v["recent"][0]["state"] == "approved"
    assert v["recent"][0]["submitted_at"].startswith("2026-11-10T15:05")
    assert v["recent"][0]["recorded_at"].startswith("2026-11-10T15:20")
    assert v["recent"][0]["qty"] is None      # no placed record -> unknown, not 0


def test_recent_limit(tmp_path):
    for i in range(5):
        rs.append_approval_event({"approval_id": f"a{i}", "state": "declined", "symbol": "T",
                                  "ts": f"2026-11-10T15:0{i}:00+00:00"}, output_dir=tmp_path)
    v = build_approvals_view(tmp_path, recent_limit=3)
    assert [r["approval_id"] for r in v["recent"]] == ["a4", "a3", "a2"]


def test_corrupt_files_degrade(tmp_path):
    (tmp_path / rs.APPROVALS_FILENAME).write_text("{bad\n")
    (tmp_path / "agentic" / RUN).mkdir(parents=True)
    (tmp_path / "agentic" / RUN / "cycle.json").write_text("{bad")
    v = build_approvals_view(tmp_path)
    assert v["pending"] == [] and v["last_cycle"] is None


def test_burnin_block_from_latest_review(tmp_path):
    from datetime import date
    from execution import agentic_review as ar
    assert build_approvals_view(tmp_path)["burnin"] is None
    ar.save_input("orders", {"data": {"orders": []}}, day=date(2026, 11, 20), output_dir=tmp_path)
    ar.run_review(day=date(2026, 11, 20), output_dir=tmp_path, max_notional=200.0)
    b = build_approvals_view(tmp_path)["burnin"]
    assert b["day"] == "2026-11-20" and b["ready"] is False
    assert b["review_days"] == 0 and b["required_days"] == 10
    assert any("more day(s)" in u for u in b["unmet"]) and b["safety_failures"] == []
