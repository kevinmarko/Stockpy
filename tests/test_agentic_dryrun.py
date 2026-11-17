"""Tests for the agentic dry-run mode: execution/agentic_dryrun.py + execution/dryrun_markers.py.

Covers the synthetic markers, the placement-refusal guard, sandbox folder
isolation (nothing outside OUTPUT_DIR/agentic/dryrun/<id>/), the real preflight
and research validator running against the sandbox, and exclusion from the
burn-in review (execution/agentic_review.py). Fully offline: no Robinhood tool,
no network.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from execution import agentic_dryrun as dr
from execution import dryrun_markers as dm

NOW = datetime(2026, 11, 16, 15, 0, 0, tzinfo=timezone.utc)
DRY_ID = "dryrun-20261116T150000Z"


@pytest.fixture
def out(tmp_path, monkeypatch):
    """An isolated OUTPUT_DIR with a known notional cap and no kill switch."""
    from settings import settings
    import execution.kill_switch as ks
    monkeypatch.setattr(settings, "ROBINHOOD_MAX_NOTIONAL_PER_ORDER", 50.0, raising=False)
    monkeypatch.setattr(ks, "KILL_SWITCH_FILE", tmp_path / "KILL_SWITCH", raising=False)
    return tmp_path / "output"


def _all_files(root: Path):
    return sorted(p for p in root.rglob("*") if p.is_file())


def make(out, **kw):
    kw.setdefault("price", 12.34)
    kw.setdefault("sector", "Consumer Cyclical")
    return dr.create("F", output_dir=out, now=NOW, **kw)


# ---------------------------------------------------------------------------
# Synthetic markers
# ---------------------------------------------------------------------------

class TestMarkers:
    def test_queue_and_every_intent_are_marked(self, out):
        p = make(out)
        q = json.loads(Path(p["queue"]).read_text())
        for obj in (q, *q["intents"], q["intents"][0]["context"]):
            assert obj["dry_run"] is True and obj["synthetic"] is True and obj["agentic_dry_run"] is True
        (intent,) = q["intents"]
        assert intent["client_order_id"].startswith(dm.DRY_RUN_COID_PREFIX)
        assert intent["strategy_id"] == dm.DRY_RUN_STRATEGY_ID
        assert intent["allow_place"] is False and q["mode"] == "review" and q["n_placeable"] == 0

    def test_client_order_id_is_deterministic(self):
        a = dr.dry_run_client_order_id("F", "buy", 25.0, NOW)
        b = dr.dry_run_client_order_id("F", "buy", 25.0, NOW)
        assert a == b and a != dr.dry_run_client_order_id("T", "buy", 25.0, NOW)
        from execution.order_manager import make_client_order_id
        assert a == "dryrun-" + make_client_order_id("agentic_dryrun", "F", "buy", 25.0, timestamp=NOW)

    def test_fixture_inputs_marked_synthetic(self, out):
        p = make(out)
        for name in ("portfolio", "positions", "quotes", "approvals", "open_orders"):
            assert json.loads((Path(p["inputs_dir"]) / f"{name}.json").read_text())["synthetic"] is True
        m = json.loads(Path(p["manifest"]).read_text())
        assert m["agentic_dry_run"] is True and m["fixture_price"] == 12.34
        assert "never invoke rh-trader" in m["never"]

    def test_fixture_needs_an_operator_price(self, out):
        with pytest.raises(ValueError, match="--price"):
            dr.create("F", output_dir=out, now=NOW, inputs="fixture")


# ---------------------------------------------------------------------------
# Refusal guard
# ---------------------------------------------------------------------------

class TestGuard:
    def test_dry_run_queue_is_refused_by_content_and_by_folder(self, out):
        p = make(out)
        q = json.loads(Path(p["queue"]).read_text())
        assert dm.placement_refusal(q) == "marked_dry_run"
        assert dm.placement_refusal({}, p["queue"]) == "queue_in_dry_run_folder"

    @pytest.mark.parametrize("queue,reason", [
        ({"intents": [{"client_order_id": "dryrun-abc"}]}, "intent_dry_run_client_order_id"),
        ({"intents": [{"synthetic": True}]}, "intent_marked_synthetic"),
        ({"agentic_dry_run": True, "intents": []}, "marked_agentic_dry_run"),
        ({"intents": [{"context": {"dry_run": True}}]}, "intent_marked_context"),
    ])
    def test_any_marked_intent_refuses_the_queue(self, queue, reason):
        assert dm.placement_refusal(queue) == reason

    def test_a_real_daemon_queue_is_placeable(self, tmp_path):
        q = {"generated_at": NOW.isoformat(), "mode": "live", "intents": [
            {"client_order_id": "a" * 48, "symbol": "F", "side": "buy", "allow_place": True,
             "context": {"synthetic_inputs": False, "regime": "neutral"}}]}
        path = tmp_path / "output" / "execution_queue.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(q))
        assert dm.placement_refusal(q, path) is None
        assert dm.main(["guard", "--queue", str(path)]) == dm.EXIT_PLACEABLE

    def test_guard_cli_refuses_the_dry_run_queue(self, out, capsys):
        p = make(out)
        assert dm.main(["guard", "--queue", p["queue"]]) == dm.EXIT_REFUSED
        assert json.loads(capsys.readouterr().out)["placeable"] is False

    def test_guard_cli_refuses_an_unreadable_queue(self, tmp_path):
        assert dm.main(["guard", "--queue", str(tmp_path / "missing.json")]) == dm.EXIT_REFUSED

    def test_every_placing_helper_refuses_the_dry_run_intent(self, out, tmp_path):
        """The Trader's own one-liners: no ref_id, no ledger line, no approval line."""
        from execution import receipts_store as rs
        p = make(out)
        (intent,) = json.loads(Path(p["queue"]).read_text())["intents"]
        assert rs.make_ref_id(intent["client_order_id"]) is None
        ledger = tmp_path / "real_output"
        rec = {"symbol": "F", "side": "buy", "client_order_id": intent["client_order_id"], "qty": 2}
        assert rs.append_placed(rec, ledger) is False
        assert rs.append_approval_event({"approval_id": "x", "state": "pending",
                                         "client_order_id": intent["client_order_id"]}, ledger) is False
        assert not ledger.exists()

    def test_order_manager_refuses_the_dry_run_intent(self, out):
        import asyncio
        from execution.broker_base import OrderIntent, OrderSide, OrderStatus
        from execution.order_manager import OrderManager

        class NeverBroker:
            async def submit_order(self, intent):  # pragma: no cover - must never run
                raise AssertionError("a dry-run intent reached the broker")

        intent = OrderIntent(strategy_id=dm.DRY_RUN_STRATEGY_ID, symbol="F", side=OrderSide.BUY, qty=2.0)
        result = asyncio.run(OrderManager(NeverBroker(), dry_run=False).submit_order_with_idempotency(intent))
        assert result.status == OrderStatus.ERROR


