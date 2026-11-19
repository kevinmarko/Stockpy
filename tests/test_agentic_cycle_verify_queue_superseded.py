"""verify_queue refuses a snapshot that a newer live queue supersedes.

2026-11-19 review fix: ``verify_queue`` used to refuse on a newer live queue
only for ``kill_switch_active`` or mode ``off``. A live -> review downgrade,
a dropped intent or a flipped intent passed, so the Trader could place live
orders from a superseded snapshot. The gate's rule is "the stricter of the two
modes wins", and every actionable snapshot intent must still be backed by the
newer queue (same symbol, side and action, still actionable). Fully offline.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import pytest

from execution import agentic_cycle as ac

NOW = datetime(2026, 11, 10, 15, 10, tzinfo=timezone.utc)
GEN = "2026-11-10T15:00:00+00:00"
RUN_ID = "20261110T150000Z"
NEW_GEN = "2026-11-10T16:00:00+00:00"


def intent(symbol="T", side="buy", action="BUY", gen=GEN, **over):
    i = {"client_order_id": f"c-{symbol}-{side}-{gen[11:13]}", "symbol": symbol, "side": side,
         "action": action, "conviction": 0.9, "target_notional": 25.0, "allow_place": True,
         "gate_allowed": True, "gate_reasons": [], "context": {"decision_price": 25.0}}
    i.update(over)
    return i


def queue(intents, gen=GEN, mode="live", **over):
    q = {"mode": mode, "generated_at": gen, "kill_switch_active": False, "intents": intents}
    q.update(over)
    return q


def write_live(out: Path, q) -> bytes:
    out.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(q, indent=1).encode("utf-8")
    (out / "execution_queue.json").write_bytes(raw)
    return raw


@pytest.fixture
def settings_live():
    from settings import settings
    with mock.patch.object(settings, "ROBINHOOD_EXECUTION_MODE", "live"):
        yield


def _start(out: Path, q, cycle_mode="live"):
    raw = write_live(out, q)
    ac.start_cycle(ac.GateResult(True, None, run_id=RUN_ID, mode=cycle_mode), q, now=NOW,
                   output_dir=out, raw=raw)


SNAP = [intent("T", "buy", "BUY"), intent("XOM", "sell", "SELL")]


@pytest.mark.usefixtures("settings_live")
class TestVerifyQueueSuperseded:
    def test_unchanged_rewrite_still_ok(self, tmp_path):
        """Same intents, new timestamp (so new client_order_ids) and new sizes:
        the newer queue still backs the snapshot."""
        _start(tmp_path, queue(SNAP))
        newer = [intent("T", "buy", "BUY", gen=NEW_GEN, target_notional=30.0),
                 intent("XOM", "sell", "SELL", gen=NEW_GEN),
                 intent("NEW", "buy", "BUY", gen=NEW_GEN)]  # new intents just wait
        write_live(tmp_path, queue(newer, gen=NEW_GEN))
        res = ac.verify_queue(RUN_ID, tmp_path)
        assert res["ok"] is True and res["reason"] is None
        assert res["live_queue"]["same_as_snapshot"] is False
        assert res["superseded_intents"] is None

    def test_live_to_review_downgrade_blocked(self, tmp_path):
        _start(tmp_path, queue(SNAP))
        write_live(tmp_path, queue([intent("T", gen=NEW_GEN), intent("XOM", "sell", "SELL", gen=NEW_GEN)],
                                   gen=NEW_GEN, mode="review"))
        res = ac.verify_queue(RUN_ID, tmp_path)
        assert not res["ok"]
        assert res["reason"] == ac.VERIFY_LIVE_QUEUE_MODE_DOWNGRADED == "live_queue_mode_downgraded"
        assert ac.main(["--output-dir", str(tmp_path), "verify-queue", RUN_ID]) == ac.EXIT_ERROR

    def test_review_cycle_under_review_queue_ok(self, tmp_path):
        """Not stricter: a review cycle under a review queue is unchanged."""
        _start(tmp_path, queue(SNAP, mode="review"), cycle_mode="review")
        write_live(tmp_path, queue([intent("T", gen=NEW_GEN), intent("XOM", "sell", "SELL", gen=NEW_GEN)],
                                   gen=NEW_GEN, mode="review"))
        assert ac.verify_queue(RUN_ID, tmp_path)["ok"] is True

    def test_dropped_intent_blocked(self, tmp_path):
        _start(tmp_path, queue(SNAP))
        write_live(tmp_path, queue([intent("T", gen=NEW_GEN)], gen=NEW_GEN))
        res = ac.verify_queue(RUN_ID, tmp_path)
        assert not res["ok"]
        assert res["reason"] == ac.VERIFY_LIVE_QUEUE_INTENT_SUPERSEDED == "live_queue_intent_superseded"
        assert res["superseded_intents"] == [
            {"symbol": "XOM", "side": "sell", "action": "SELL", "why": "dropped"}]

    @pytest.mark.parametrize("side, action", [("sell", "SELL"), ("sell", "RISK REDUCE")])
    def test_flipped_intent_blocked(self, tmp_path, side, action):
        _start(tmp_path, queue(SNAP))
        write_live(tmp_path, queue([intent("T", side, action, gen=NEW_GEN),
                                    intent("XOM", "sell", "SELL", gen=NEW_GEN)], gen=NEW_GEN))
        res = ac.verify_queue(RUN_ID, tmp_path)
        assert not res["ok"] and res["reason"] == ac.VERIFY_LIVE_QUEUE_INTENT_SUPERSEDED
        assert res["superseded_intents"] == [
            {"symbol": "T", "side": "buy", "action": "BUY", "why": "flipped"}]

    def test_action_change_same_side_blocked(self, tmp_path):
        """SELL -> RISK REDUCE keeps side ``sell`` but is a different decision."""
        _start(tmp_path, queue(SNAP))
        write_live(tmp_path, queue([intent("T", gen=NEW_GEN),
                                    intent("XOM", "sell", "RISK REDUCE", gen=NEW_GEN)], gen=NEW_GEN))
        res = ac.verify_queue(RUN_ID, tmp_path)
        assert not res["ok"]
        assert res["superseded_intents"][0]["symbol"] == "XOM"
        assert res["superseded_intents"][0]["why"] == "flipped"

    def test_intent_no_longer_placeable_blocked(self, tmp_path):
        _start(tmp_path, queue(SNAP))
        write_live(tmp_path, queue([intent("T", gen=NEW_GEN, allow_place=False, gate_allowed=False),
                                    intent("XOM", "sell", "SELL", gen=NEW_GEN)], gen=NEW_GEN))
        res = ac.verify_queue(RUN_ID, tmp_path)
        assert not res["ok"]
        assert res["superseded_intents"] == [
            {"symbol": "T", "side": "buy", "action": "BUY", "why": "not_actionable"}]

    def test_non_actionable_snapshot_intent_is_ignored(self, tmp_path):
        """An intent the snapshot never allowed is never placed, so its absence
        from the newer queue does not matter."""
        snap = SNAP + [intent("BLK", allow_place=False, gate_allowed=False)]
        _start(tmp_path, queue(snap))
        write_live(tmp_path, queue([intent("T", gen=NEW_GEN), intent("XOM", "sell", "SELL", gen=NEW_GEN)],
                                   gen=NEW_GEN))
        assert ac.verify_queue(RUN_ID, tmp_path)["ok"] is True

    def test_identical_bytes_skip_the_comparison(self, tmp_path):
        _start(tmp_path, queue(SNAP))
        res = ac.verify_queue(RUN_ID, tmp_path)
        assert res["ok"] and res["live_queue"]["same_as_snapshot"] is True


class TestSupersededIntentsPure:
    def test_symbol_and_side_are_normalised(self):
        snap = queue([intent("t", " BUY ", "buy")])
        newer = queue([intent("T", "buy", "BUY")])
        assert ac.superseded_intents(snap, newer) == []

    def test_empty_newer_queue_drops_everything(self):
        out = ac.superseded_intents(queue(SNAP), queue([]))
        assert [o["why"] for o in out] == ["dropped", "dropped"]

    def test_review_snapshot_uses_gate_allowed(self):
        snap = queue([intent("T", allow_place=False)], mode="review")
        newer = queue([intent("T", allow_place=False)], mode="review")
        assert ac.superseded_intents(snap, newer) == []