# ---------------------------------------------------------------------------
# Folder isolation
# ---------------------------------------------------------------------------

class TestIsolation:
    def test_everything_lands_under_agentic_dryrun(self, out):
        p = make(out)
        dr.run_preflight(p["dryrun_id"], assume_market_open=True, output_dir=out)
        dr.run_validate(p["dryrun_id"], output_dir=out)
        sandbox = (out / "agentic" / "dryrun" / DRY_ID).resolve()
        files = _all_files(out)
        assert files and all(f.resolve().is_relative_to(sandbox) for f in files), files
        # Never the real queue, ledgers, cycle state or holdings file.
        for name in ("execution_queue.json", "execution_placed.jsonl", "execution_receipts.jsonl",
                     "execution_approvals.jsonl"):
            assert not (out / name).exists()
        assert not list(out.rglob("cycle.json"))
        assert not (out / "agentic" / "agentic_holdings.json").exists()

    def test_sandbox_dir_rejects_non_dry_run_ids(self, out):
        for bad in ("20261116T150000Z", "../x", "dryrun-../../x", ""):
            with pytest.raises(ValueError):
                dr.sandbox_dir(bad, out)

    def test_refuses_while_a_real_cycle_is_running(self, out):
        run = out / "agentic" / "20261116T145900Z"
        run.mkdir(parents=True)
        (run / "cycle.json").write_text(json.dumps({"status": "running", "started_at": datetime.now(timezone.utc).isoformat()}))
        with pytest.raises(RuntimeError, match="real agentic cycle is running"):
            dr.create("F", output_dir=out, price=12.34)
        assert dr.main(["--output-dir", str(out), "create", "--symbol", "F", "--price", "12.34"]) == dr.EXIT_REFUSED

    def test_existing_folder_is_never_reused(self, out):
        make(out)
        with pytest.raises(RuntimeError, match="already exists"):
            make(out)

    def test_inputs_from_keeps_original_mtimes(self, out, tmp_path):
        import os
        src = tmp_path / "saved"
        src.mkdir()
        (src / "quotes.json").write_text("{}")
        os.utime(src / "quotes.json", (1_700_000_000, 1_700_000_000))
        p = dr.create("F", output_dir=out, now=NOW, inputs_from=str(src))
        assert os.stat(Path(p["inputs_dir"]) / "quotes.json").st_mtime == 1_700_000_000
        assert p["inputs_mode"] == "copied"

    def test_bad_inputs_from_writes_nothing_and_a_retry_is_not_blocked(self, out, tmp_path):
        missing = tmp_path / "no_such_folder"
        with pytest.raises(ValueError, match="is not a folder"):
            dr.create("F", output_dir=out, now=NOW, inputs_from=str(missing))
        assert not dr.sandbox_dir(DRY_ID, out).exists()
        assert not out.exists() or not _all_files(out)
        # CLI: exit 2 (unusable), never 3 (refused / "a real cycle is running").
        rc = dr.main(["--output-dir", str(out), "create", "--symbol", "F",
                      "--inputs-from", str(missing)])
        assert rc == dr.EXIT_UNUSABLE
        # The same-second retry with good inputs is not refused by an orphan folder.
        src = tmp_path / "saved"
        src.mkdir()
        (src / "quotes.json").write_text("{}")
        p = dr.create("F", output_dir=out, now=NOW, inputs_from=str(src))
        assert p["inputs_mode"] == "copied"

    def test_failure_while_populating_removes_the_partial_sandbox(self, out, monkeypatch):
        def _boom(*a, **kw):
            raise OSError("disk full")
        real = dr.fixture_inputs
        monkeypatch.setattr(dr, "fixture_inputs", _boom)
        with pytest.raises(OSError, match="disk full"):
            make(out)
        assert not dr.sandbox_dir(DRY_ID, out).exists()
        monkeypatch.setattr(dr, "fixture_inputs", real)
        assert make(out)["inputs_mode"] == "fixture"  # retry in the same second works

    def test_live_mode_leaves_inputs_for_the_risk_manager_and_preflight_fails_closed(self, out):
        p = dr.create("F", output_dir=out, now=NOW, inputs="live")
        assert list(Path(p["inputs_dir"]).iterdir()) == []
        res = dr.run_preflight(p["dryrun_id"], output_dir=out)
        assert res["exit_code"] == dr.EXIT_UNUSABLE and "missing input files" in res["error"]


# ---------------------------------------------------------------------------
# The real preflight + validator against the sandbox
# ---------------------------------------------------------------------------

class TestRealChecks:
    def test_preflight_passes_a_sized_buy_and_marks_its_output(self, out):
        # The real preflight reads the real clock (queue/quote staleness), so this
        # sandbox is created "now" rather than at the fixed NOW.
        p = dr.create("F", output_dir=out, price=12.34, sector="Consumer Cyclical", notional=25.0)
        res = dr.run_preflight(p["dryrun_id"], assume_market_open=True, output_dir=out)
        assert res["exit_code"] == 0 and res["n_passed"] == 1, res["report"]
        (v,) = res["report"]["verdicts"]
        assert v["qty"] == 2.0 and v["passed"] is True
        doc = json.loads(Path(res["written_to"]).read_text())
        assert doc["dry_run"] is True and doc["market_open_assumed"] is True
        assert Path(res["written_to"]).parent == Path(p["run_dir"])
        steps = json.loads(Path(p["manifest"]).read_text())["steps"]
        assert steps["preflight"]["n_passed"] == 1

    def test_preflight_vetoes_honestly_without_a_sector(self, out):
        p = dr.create("F", output_dir=out, now=NOW, price=12.34)
        res = dr.run_preflight(p["dryrun_id"], assume_market_open=True, output_dir=out)
        assert res["n_passed"] == 0
        assert "sector_unavailable" in res["report"]["verdicts"][0]["reasons"]

    def test_market_check_is_real_unless_assumed(self, out, monkeypatch):
        from execution import agentic_preflight as ap
        monkeypatch.setattr(ap, "_market_open_now", lambda now: False)
        p = make(out)
        res = dr.run_preflight(p["dryrun_id"], output_dir=out)
        assert "market_closed" in res["run_blockers"]
        assert ap._market_open_now(NOW) is False  # the override never leaks

    def test_validate_reports_missing_artifacts(self, out):
        p = make(out)
        dr.run_preflight(p["dryrun_id"], assume_market_open=True, output_dir=out)
        res = dr.run_validate(p["dryrun_id"], output_dir=out)
        assert res["exit_code"] == 1 and res["ok"] is False
        assert res["validation"]["run_dir"] == p["run_dir"]


# ---------------------------------------------------------------------------
# Burn-in review exclusion
# ---------------------------------------------------------------------------

class TestReviewExclusion:
    def test_dry_run_folders_never_feed_the_review(self, out):
        from execution import agentic_review as rv
        p = make(out)
        dr.run_preflight(p["dryrun_id"], assume_market_open=True, output_dir=out)
        # Even a stray cycle.json inside the sandbox must not be counted.
        (Path(p["run_dir"]) / "cycle.json").write_text(json.dumps(
            {"run_id": Path(p["run_dir"]).name, "status": "completed", "mode": "review"}))
        assert rv._run_dirs(out) == []
        assert rv.load_cycles(out) == []
        assert rv.load_preflights(out) == {}

    def test_a_real_run_beside_it_is_still_counted(self, out):
        from execution import agentic_review as rv
        make(out)
        real = out / "agentic" / "20261116T140000Z"
        real.mkdir(parents=True)
        (real / "cycle.json").write_text(json.dumps(
            {"run_id": real.name, "status": "completed", "mode": "review"}))
        assert [d.name for d in rv._run_dirs(out)] == [real.name]

    def test_capture_hook_never_sees_the_sandbox(self, out):
        from execution.agentic_inputs import running_run_dir
        p = make(out)
        (Path(p["run_dir"]) / "cycle.json").write_text(json.dumps(
            {"status": "running", "started_at": datetime.now(timezone.utc).isoformat()}))
        assert running_run_dir(out) is None


# ---------------------------------------------------------------------------
# Audit follow-ups (PR #1171)
# ---------------------------------------------------------------------------

def _start_real_cycle(out):
    run = out / "agentic" / "20261116T145900Z"
    run.mkdir(parents=True, exist_ok=True)
    (run / "cycle.json").write_text(json.dumps(
        {"status": "running", "started_at": datetime.now(timezone.utc).isoformat()}))


class TestUnexercisedVetoCaveat:
    def test_every_listed_code_is_a_real_preflight_reason(self):
        from execution import agentic_preflight as ap
        codes = {v for k, v in vars(ap).items() if k.isupper() and isinstance(v, str)}
        listed = {v["code"] for v in dr.unexercised_vetoes("fixture", market_open_assumed=True)}
        assert listed <= codes, listed - codes

    def test_ledger_vetoes_always_listed_fixture_ones_only_for_fixture(self):
        ledger = {"already_submitted_today", "declined_recently", "pending_notional_unavailable"}
        live = {v["code"] for v in dr.unexercised_vetoes("live")}
        fixture = {v["code"] for v in dr.unexercised_vetoes("fixture")}
        assert live == ledger
        assert ledger < fixture and "open_buy_order_exists" in fixture
        assert "market_closed" not in fixture
        assert "market_closed" in {v["code"] for v in dr.unexercised_vetoes("live", market_open_assumed=True)}

    def test_manifest_and_preflight_carry_the_caveat(self, out):
        p = make(out)
        m = json.loads(Path(p["manifest"]).read_text())
        assert m["ledger_checks_exercised"] is False
        assert {"already_submitted_today", "spread_too_wide"} <= {v["code"] for v in m["unexercised_vetoes"]}
        res = dr.run_preflight(p["dryrun_id"], assume_market_open=True, output_dir=out)
        assert res["ledger_checks_exercised"] is False
        assert "market_closed" in {v["code"] for v in res["unexercised_vetoes"]}
        doc = json.loads(Path(res["written_to"]).read_text())
        assert doc["ledger_checks_exercised"] is False and doc["unexercised_vetoes"] == res["unexercised_vetoes"]
        step = json.loads(Path(p["manifest"]).read_text())["steps"]["preflight"]
        assert step["ledger_checks_exercised"] is False

    def test_missing_inputs_result_still_carries_the_caveat(self, out):
        p = dr.create("F", output_dir=out, now=NOW, inputs="live")
        res = dr.run_preflight(p["dryrun_id"], output_dir=out)
        assert res["ledger_checks_exercised"] is False


class TestRunningCycleRecheck:
    def test_preflight_and_validate_refuse_once_a_real_cycle_starts(self, out):
        p = make(out)
        _start_real_cycle(out)
        with pytest.raises(RuntimeError, match="real agentic cycle is running"):
            dr.run_preflight(p["dryrun_id"], assume_market_open=True, output_dir=out)
        with pytest.raises(RuntimeError, match="real agentic cycle is running"):
            dr.run_validate(p["dryrun_id"], output_dir=out)
        assert dr.main(["--output-dir", str(out), "preflight", p["dryrun_id"]]) == dr.EXIT_REFUSED
        assert dr.main(["--output-dir", str(out), "validate", p["dryrun_id"]]) == dr.EXIT_REFUSED
        assert not (Path(p["run_dir"]) / "preflight.json").exists()

    def test_lookup_error_is_cant_tell_and_refuses(self, out, monkeypatch):
        p = make(out)
        import execution.agentic_inputs as ai

        def boom(*a, **k):
            raise OSError("permission denied")

        monkeypatch.setattr(ai, "running_run_dir", boom)
        with pytest.raises(RuntimeError, match="cannot tell"):
            dr.run_preflight(p["dryrun_id"], output_dir=out)
        with pytest.raises(RuntimeError, match="cannot tell"):
            dr.ensure_no_running_cycle(out)

    def test_unlistable_agentic_folder_refuses(self, out, monkeypatch):
        make(out)
        real_iterdir = Path.iterdir

        def denied(self):
            if self.name == "agentic":
                raise PermissionError("denied")
            return real_iterdir(self)

        monkeypatch.setattr(Path, "iterdir", denied)
        with pytest.raises(RuntimeError, match="cannot tell"):
            dr.ensure_no_running_cycle(out)


class TestPromptGuards:
    ROOT = Path(__file__).resolve().parent.parent

    @pytest.mark.parametrize("rel", [".claude/skills/robinhood-execution/SKILL.md",
                                     ".agents/skills/robinhood-execution/SKILL.md"])
    def test_both_skill_copies_carry_the_guard_hard_stop(self, rel):
        text = (self.ROOT / rel).read_text(encoding="utf-8")
        hard_stops = text.split("## Hard stops", 1)[1].split("\n## ", 1)[0]
        assert "python3 -m execution.dryrun_markers guard" in hard_stops
        assert "Never place from a dry run" in text

    def test_dryrun_command_mentions_order_tools_only_to_forbid_them(self):
        import re
        text = (self.ROOT / ".claude/commands/rh-agentic-dryrun.md").read_text(encoding="utf-8")
        tokens = ("place_equity_order", "decline_trade_approval", "review_equity_order", "rh-trader")
        lines = [ln for ln in text.splitlines() if any(t in ln for t in tokens)]
        assert lines, "the prohibition lines themselves must be present"
        for ln in lines:
            assert re.search(r"\b(never|no)\b", ln, re.IGNORECASE), f"not a prohibition: {ln!r}"

