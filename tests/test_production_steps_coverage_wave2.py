"""
tests/test_production_steps_coverage_wave2.py
=============================================
Behaviour tests for the degraded / fail-closed branches of
``pipeline/production_steps.py`` that the other ``test_production_steps_*``
files leave uncovered: the daemon queue writer (``AgenticQueueStep`` and the
shadow helpers), the paper sleeve steps, the rule-study shadow step, the rule
arm sleeve step, the state snapshot gates and the broker clock helpers.

Every step here must (a) never raise out of ``run`` (CONSTRAINT #6), (b) honour
the synthetic / abandoned cycle gates (``pipeline/synthetic_gate.py``,
``pipeline/cycle_abandon.py``) and (c) never fabricate a value.
"""
from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np
import pandas as pd
import pytest

import pipeline.production_steps as ps
import settings as settings_mod
from pipeline.context import RunContext
from pipeline.cycle_abandon import mark_cycle_abandoned
from pipeline.synthetic_gate import REASON_MOCK_ENGINE, mark_cycle_synthetic


def _ctx(**kw) -> RunContext:
    ctx = RunContext(
        force_account=kw.pop("force_account", False),
        started_at=datetime(2026, 11, 25, 15, 0),
        watchlist_file="watchlist.txt",
        fetch_account_snapshot_fn=lambda *a, **k: None,
        build_macro_dto_fn=lambda *a, **k: None,
        get_provider_fn=lambda *a, **k: None,
        fetch_bars_fn=lambda *a, **k: {},
        build_context_extras_fn=lambda *a, **k: {},
        advisory_evaluate_fn=lambda *a, **k: None,
    )
    for k, v in kw.items():
        setattr(ctx, k, v)
    return ctx


def _dash() -> pd.DataFrame:
    return pd.DataFrame([{"Symbol": "AAPL", "Price": 100.0, "Action Signal": "BUY"}])


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# AgenticQueueStep
# ---------------------------------------------------------------------------
class TestAgenticQueueRunWrapper:
    def test_off_mode_records_mode_and_writes_nothing(self, monkeypatch, tmp_path):
        monkeypatch.setattr(settings_mod.settings, "DAEMON_AGENTIC_QUEUE_MODE", "off")
        monkeypatch.setattr(settings_mod.settings, "OUTPUT_DIR", tmp_path)
        ctx = _ctx()
        ps.AgenticQueueStep().run(ctx)
        assert ctx.context_extras[ps.MODE_USED_KEY] == "off"
        assert list(tmp_path.iterdir()) == []

    def test_primary_with_already_ended_cycle_writes_nothing(self, monkeypatch, tmp_path):
        monkeypatch.setattr(settings_mod.settings, "DAEMON_AGENTIC_QUEUE_MODE", "primary")
        monkeypatch.setattr(settings_mod.settings, "OUTPUT_DIR", tmp_path)
        monkeypatch.setattr(ps, "claim_queue_writer", lambda *a, **k: None)
        released = []
        monkeypatch.setattr(ps, "release_queue_writer", released.append)
        step = ps.AgenticQueueStep()
        called = []
        monkeypatch.setattr(step, "write_queue", lambda *a, **k: called.append(1))
        step.run(_ctx())
        assert called == []
        assert released == [None]

    def test_write_failure_is_swallowed_and_token_released(self, monkeypatch, tmp_path):
        monkeypatch.setattr(settings_mod.settings, "DAEMON_AGENTIC_QUEUE_MODE", "primary")
        monkeypatch.setattr(settings_mod.settings, "OUTPUT_DIR", tmp_path)
        monkeypatch.setattr(ps, "claim_queue_writer", lambda *a, **k: 7)
        released = []
        monkeypatch.setattr(ps, "release_queue_writer", released.append)
        step = ps.AgenticQueueStep()

        def boom(*a, **k):
            raise RuntimeError("disk gone")

        monkeypatch.setattr(step, "write_queue", boom)
        step.run(_ctx())  # must not raise
        assert released == [7]


class TestAgenticQueueSkipReasons:
    def test_stopped_cycle(self):
        ctx = _ctx(stopped=True, stop_reason="fetch failed")
        assert "fetch failed" in ps.AgenticQueueStep.cycle_skip_reason(ctx)

    def test_stopped_cycle_without_reason(self):
        assert "no reason recorded" in ps.AgenticQueueStep.cycle_skip_reason(_ctx(stopped=True))

    def test_synthetic_cycle(self):
        ctx = _ctx()
        mark_cycle_synthetic(ctx, REASON_MOCK_ENGINE)
        assert "synthetic" in ps.AgenticQueueStep.cycle_skip_reason(ctx)

    def test_overlay_incomplete(self):
        assert "advisory overlay" in ps.AgenticQueueStep.cycle_skip_reason(_ctx())

    def test_no_recommendations(self):
        ctx = _ctx()
        ctx.context_extras["advisory_overlay_ok"] = True
        assert ps.AgenticQueueStep.cycle_skip_reason(ctx) is None
        assert ps.AgenticQueueStep.skip_reason(ctx) == "there are no recommendations"

    def test_clock_injection(self):
        fixed = datetime(2026, 1, 2, tzinfo=timezone.utc)
        assert ps.AgenticQueueStep(clock=lambda: fixed)._now() == fixed
        assert ps.AgenticQueueStep()._now().tzinfo is not None


class TestAgenticQueueShadowWrite:
    def _ready_ctx(self):
        ctx = _ctx(recommendations=[SimpleNamespace(symbol="AAPL")])
        ctx.context_extras["advisory_overlay_ok"] = True
        return ctx

    def test_skip_writes_nothing(self, tmp_path):
        out = ps.AgenticQueueStep()._write_shadow(
            _ctx(), execution_mode="paper", output_dir=tmp_path)
        assert out is None
        assert not (tmp_path / "shadow").exists()

    def test_collision_refuses_to_write(self, monkeypatch, tmp_path):
        monkeypatch.setattr(ps, "shadow_collision_reason", lambda *a: "same file")
        with mock.patch("execution.compose.write_advisory_source") as w:
            out = ps.AgenticQueueStep()._write_shadow(
                self._ready_ctx(), execution_mode="paper", output_dir=tmp_path)
        assert out is None
        w.assert_not_called()

    def test_advisory_source_failure_composes_no_queue(self, tmp_path):
        with mock.patch("execution.compose.write_advisory_source", return_value=None), \
             mock.patch("execution.compose.compose_and_emit") as c:
            out = ps.AgenticQueueStep()._write_shadow(
                self._ready_ctx(), execution_mode="paper", output_dir=tmp_path)
        assert out is None
        c.assert_not_called()

    def test_nothing_composable_still_archives_source_only(self, tmp_path):
        src = tmp_path / "shadow" / "queue_sources" / "advisory.json"
        src.parent.mkdir(parents=True)
        src.write_text("{}")
        with mock.patch("execution.compose.write_advisory_source", return_value=src), \
             mock.patch("execution.compose.compose_and_emit", return_value=None) as c:
            out = ps.AgenticQueueStep(
                clock=lambda: datetime(2026, 11, 25, 15, 0, 0, tzinfo=timezone.utc)
            )._write_shadow(self._ready_ctx(), execution_mode="paper", output_dir=tmp_path)
        assert out is None
        assert c.call_args.kwargs["side_effects"] is False
        names = sorted(p.name for p in (tmp_path / "shadow" / "history").iterdir())
        assert names == ["20261125T150000Z_advisory.json"]  # no stale queue re-archived

    def test_queue_written_and_archived(self, tmp_path):
        src = tmp_path / "shadow" / "queue_sources" / "advisory.json"
        src.parent.mkdir(parents=True)
        src.write_text("{}")
        q = tmp_path / "shadow" / "execution_queue.json"
        q.write_text("{}")
        with mock.patch("execution.compose.write_advisory_source", return_value=src), \
             mock.patch("execution.compose.compose_and_emit", return_value=q):
            out = ps.AgenticQueueStep(
                clock=lambda: datetime(2026, 11, 25, 15, 0, 0, tzinfo=timezone.utc)
            )._write_shadow(self._ready_ctx(), execution_mode="paper", output_dir=tmp_path)
        assert out == q
        names = sorted(p.name for p in (tmp_path / "shadow" / "history").iterdir())
        assert names == ["20261125T150000Z_advisory.json", "20261125T150000Z_execution_queue.json"]

    def test_write_queue_dispatch(self, monkeypatch, tmp_path):
        step = ps.AgenticQueueStep()
        assert step.write_queue(_ctx(), mode="off", execution_mode="paper",
                                output_dir=tmp_path) is None
        monkeypatch.setattr(step, "_write_shadow", lambda *a, **k: "shadow-path")
        assert step.write_queue(_ctx(), mode="shadow", execution_mode="paper",
                                output_dir=tmp_path) == "shadow-path"


class TestAgenticQueuePrimaryWrite:
    def _ready_ctx(self, recs=True):
        ctx = _ctx(recommendations=[SimpleNamespace(symbol="AAPL")] if recs else [])
        ctx.context_extras["advisory_overlay_ok"] = True
        return ctx

    @pytest.fixture(autouse=True)
    def _stubs(self, monkeypatch):
        self.pushes, self.watches = [], []
        monkeypatch.setattr(ps, "send_run_summary_push",
                            lambda *a, **k: self.pushes.append(k))
        monkeypatch.setattr(ps, "run_watch_engine",
                            lambda *a, **k: self.watches.append(k))
        monkeypatch.setattr(ps, "is_current_queue_writer", lambda t: True)
        monkeypatch.setattr(ps, "guard_for", lambda t: None)

    def test_cycle_skip_emits_no_push_no_watch(self, tmp_path):
        out = ps.AgenticQueueStep()._write_primary(
            _ctx(), execution_mode="paper", output_dir=tmp_path, token=1)
        assert out is None and self.pushes == [] and self.watches == []

    def test_push_failure_does_not_stop_watch_or_queue(self, monkeypatch, tmp_path):
        def boom(*a, **k):
            raise RuntimeError("ntfy down")

        monkeypatch.setattr(ps, "send_run_summary_push", boom)
        q = tmp_path / "execution_queue.json"
        with mock.patch("execution.compose.write_advisory_source", return_value=tmp_path / "a.json"), \
             mock.patch("execution.compose.compose_and_emit", return_value=q):
            out = ps.AgenticQueueStep()._write_primary(
                self._ready_ctx(), execution_mode="paper", output_dir=tmp_path, token=1)
        assert out == q
        assert len(self.watches) == 1

    def test_naive_started_at_is_made_aware_for_push(self, tmp_path):
        with mock.patch("execution.compose.write_advisory_source", return_value=None):
            ps.AgenticQueueStep()._write_primary(
                self._ready_ctx(), execution_mode="paper", output_dir=tmp_path, token=1)
        assert self.pushes[0]["started_at"].tzinfo is not None

    def test_no_recommendations_runs_watch_but_writes_no_queue(self, tmp_path):
        with mock.patch("execution.compose.write_advisory_source") as w:
            out = ps.AgenticQueueStep()._write_primary(
                self._ready_ctx(recs=False), execution_mode="paper",
                output_dir=tmp_path, token=1)
        assert out is None
        assert len(self.pushes) == 1 and len(self.watches) == 1
        w.assert_not_called()

    def test_lost_ownership_writes_nothing(self, monkeypatch, tmp_path):
        monkeypatch.setattr(ps, "is_current_queue_writer", lambda t: False)
        with mock.patch("execution.compose.write_advisory_source") as w:
            out = ps.AgenticQueueStep()._write_primary(
                self._ready_ctx(), execution_mode="paper", output_dir=tmp_path, token=1)
        assert out is None
        w.assert_not_called()

    def test_source_failure_leaves_previous_queue(self, tmp_path):
        with mock.patch("execution.compose.write_advisory_source", return_value=None), \
             mock.patch("execution.compose.compose_and_emit") as c:
            out = ps.AgenticQueueStep()._write_primary(
                self._ready_ctx(), execution_mode="paper", output_dir=tmp_path, token=1)
        assert out is None
        c.assert_not_called()

    def test_nothing_composable_returns_none(self, tmp_path):
        with mock.patch("execution.compose.write_advisory_source", return_value=tmp_path / "a.json"), \
             mock.patch("execution.compose.compose_and_emit", return_value=None):
            out = ps.AgenticQueueStep()._write_primary(
                self._ready_ctx(), execution_mode="paper", output_dir=tmp_path, token=1)
        assert out is None

    def test_write_queue_primary_claims_and_releases_own_token(self, monkeypatch, tmp_path):
        monkeypatch.setattr(ps, "claim_queue_writer", lambda *a, **k: 42)
        released = []
        monkeypatch.setattr(ps, "release_queue_writer", released.append)
        step = ps.AgenticQueueStep()
        seen = {}

        def fake_primary(ctx, *, execution_mode, output_dir, token):
            seen["token"] = token
            return "q"

        monkeypatch.setattr(step, "_write_primary", fake_primary)
        out = step.write_queue(_ctx(), mode="primary", execution_mode="paper",
                               output_dir=tmp_path)
        assert out == "q" and seen["token"] == 42 and released == [42]

    def test_write_queue_primary_keeps_callers_token(self, monkeypatch, tmp_path):
        released = []
        monkeypatch.setattr(ps, "release_queue_writer", released.append)
        step = ps.AgenticQueueStep()
        monkeypatch.setattr(step, "_write_primary", lambda *a, **k: None)
        step.write_queue(_ctx(), mode="primary", execution_mode="paper",
                         output_dir=tmp_path, owner_token=5)
        assert released == []


class TestShadowHelpers:
    def test_shadow_dir_is_subdirectory(self, tmp_path):
        assert ps.shadow_output_dir(tmp_path) == tmp_path / "shadow"

    def test_no_collision_for_distinct_dirs(self, tmp_path):
        (tmp_path / "shadow").mkdir()
        assert ps.shadow_collision_reason(tmp_path, tmp_path / "shadow") is None

    def test_symlink_back_to_real_dir_is_a_collision(self, tmp_path):
        real = tmp_path / "out"
        real.mkdir()
        (real / "shadow").symlink_to(real, target_is_directory=True)
        reason = ps.shadow_collision_reason(real, real / "shadow")
        assert reason is not None and "resolves to the real one" in reason

    def test_hard_link_is_a_collision(self, tmp_path):
        real, shadow = tmp_path / "out", tmp_path / "out" / "shadow"
        (real / "queue_sources").mkdir(parents=True)
        (shadow / "queue_sources").mkdir(parents=True)
        (real / "queue_sources" / "advisory.json").write_text("{}")
        (shadow / "queue_sources" / "advisory.json").hardlink_to(
            real / "queue_sources" / "advisory.json")
        reason = ps.shadow_collision_reason(real, shadow)
        assert reason is not None and "same file" in reason

    def test_unresolvable_path_fails_closed(self, tmp_path):
        with mock.patch.object(Path, "resolve", side_effect=OSError("loop")):
            reason = ps.shadow_collision_reason(tmp_path, tmp_path / "shadow")
        assert reason is not None and "could not verify" in reason

    def test_archive_copies_only_this_cycles_files(self, tmp_path):
        src = tmp_path / "advisory.json"
        src.write_text('{"a": 1}')
        now = datetime(2026, 11, 25, 15, 0, 0, tzinfo=timezone.utc)
        ps.archive_shadow_run(tmp_path, now, src, None)
        files = list((tmp_path / "history").glob("*.json"))
        assert [f.name for f in files] == ["20261125T150000Z_advisory.json"]
        assert files[0].read_text() == '{"a": 1}'

    def test_archive_prunes_oldest_beyond_cap(self, monkeypatch, tmp_path):
        monkeypatch.setattr(ps, "SHADOW_HISTORY_MAX_FILES", 2)
        hist = tmp_path / "history"
        hist.mkdir()
        for stamp in ("20260101T000000Z", "20260102T000000Z", "20260103T000000Z"):
            (hist / f"{stamp}_advisory.json").write_text("{}")
        ps.archive_shadow_run(tmp_path, datetime(2026, 1, 4, tzinfo=timezone.utc), None, None)
        assert sorted(p.name for p in hist.glob("*.json")) == [
            "20260102T000000Z_advisory.json", "20260103T000000Z_advisory.json"]

    def test_archive_never_raises(self, tmp_path):
        blocker = tmp_path / "blocker"
        blocker.write_text("not a dir")
        ps.archive_shadow_run(blocker, datetime.now(timezone.utc), None, None)


# ---------------------------------------------------------------------------
# Sleeve steps (forward test / module sleeves)
# ---------------------------------------------------------------------------
def _sleeve_report(**kw):
    base = dict(ran=True, reason=None, sleeves=[{"orders": [{"status": "filled"},
                                                          {"status": "skipped"}]}],
                deferred=0)
    base.update(kw)
    return SimpleNamespace(**base)


class TestForwardTestStep:
    def test_disabled_flag_is_a_no_op(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "FORWARD_TEST_ENABLED", False)
        ctx = _ctx()
        _run(ps.StrategyForwardTestStep().run(ctx))
        assert "forward_test" not in ctx.context_extras

    @pytest.mark.parametrize("gate", ["synthetic", "abandoned"])
    def test_gated_cycle_never_calls_the_runner(self, monkeypatch, gate):
        monkeypatch.setattr(settings_mod.settings, "FORWARD_TEST_ENABLED", True)
        ctx = _ctx()
        if gate == "synthetic":
            mark_cycle_synthetic(ctx, REASON_MOCK_ENGINE)
        else:
            mark_cycle_abandoned(ctx, "step timed out")
        with mock.patch("execution.forward_test_sleeves.run_forward_tests") as r:
            _run(ps.StrategyForwardTestStep().run(ctx))
        r.assert_not_called()
        assert "forward_test" not in ctx.context_extras

    def test_report_recorded_and_targets_written(self, monkeypatch, tmp_path):
        monkeypatch.setattr(settings_mod.settings, "FORWARD_TEST_ENABLED", True)
        monkeypatch.setattr(settings_mod.settings, "OUTPUT_DIR", tmp_path)
        ctx = _ctx()
        report = _sleeve_report()

        async def fake_run(**kw):
            return report

        written = []
        with mock.patch("execution.forward_test_sleeves.run_forward_tests", fake_run), \
             mock.patch("execution.forward_test_sleeves.write_targets_file",
                        lambda rep, d: written.append((rep, d))):
            _run(ps.StrategyForwardTestStep().run(ctx))
        assert ctx.context_extras["forward_test"] == {"ran": True, "reason": None, "orders": 2}
        assert written == [(report, tmp_path)]

    def test_not_ran_report_writes_no_targets(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "FORWARD_TEST_ENABLED", True)
        ctx = _ctx()

        async def fake_run(**kw):
            return _sleeve_report(ran=False, reason="market_closed", sleeves=[])

        with mock.patch("execution.forward_test_sleeves.run_forward_tests", fake_run), \
             mock.patch("execution.forward_test_sleeves.write_targets_file") as w:
            _run(ps.StrategyForwardTestStep().run(ctx))
        w.assert_not_called()
        assert ctx.context_extras["forward_test"]["reason"] == "market_closed"

    def test_runner_failure_is_swallowed(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "FORWARD_TEST_ENABLED", True)
        ctx = _ctx()

        async def boom(**kw):
            raise RuntimeError("broker exploded")

        with mock.patch("execution.forward_test_sleeves.run_forward_tests", boom):
            _run(ps.StrategyForwardTestStep().run(ctx))  # must not raise
        assert "forward_test" not in ctx.context_extras

    def test_abandoned_during_run_skips_targets_file(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "FORWARD_TEST_ENABLED", True)
        ctx = _ctx()

        async def fake_run(**kw):
            mark_cycle_abandoned(ctx, "timed out mid-run")
            return _sleeve_report()

        with mock.patch("execution.forward_test_sleeves.run_forward_tests", fake_run), \
             mock.patch("execution.forward_test_sleeves.write_targets_file") as w:
            _run(ps.StrategyForwardTestStep().run(ctx))
        w.assert_not_called()


class TestModuleSleeveStep:
    def test_disabled_flag_is_a_no_op(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "MODULE_SLEEVES_ENABLED", False)
        ctx = _ctx()
        _run(ps.ModuleSleeveStep().run(ctx))
        assert "module_sleeves" not in ctx.context_extras

    def test_synthetic_cycle_skipped(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "MODULE_SLEEVES_ENABLED", True)
        ctx = _ctx()
        mark_cycle_synthetic(ctx, REASON_MOCK_ENGINE)
        with mock.patch("execution.module_sleeves.run_module_sleeves") as r:
            _run(ps.ModuleSleeveStep().run(ctx))
        r.assert_not_called()

    def test_counts_only_real_orders_and_passes_scores(self, monkeypatch, tmp_path):
        monkeypatch.setattr(settings_mod.settings, "MODULE_SLEEVES_ENABLED", True)
        monkeypatch.setattr(settings_mod.settings, "OUTPUT_DIR", tmp_path)
        ctx = _ctx()
        payload = {"as_of": "2026-11-25", "scores": {"m": {"AAPL": 1.0}}}
        ctx.context_extras[ps._SIGNAL_MODULE_SCORES_KEY] = payload
        seen = {}
        report = _sleeve_report(
            sleeves=[{"orders": [{"status": "filled"}, {"status": "deferred"},
                                 {"status": "skipped"}]}, {"orders": None}],
            deferred=1)

        async def fake_run(**kw):
            seen.update(kw)
            return report

        written = []
        with mock.patch("execution.module_sleeves.run_module_sleeves", fake_run), \
             mock.patch("execution.module_sleeves.write_targets_file",
                        lambda rep, d: written.append(d)):
            _run(ps.ModuleSleeveStep().run(ctx))
        assert seen["scores_payload"] is payload
        assert ctx.context_extras["module_sleeves"] == {
            "ran": True, "reason": None, "orders": 1, "deferred": 1}
        assert written == [tmp_path]

    def test_runner_failure_is_swallowed(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "MODULE_SLEEVES_ENABLED", True)

        async def boom(**kw):
            raise ValueError("bad payload")

        with mock.patch("execution.module_sleeves.run_module_sleeves", boom):
            _run(ps.ModuleSleeveStep().run(_ctx()))  # must not raise


# ---------------------------------------------------------------------------
# RuleShadowStep
# ---------------------------------------------------------------------------
class TestRuleShadowStep:
    def _patch_stores(self):
        return (
            mock.patch("data.rule_shadow_store.RuleShadowStore", lambda *a, **k: object()),
            mock.patch("data.paper_account_store.PaperAccountStore", lambda *a, **k: object()),
        )

    def test_disabled_flag(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "RULE_STUDIES_ENABLED", False)
        ctx = _ctx(dashboard_df=_dash())
        _run(ps.RuleShadowStep().run(ctx))
        assert "rule_shadow" not in ctx.context_extras

    def test_no_rows_is_a_no_op(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "RULE_STUDIES_ENABLED", True)
        ctx = _ctx(dashboard_df=pd.DataFrame())
        with mock.patch("execution.rule_shadow.run_rule_shadow") as r:
            _run(ps.RuleShadowStep().run(ctx))
        r.assert_not_called()

    @pytest.mark.parametrize("gate", ["synthetic", "abandoned", "dry_run"])
    def test_gated_cycle_writes_nothing(self, monkeypatch, gate):
        monkeypatch.setattr(settings_mod.settings, "RULE_STUDIES_ENABLED", True)
        ctx = _ctx(dashboard_df=_dash(), force_account=(gate == "dry_run"))
        if gate == "synthetic":
            mark_cycle_synthetic(ctx, REASON_MOCK_ENGINE)
        elif gate == "abandoned":
            mark_cycle_abandoned(ctx, "timed out")
        with mock.patch("execution.rule_shadow.run_rule_shadow") as r:
            _run(ps.RuleShadowStep().run(ctx))
        r.assert_not_called()
        assert "rule_shadow" not in ctx.context_extras

    def test_regular_session_uses_broker_clock_and_merges_observe_rows(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "RULE_STUDIES_ENABLED", True)
        observe = pd.DataFrame([{"Symbol": "XOM", "Price": 50.0, "Action Signal": "SELL"}])
        ctx = _ctx(dashboard_df=_dash())
        ctx.context_extras[ps._RULE_STUDY_OBSERVE_ROWS_KEY] = observe
        at = datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc)
        ctx.context_extras[ps._BROKER_MARKET_CLOCK_KEY] = {
            "at": at, "open": True, "session": "regular"}
        ctx.context_extras[ps._ENTRY_CANDIDATES_KEY] = {"candidates": []}
        seen = {}

        def fake_shadow(*, dashboard_df, store, paper_store, now, may_persist,
                        market_open, entry_candidates=None, paper_session=None,
                        quote_book=None, main_ext_quotes=None):
            seen.update(rows=list(dashboard_df["Symbol"]), now=now, open=market_open,
                        session=paper_session, cands=entry_candidates,
                        persist=may_persist(), book=quote_book)
            return {"legs": 0}

        p1, p2 = self._patch_stores()
        with p1, p2, mock.patch("execution.rule_shadow.run_rule_shadow", fake_shadow):
            _run(ps.RuleShadowStep().run(ctx))
        assert seen["rows"] == ["AAPL", "XOM"]
        assert seen["now"] == at and seen["open"] is True
        assert seen["session"] == "regular" and seen["book"] is None
        assert seen["cands"] == {"candidates": []} and seen["persist"] is True
        assert ctx.context_extras["rule_shadow"] == {"legs": 0}

    def test_extended_session_gets_shared_book_and_main_bids(self, monkeypatch):
        from execution.extended_quotes import CTX_BOOK_KEY, ExtendedQuoteBook

        monkeypatch.setattr(settings_mod.settings, "RULE_STUDIES_ENABLED", True)
        ctx = _ctx(dashboard_df=_dash())
        book = ExtendedQuoteBook()
        ctx.context_extras[CTX_BOOK_KEY] = book
        ctx.context_extras[ps._BROKER_MARKET_CLOCK_KEY] = {
            "at": datetime(2026, 11, 25, 13, 0, tzinfo=timezone.utc),
            "open": False, "session": "pre"}
        bids = {"reasons": {}, "bids": {}}
        ctx.context_extras[ps._MAIN_EXT_QUOTES_KEY] = bids
        seen = {}

        def fake_shadow(*, dashboard_df, store, paper_store, now, may_persist,
                        market_open, paper_session=None, quote_book=None,
                        main_ext_quotes=None):
            seen.update(session=paper_session, book=quote_book, bids=main_ext_quotes,
                        open=market_open)
            return {}

        p1, p2 = self._patch_stores()
        with p1, p2, mock.patch("execution.rule_shadow.run_rule_shadow", fake_shadow):
            _run(ps.RuleShadowStep().run(ctx))
        assert seen["session"] == "pre" and seen["book"] is book
        assert seen["bids"] is bids and seen["open"] is False

    def test_extended_session_without_shared_book_builds_its_own(self, monkeypatch):
        from execution.extended_quotes import ExtendedQuoteBook

        monkeypatch.setattr(settings_mod.settings, "RULE_STUDIES_ENABLED", True)
        ctx = _ctx(dashboard_df=_dash())
        ctx.context_extras[ps._BROKER_MARKET_CLOCK_KEY] = {
            "at": datetime(2026, 11, 25, 22, 0, tzinfo=timezone.utc),
            "open": False, "session": "post"}
        seen = {}

        def fake_shadow(*, dashboard_df, store, paper_store, now, may_persist,
                        market_open, paper_session=None, quote_book=None):
            seen["book"] = quote_book
            return {}

        p1, p2 = self._patch_stores()
        with p1, p2, mock.patch("execution.rule_shadow.run_rule_shadow", fake_shadow):
            _run(ps.RuleShadowStep().run(ctx))
        assert isinstance(seen["book"], ExtendedQuoteBook)

    def test_no_clock_falls_back_to_a_fresh_reading(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "RULE_STUDIES_ENABLED", True)
        ctx = _ctx(dashboard_df=_dash())
        seen = {}

        def fake_shadow(*, dashboard_df, store, paper_store, now, may_persist,
                        market_open, paper_session=None):
            seen.update(now=now, open=market_open, session=paper_session)
            return {}

        p1, p2 = self._patch_stores()
        with p1, p2, mock.patch("execution.rule_shadow.run_rule_shadow", fake_shadow), \
             mock.patch("shared.market_hours.is_us_market_open_now", return_value=True), \
             mock.patch("execution.extended_quotes.resolve_paper_session",
                        lambda now, fn: "regular" if fn(now) else None):
            _run(ps.RuleShadowStep().run(ctx))
        assert seen["now"].tzinfo is not None
        assert seen["open"] is True and seen["session"] == "regular"

    def test_timeout_sets_stop_and_records_nothing(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "RULE_STUDIES_ENABLED", True)
        monkeypatch.setattr(settings_mod.settings, "PIPELINE_STEP_TIMEOUT_SECONDS", 0.05)
        ctx = _ctx(dashboard_df=_dash())
        release = threading.Event()
        persisted = []

        def slow_shadow(*, dashboard_df, store, paper_store, now, may_persist, market_open):
            release.wait(2.0)
            persisted.append(may_persist())  # a leftover thread must see False
            return {}

        p1, p2 = self._patch_stores()
        with p1, p2, mock.patch("execution.rule_shadow.run_rule_shadow", slow_shadow):
            _run(ps.RuleShadowStep().run(ctx))
            release.set()
            for _ in range(100):
                if persisted:
                    break
                threading.Event().wait(0.02)
        assert "rule_shadow" not in ctx.context_extras
        assert persisted == [False]

    def test_runner_failure_is_swallowed(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "RULE_STUDIES_ENABLED", True)
        ctx = _ctx(dashboard_df=_dash())

        def boom(**kw):
            raise RuntimeError("db locked")

        p1, p2 = self._patch_stores()
        with p1, p2, mock.patch("execution.rule_shadow.run_rule_shadow", boom):
            _run(ps.RuleShadowStep().run(ctx))  # must not raise
        assert "rule_shadow" not in ctx.context_extras


# ---------------------------------------------------------------------------
# RuleArmSleeveStep and _rule_arm_rows_by_symbol
# ---------------------------------------------------------------------------
class TestRuleArmRowsBySymbol:
    def test_exit_row_beats_earlier_non_exit_row(self):
        a = pd.DataFrame([{"Symbol": "aapl ", "Action Signal": "BUY", "Price": 1.0}])
        b = pd.DataFrame([{"Symbol": "AAPL", "Action Signal": "sell", "Price": 2.0}])
        out = ps._rule_arm_rows_by_symbol([a, b])
        assert list(out) == ["AAPL"]
        assert out["AAPL"]["Price"] == 2.0

    def test_first_row_kept_when_neither_or_both_exit(self):
        a = pd.DataFrame([{"Symbol": "MSFT", "Action Signal": "SELL", "Price": 1.0}])
        b = pd.DataFrame([{"Symbol": "MSFT", "Action Signal": "BUY", "Price": 2.0}])
        assert ps._rule_arm_rows_by_symbol([a, b])["MSFT"]["Price"] == 1.0

    def test_blank_symbols_dropped(self):
        f = pd.DataFrame([{"Symbol": None, "Action Signal": "SELL"},
                          {"Symbol": "  ", "Action Signal": "SELL"}])
        assert ps._rule_arm_rows_by_symbol([f]) == {}


class TestRuleArmSleeveStep:
    @pytest.mark.parametrize("gate", ["synthetic", "abandoned", "dry_run"])
    def test_gated_cycle_never_calls_runner(self, gate):
        ctx = _ctx(dashboard_df=_dash(), force_account=(gate == "dry_run"))
        if gate == "synthetic":
            mark_cycle_synthetic(ctx, REASON_MOCK_ENGINE)
        elif gate == "abandoned":
            mark_cycle_abandoned(ctx, "timed out")
        with mock.patch("execution.rule_arm_sleeves.run_rule_arm_sleeves") as r:
            _run(ps.RuleArmSleeveStep().run(ctx))
        r.assert_not_called()
        assert "rule_arm_sleeves" not in ctx.context_extras

    def test_runs_with_broker_clock_and_dict_summary(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "PIPELINE_STEP_TIMEOUT_SECONDS", 300)
        ctx = _ctx(dashboard_df=_dash())
        at = datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc)
        ctx.context_extras[ps._BROKER_MARKET_CLOCK_KEY] = {"at": at, "open": True}
        seen = {}

        class Report:
            def to_dict(self):
                return {"ran": True}

        async def fake_run(*, entry_candidates, rows_by_symbol, macro_dto, now,
                           market_open, may_persist, deadline_s):
            seen.update(now=now, open=market_open(at), rows=list(rows_by_symbol),
                        persist=may_persist(), deadline=deadline_s)
            return Report()

        with mock.patch("execution.rule_arm_sleeves.run_rule_arm_sleeves", fake_run):
            _run(ps.RuleArmSleeveStep().run(ctx))
        assert seen["now"] == at and seen["open"] is True
        assert seen["rows"] == ["AAPL"] and seen["persist"] is True
        assert seen["deadline"] == pytest.approx(0.8 * 300)
        assert ctx.context_extras["rule_arm_sleeves"] == {"ran": True}

    def test_plain_dict_report_kept_and_no_clock_leaves_runner_to_read_it(self):
        ctx = _ctx(dashboard_df=_dash())
        seen = {}

        async def fake_run(*, entry_candidates, rows_by_symbol, macro_dto, now,
                           market_open, may_persist, deadline_s):
            seen.update(now=now, open=market_open)
            return {"ran": False, "reason": "closed"}

        with mock.patch("execution.rule_arm_sleeves.run_rule_arm_sleeves", fake_run):
            _run(ps.RuleArmSleeveStep().run(ctx))
        assert seen == {"now": None, "open": None}
        assert ctx.context_extras["rule_arm_sleeves"]["reason"] == "closed"

    def test_shared_book_is_passed_when_runner_names_it(self):
        from execution.extended_quotes import CTX_BOOK_KEY, ExtendedQuoteBook

        ctx = _ctx(dashboard_df=_dash())
        book = ExtendedQuoteBook()
        ctx.context_extras[CTX_BOOK_KEY] = book
        seen = {}

        async def fake_run(*, entry_candidates, rows_by_symbol, macro_dto, now,
                           market_open, may_persist, deadline_s, quote_book=None):
            seen["book"] = quote_book
            return {}

        with mock.patch("execution.rule_arm_sleeves.run_rule_arm_sleeves", fake_run):
            _run(ps.RuleArmSleeveStep().run(ctx))
        assert seen["book"] is book

    def test_timeout_records_timed_out_and_stops_ordering(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "PIPELINE_STEP_TIMEOUT_SECONDS", 0.05)
        ctx = _ctx(dashboard_df=_dash())

        async def slow(**kw):
            await asyncio.sleep(2)

        with mock.patch("execution.rule_arm_sleeves.run_rule_arm_sleeves", slow):
            _run(ps.RuleArmSleeveStep().run(ctx))
        assert ctx.context_extras["rule_arm_sleeves"] == {"ran": False, "reason": "timed_out"}

    def test_runner_failure_is_swallowed(self):
        ctx = _ctx(dashboard_df=_dash())

        async def boom(**kw):
            raise RuntimeError("kill switch import failed")

        with mock.patch("execution.rule_arm_sleeves.run_rule_arm_sleeves", boom):
            _run(ps.RuleArmSleeveStep().run(ctx))  # must not raise
        assert "rule_arm_sleeves" not in ctx.context_extras


# ---------------------------------------------------------------------------
# Cross-sectional momentum and module-score / dynamic-weight publishing
# ---------------------------------------------------------------------------
def _closes(n: int, start: float = 100.0, step: float = 0.5) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=n, freq="B")
    return pd.DataFrame({"Close": [start + step * i for i in range(n)]}, index=idx)


class TestComputeXsecMomentum:
    N = 22 + 252 + 5

    def test_skips_missing_empty_closeless_and_short_history(self):
        tech = {
            "NONE": None,
            "EMPTY": pd.DataFrame(),
            "NOCLOSE": pd.DataFrame({"Open": [1.0] * self.N}),
            "SHORT": _closes(100),
            "OK": _closes(self.N),
        }
        raw, ranks = ps._compute_xsec_momentum(tech)
        assert list(raw) == ["OK"]
        assert list(ranks.index) == ["OK"]

    def test_empty_universe_returns_empty_series_not_a_placeholder(self):
        raw, ranks = ps._compute_xsec_momentum({"SHORT": _closes(10)})
        assert raw == {}
        assert ranks.empty

    def test_non_positive_base_price_is_excluded(self):
        bad = _closes(self.N)
        bad.iloc[-(252 + 1), 0] = 0.0
        raw, _ = ps._compute_xsec_momentum({"BAD": bad, "OK": _closes(self.N)})
        assert "BAD" not in raw and "OK" in raw

    def test_formula_and_percentile_rank_order(self):
        lo, hi = _closes(self.N, step=0.1), _closes(self.N, step=1.0)
        raw, ranks = ps._compute_xsec_momentum({"LO": lo, "HI": hi})
        c = hi["Close"]
        assert raw["HI"] == pytest.approx(c.iloc[-23] / c.iloc[-253] - 1.0, abs=1e-12)
        assert ranks["HI"] == pytest.approx(1.0, abs=1e-12)
        assert ranks["LO"] == pytest.approx(0.5, abs=1e-12)

    def test_lookahead_free_last_skip_window_is_ignored(self):
        """Perturbation: mutating the final ``skip_days`` bars must leave the
        12-1m return bit-identical (the signal only uses t-22 and t-252)."""
        base = _closes(self.N)
        before, ranks_before = ps._compute_xsec_momentum({"A": base, "B": _closes(self.N, step=0.2)})
        mutated = base.copy()
        mutated.iloc[-22:, 0] = mutated.iloc[-22:, 0] * 10.0 + 999.0
        after, ranks_after = ps._compute_xsec_momentum({"A": mutated, "B": _closes(self.N, step=0.2)})
        assert after["A"] == before["A"]
        assert after == before
        pd.testing.assert_series_equal(ranks_before, ranks_after)


class TestRefreshDynamicSignalWeights:
    def test_returns_the_decision_block(self):
        ctx = _ctx(macro_dto=SimpleNamespace(market_regime="RISK_ON"))
        ctx.tech_raw = {"AAPL": _closes(5)}
        seen = {}

        def fake_refresh(closes, *, market_regime, persist):
            seen.update(regime=market_regime, persist=persist)
            return {"mode": "x"}

        with mock.patch("signals.dynamic_weights.closes_from_tech_raw", lambda t: {"closes": t}), \
             mock.patch("signals.dynamic_weights.refresh_daily_decision", fake_refresh):
            out = ps._refresh_dynamic_signal_weights(ctx, persist=False)
        assert out == {"mode": "x"}
        assert seen == {"regime": "RISK_ON", "persist": False}

    def test_failure_degrades_to_none(self):
        def boom(*a, **k):
            raise RuntimeError("no closes")

        with mock.patch("signals.dynamic_weights.refresh_daily_decision", boom):
            assert ps._refresh_dynamic_signal_weights(_ctx(), persist=True) is None


class _Out:
    def __init__(self, score):
        self.score = score


class TestModuleScoreRows:
    def test_keeps_only_finite_scores_and_drops_skipped_modules(self, monkeypatch):
        from signals.registry import global_registry

        monkeypatch.setattr(global_registry, "last_pre_compute_skipped", {"disabled_mod"},
                            raising=False)
        results = {
            "AAPL": (0, 0, 0, 0, {"m1": _Out(1.5), "m2": _Out(float("nan")),
                                  "disabled_mod": _Out(3.0), "m3": _Out(None)}),
            "MSFT": (0, 0),                      # too short: no outputs, no crash
            "NVDA": (0, 0, 0, 0, None),
        }
        assert ps._module_score_rows(results) == [("AAPL", "m1", 1.5)]

    def test_none_input_is_empty(self):
        assert ps._module_score_rows(None) == []

    def test_malformed_results_fail_soft(self):
        class Boom:
            def items(self):
                raise RuntimeError("bad")

        assert ps._module_score_rows(Boom()) == []

    def test_registry_unreadable_still_returns_rows(self, monkeypatch):
        import signals.registry as reg

        class Broken:
            @property
            def last_pre_compute_skipped(self):
                raise RuntimeError("broken registry")

        monkeypatch.setattr(reg, "global_registry", Broken())
        rows = ps._module_score_rows({"A": (0, 0, 0, 0, {"m": _Out(2.0)})})
        assert rows == [("A", "m", 2.0)]


class TestPublishModuleScores:
    def test_no_rows_attaches_nothing(self):
        ctx = _ctx(dashboard_df=_dash())
        ps._publish_module_scores(ctx, {})
        assert ps._SIGNAL_MODULE_SCORES_KEY not in ctx.context_extras
        assert ps._SIGNAL_MODULE_SCORES_KEY not in ctx.dashboard_df.attrs

    def test_payload_keyed_by_module_and_uppercase_symbol(self):
        ctx = _ctx(dashboard_df=_dash())
        ps._publish_module_scores(ctx, {"aapl": (0, 0, 0, 0, {"m1": _Out(2.0)})})
        payload = ctx.context_extras[ps._SIGNAL_MODULE_SCORES_KEY]
        assert payload["scores"] == {"m1": {"AAPL": 2.0}}
        assert ctx.dashboard_df.attrs[ps._SIGNAL_MODULE_SCORES_KEY] is payload
        datetime.fromisoformat(payload["as_of"])

    def test_without_dashboard_only_ctx_is_set(self):
        ctx = _ctx()
        ps._publish_module_scores(ctx, {"A": (0, 0, 0, 0, {"m": _Out(1.0)})})
        assert ps._SIGNAL_MODULE_SCORES_KEY in ctx.context_extras

    def test_failure_is_swallowed(self, monkeypatch):
        monkeypatch.setattr(ps, "_module_score_rows",
                            lambda r: (_ for _ in ()).throw(RuntimeError("x")))
        ctx = _ctx()
        ps._publish_module_scores(ctx, {"A": 1})
        assert ps._SIGNAL_MODULE_SCORES_KEY not in ctx.context_extras


class TestPublishDynamicSignalWeights:
    def _agg(self, weights):
        return SimpleNamespace(last_effective_weights=weights)

    def test_effective_weights_drop_non_finite_entries(self):
        ctx = _ctx(dashboard_df=_dash())
        ps._publish_dynamic_signal_weights(
            ctx, self._agg({"a": 0.5, "b": float("nan"), "c": float("inf")}),
            {"mode": "on"}, vectorized_results=None, write_panel=False)
        assert ctx.context_extras[ps._SIGNAL_WEIGHTS_USED_KEY] == {"a": 0.5}
        assert ctx.context_extras[ps._DYNAMIC_SIGNAL_WEIGHTS_KEY] == {"mode": "on"}
        assert ctx.dashboard_df.attrs[ps._SIGNAL_WEIGHTS_USED_KEY] == {"a": 0.5}

    def test_falls_back_to_resolver_when_aggregator_has_none(self):
        ctx = _ctx(dashboard_df=_dash(), macro_dto=SimpleNamespace(market_regime="RISK_OFF"))
        seen = {}

        def fake_resolve(regime):
            seen["regime"] = regime
            return {"x": 1.0}, "static"

        with mock.patch("signals.dynamic_weights.resolve_effective_weights", fake_resolve):
            ps._publish_dynamic_signal_weights(
                ctx, self._agg(None), None, vectorized_results=None, write_panel=False)
        assert seen["regime"] == "RISK_OFF"
        assert ctx.context_extras[ps._SIGNAL_WEIGHTS_USED_KEY] == {"x": 1.0}
        assert ctx.context_extras[ps._DYNAMIC_SIGNAL_WEIGHTS_KEY] is None

    def test_missing_frame_does_not_lose_ctx_extras(self):
        ctx = _ctx(dashboard_df=None)
        ps._publish_dynamic_signal_weights(
            ctx, self._agg({"a": 1.0}), None, vectorized_results=None, write_panel=False)
        assert ctx.context_extras[ps._SIGNAL_WEIGHTS_USED_KEY] == {"a": 1.0}

    def test_resolver_failure_is_swallowed(self):
        ctx = _ctx(dashboard_df=_dash())
        with mock.patch("signals.dynamic_weights.resolve_effective_weights",
                        side_effect=RuntimeError("x")):
            ps._publish_dynamic_signal_weights(
                ctx, self._agg(None), None, vectorized_results=None, write_panel=False)
        assert ps._SIGNAL_WEIGHTS_USED_KEY not in ctx.context_extras

    def _panel_patches(self, trading_day: bool, store):
        return (
            mock.patch("shared.market_hours.et_session_date",
                       lambda now: datetime(2026, 11, 25).date()),
            mock.patch("signals.dynamic_weights.is_trading_day", lambda d: trading_day),
            mock.patch("data.signal_score_panel_store.SignalScorePanelStore", store),
        )

    def test_panel_row_written_on_a_trading_day(self):
        calls = []

        class Store:
            def write_day(self, day, rows, run_id):
                calls.append((day, rows))
                return len(rows)

        results = {"A": (0, 0, 0, 0, {"m": _Out(1.0)})}
        p = self._panel_patches(True, Store)
        with p[0], p[1], p[2]:
            ps._publish_dynamic_signal_weights(
                _ctx(dashboard_df=_dash()), self._agg({"a": 1.0}), None,
                vectorized_results=results, write_panel=True)
        assert calls == [(datetime(2026, 11, 25).date(), [("A", "m", 1.0)])]

    def test_non_trading_day_writes_no_panel(self):
        class Store:
            def write_day(self, *a, **k):
                raise AssertionError("must not write on a non-trading day")

        p = self._panel_patches(False, Store)
        with p[0], p[1], p[2]:
            ps._publish_dynamic_signal_weights(
                _ctx(dashboard_df=_dash()), self._agg({"a": 1.0}), None,
                vectorized_results={"A": (0, 0, 0, 0, {"m": _Out(1.0)})}, write_panel=True)

    def test_no_finite_rows_writes_no_panel(self):
        class Store:
            def write_day(self, *a, **k):
                raise AssertionError("no rows to write")

        p = self._panel_patches(True, Store)
        with p[0], p[1], p[2]:
            ps._publish_dynamic_signal_weights(
                _ctx(dashboard_df=_dash()), self._agg({"a": 1.0}), None,
                vectorized_results={"A": (0, 0, 0, 0, {"m": _Out(float("nan"))})},
                write_panel=True)

    def test_panel_store_failure_is_swallowed(self):
        class Store:
            def write_day(self, *a, **k):
                raise RuntimeError("db locked")

        p = self._panel_patches(True, Store)
        with p[0], p[1], p[2]:
            ps._publish_dynamic_signal_weights(
                _ctx(dashboard_df=_dash()), self._agg({"a": 1.0}), None,
                vectorized_results={"A": (0, 0, 0, 0, {"m": _Out(1.0)})}, write_panel=True)


# ---------------------------------------------------------------------------
# AdvisoryOverlayStep and its helpers
# ---------------------------------------------------------------------------
class TestAdvisoryHelpers:
    def test_precomputed_off_or_missing_row_is_all_none(self):
        row = {"GARCH_Vol": 0.2, "Forecast_30": 10.0, "Forecast_30_Is_Fallback": True}
        assert ps._select_precomputed_for_row(row, False) == (None, None, None)
        assert ps._select_precomputed_for_row(None, True) == (None, None, None)

    def test_precomputed_passes_row_values_and_only_real_bool_fallback(self):
        row = {"GARCH_Vol": 0.2, "Forecast_30": 10.0, "Forecast_30_Is_Fallback": True}
        assert ps._select_precomputed_for_row(row, True) == (0.2, 10.0, True)
        nan_row = dict(row, Forecast_30_Is_Fallback=float("nan"))
        assert ps._select_precomputed_for_row(nan_row, True)[2] is None
        assert ps._select_precomputed_for_row({}, True) == (None, None, None)

    def test_empty_account_snapshot_has_no_positions(self):
        snap = ps._empty_account_snapshot()
        assert snap.positions == {}
        assert snap.fetched_at.tzinfo is not None

    def test_benchmark_bars_none_when_absent_or_empty(self):
        from pipeline.advisory_inputs import BENCHMARK_SYMBOL

        assert ps._cycle_benchmark_bars(_ctx()) is None
        assert ps._cycle_benchmark_bars(
            _ctx(tech_raw={BENCHMARK_SYMBOL: pd.DataFrame()})) is None
        bars = _closes(3)
        assert ps._cycle_benchmark_bars(_ctx(tech_raw={BENCHMARK_SYMBOL: bars})) is bars

    def test_cycle_bars_for_advisory_gates(self, monkeypatch):
        good, empty = _closes(3), pd.DataFrame()
        ctx = _ctx(tech_raw={"A": good, "B": empty, "C": pd.DataFrame({"Open": [1.0]})})
        with mock.patch("pipeline.advisory_inputs.advisory_bars_lookback_days", lambda: 450):
            monkeypatch.setattr(settings_mod.settings, "BARS_BACKFILL_DAYS", 450)
            assert ps._cycle_bars_for_advisory(ctx, ["A", "B", "C", "Z"]) == {"A": good}
            # Since 2026-12-21 a short setting is floored to the same 450-day
            # window (data/bars_window.py), so the cycle's bars stand in.
            monkeypatch.setattr(settings_mod.settings, "BARS_BACKFILL_DAYS", 200)
            assert ps._cycle_bars_for_advisory(ctx, ["A"]) == {"A": good}
            monkeypatch.setattr(settings_mod.settings, "BARS_BACKFILL_DAYS", 450)
            mark_cycle_synthetic(ctx, REASON_MOCK_ENGINE)
            assert ps._cycle_bars_for_advisory(ctx, ["A"]) == {}
        # A pipeline window that differs from the advisory window must not
        # stand in for it (the guard stays should the two rules diverge).
        ctx2 = _ctx(tech_raw={"A": good})
        with mock.patch("pipeline.advisory_inputs.advisory_bars_lookback_days", lambda: 600):
            monkeypatch.setattr(settings_mod.settings, "BARS_BACKFILL_DAYS", 450)
            assert ps._cycle_bars_for_advisory(ctx2, ["A"]) == {}

    def test_cycle_bars_failure_falls_back_to_full_fetch(self, monkeypatch):
        # An unreadable setting now serves the 450-day floor rather than
        # raising, so the failure is simulated in the window rule itself.
        def _boom():
            raise RuntimeError("window rule unavailable")

        monkeypatch.setattr("data.bars_window.serving_lookback_days", _boom)
        assert ps._cycle_bars_for_advisory(_ctx(tech_raw={"A": _closes(3)}), ["A"]) == {}


def _rec(action="BUY", conviction=0.9, pos=0.04):
    return SimpleNamespace(action=action, conviction=conviction, rationale="because",
                           suggested_position_pct=pos, data_quality="FULL")


class TestAdvisoryOverlayStep:
    @pytest.fixture(autouse=True)
    def _patch_io(self, monkeypatch):
        self.evaluate_calls = []
        self.fetched = []
        monkeypatch.setattr(settings_mod.settings, "ADVISORY_REUSE_PIPELINE_COMPUTE", False)
        monkeypatch.setattr(settings_mod.settings, "ADVISORY_MAX_CONCURRENCY", 1)
        self._stack = [
            mock.patch("data.market_data.get_provider", return_value=object()),
            mock.patch("execution.agentic_holdings.load_agentic_positions",
                       return_value={"RHX": SimpleNamespace(symbol="RHX")}),
            mock.patch("pipeline.advisory_inputs.fetch_bars_for_universe",
                       side_effect=self._fetch),
            mock.patch("pipeline.advisory_inputs.build_context_extras",
                       return_value={"ctx": 1}),
            mock.patch("pipeline.advisory_inputs.advisory_bars_lookback_days",
                       return_value=450),
        ]
        monkeypatch.setattr(settings_mod.settings, "BARS_BACKFILL_DAYS", 450)
        for p in self._stack:
            p.start()
        yield
        for p in reversed(self._stack):
            p.stop()

    def _fetch(self, symbols, market):
        self.fetched.append(list(symbols))
        return {s: _closes(3) for s in symbols}

    def _ctx(self, symbols=("AAPL", "MSFT"), **kw):
        df = pd.DataFrame({"Symbol": list(symbols), "Price": [10.0] * len(symbols),
                           "GARCH_Vol": [0.2] * len(symbols),
                           "Forecast_30": [11.0] * len(symbols)})
        ctx = _ctx(dashboard_df=df, symbols=list(symbols), macro_dto=SimpleNamespace(), **kw)
        return ctx

    def _evaluate(self, **overrides):
        def fake(**kw):
            self.evaluate_calls.append(kw)
            if kw["symbol"] == "MSFT" and overrides.get("fail_msft"):
                raise ValueError("msft model missing")
            return _rec()

        return mock.patch("engine.advisory.evaluate", fake)

    def test_empty_dashboard_is_a_no_op(self):
        ctx = _ctx(dashboard_df=pd.DataFrame())
        ps.AdvisoryOverlayStep().run(ctx)
        assert "advisory_overlay_ok" not in ctx.context_extras

    def test_happy_path_fills_columns_and_empty_account_for_missing_snapshot(self):
        ctx = self._ctx()
        with self._evaluate():
            ps.AdvisoryOverlayStep().run(ctx)
        assert ctx.context_extras["advisory_overlay_ok"] is True
        assert [r.action for r in ctx.recommendations] == ["BUY", "BUY"]
        assert list(ctx.dashboard_df["Advisory_Action"]) == ["BUY", "BUY"]
        assert ctx.dashboard_df["Advisory_Conviction"].tolist() == [0.9, 0.9]
        assert ctx.snapshot.positions == {}  # empty account, not a crash
        assert ctx.context_extras["advisory_context_extras"] == {"ctx": 1}
        assert set(ctx.bars_dict) == {"AAPL", "MSFT"}
        assert ctx.context_extras["agentic_positions"].keys() == {"RHX"}
        assert self.evaluate_calls[0]["macro_dto_is_fallback"] is False

    def test_failed_symbol_is_recorded_and_left_nan_not_zero(self):
        ctx = self._ctx()
        with self._evaluate(fail_msft=True):
            ps.AdvisoryOverlayStep().run(ctx)
        assert [e["symbol"] for e in ctx.errors] == ["MSFT"]
        assert ctx.errors[0]["error_type"] == "ValueError"
        assert ctx.errors[0]["stage"] == "advisory_evaluate"
        df = ctx.dashboard_df.set_index("Symbol")
        assert df.loc["AAPL", "Advisory_Action"] == "BUY"
        assert df.loc["MSFT", "Advisory_Action"] == ""
        assert pd.isna(df.loc["MSFT", "Advisory_Conviction"])
        assert pd.isna(df.loc["MSFT", "Advisory_Position_Pct"])
        assert ctx.context_extras["advisory_overlay_ok"] is True

    def test_abandoned_cycle_evaluates_nothing(self):
        ctx = self._ctx()
        mark_cycle_abandoned(ctx, "step timed out")
        with self._evaluate():
            ps.AdvisoryOverlayStep().run(ctx)
        assert self.evaluate_calls == []
        assert ctx.recommendations == [] and ctx.errors == []

    def test_dashboard_only_symbol_is_still_evaluated_and_missing_bars_fetched(self):
        ctx = self._ctx(symbols=("AAPL",))
        ctx.dashboard_df = pd.DataFrame({"Symbol": ["AAPL", "zzz"], "Price": [1.0, 2.0]})
        ctx.tech_raw = {"AAPL": _closes(3)}
        with self._evaluate():
            ps.AdvisoryOverlayStep().run(ctx)
        assert [c["symbol"] for c in self.evaluate_calls] == ["AAPL", "ZZZ"]
        assert self.fetched == [["ZZZ"]]  # AAPL's bars came from the cycle, not a refetch

    def test_reuse_pipeline_compute_passes_row_values(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "ADVISORY_REUSE_PIPELINE_COMPUTE", True)
        ctx = self._ctx(symbols=("AAPL",))
        with self._evaluate():
            ps.AdvisoryOverlayStep().run(ctx)
        call = self.evaluate_calls[0]
        assert call["precomputed_garch"] == 0.2 and call["precomputed_forecast"] == 11.0
        assert call["precomputed_forecast_is_fallback"] is None

    def test_missing_macro_dto_is_resolved_once_and_flagged_fallback(self):
        ctx = self._ctx()
        ctx.macro_dto = None
        resolved = SimpleNamespace(tag="resolved")
        with self._evaluate(), \
             mock.patch("engine.advisory._resolve_missing_macro_dto", return_value=resolved) as r:
            ps.AdvisoryOverlayStep().run(ctx)
        r.assert_called_once()
        assert all(c["macro_dto"] is resolved and c["macro_dto_is_fallback"] is True
                   for c in self.evaluate_calls)

    def test_synthetic_cycle_does_not_persist_forecasts(self):
        ctx = self._ctx(symbols=("AAPL",))
        mark_cycle_synthetic(ctx, REASON_MOCK_ENGINE)
        with self._evaluate():
            ps.AdvisoryOverlayStep().run(ctx)
        assert self.evaluate_calls[0]["persist_forecast"] is False

    def test_parallel_workers_keep_universe_order(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "ADVISORY_MAX_CONCURRENCY", 4)
        syms = ("A", "B", "C", "D")
        ctx = self._ctx(symbols=syms)
        with self._evaluate():
            ps.AdvisoryOverlayStep().run(ctx)
        assert len(ctx.recommendations) == 4
        assert list(ctx.dashboard_df["Advisory_Action"]) == ["BUY"] * 4

    def test_loop_failure_leaves_overlay_flag_unset_so_queue_skips(self):
        ctx = self._ctx()
        with mock.patch("pipeline.advisory_inputs.build_context_extras",
                        side_effect=RuntimeError("fred down")):
            ps.AdvisoryOverlayStep().run(ctx)  # must not raise
        assert "advisory_overlay_ok" not in ctx.context_extras
        assert ps.AgenticQueueStep.cycle_skip_reason(ctx) is not None

    def test_progress_reporter_is_advanced_per_symbol(self):
        class Progress:
            def __init__(self):
                self.msgs = []

            def start_stage(self, name, symbols_total):
                self.msgs.append(("start", name, symbols_total))

            def advance_symbol(self, msg):
                self.msgs.append(msg)

        ctx = self._ctx(symbols=("AAPL", "MSFT"))
        ctx.progress = Progress()
        with self._evaluate(fail_msft=True):
            ps.AdvisoryOverlayStep().run(ctx)
        assert ("start", "execution", 2) in ctx.progress.msgs
        assert "Advisory: AAPL" in ctx.progress.msgs
        assert "Advisory: MSFT (failed)" in ctx.progress.msgs


# ---------------------------------------------------------------------------
# Rule-study observe-only symbols
# ---------------------------------------------------------------------------
class TestObserveSetAndSplit:
    def test_observe_set_normalises_case_and_whitespace(self):
        ctx = _ctx()
        ctx.context_extras[ps._RULE_STUDY_OBSERVE_ONLY_KEY] = [" xom ", "Cvx"]
        assert ps._observe_set(ctx) == {"XOM", "CVX"}
        assert ps._observe_set(_ctx()) == set()

    def test_without_observe_keeps_benchmark_bars_but_not_benchmark_fundamentals(self):
        bars = _closes(3)
        ctx = _ctx(symbols=["AAPL", "xom"],
                   tech_raw={"AAPL": bars, "XOM": bars, "SPY": bars},
                   fund_raw={"AAPL": {"info": {}}, "XOM": {"info": {}}, "SPY": {"info": {}}})
        tickers, tech, fund = ps._without_rule_study_observe(ctx, {"XOM", "SPY"})
        assert tickers == ["AAPL"]
        assert set(tech) == {"AAPL", "SPY"}       # benchmark bars stay
        assert set(fund) == {"AAPL"}              # benchmark fundamentals do not

    def test_without_observe_passes_non_dict_inputs_through(self):
        ctx = _ctx(symbols=["A"], tech_raw=None, fund_raw=None)
        assert ps._without_rule_study_observe(ctx, {"X"}) == (["A"], None, None)

    def test_split_moves_rows_symbols_and_module_scores(self):
        df = pd.DataFrame({"Symbol": ["AAPL", "XOM"], "Price": [1.0, 2.0]})
        df.attrs["marker"] = "kept"
        ctx = _ctx(dashboard_df=df, symbols=["AAPL", "XOM"])
        ctx.context_extras[ps._RULE_STUDY_OBSERVE_ONLY_KEY] = {"XOM"}
        ctx.context_extras[ps._SIGNAL_MODULE_SCORES_KEY] = {
            "scores": {"m": {"AAPL": 1.0, "XOM": 2.0}}}
        ps._split_rule_study_observe_rows(ctx)
        assert list(ctx.dashboard_df["Symbol"]) == ["AAPL"]
        assert ctx.dashboard_df.attrs["marker"] == "kept"
        assert list(ctx.context_extras[ps._RULE_STUDY_OBSERVE_ROWS_KEY]["Symbol"]) == ["XOM"]
        assert ctx.symbols == ["AAPL"]
        assert ctx.context_extras[ps._SIGNAL_MODULE_SCORES_KEY]["scores"] == {"m": {"AAPL": 1.0}}

    def test_split_keeps_rows_the_observe_pass_already_stored(self):
        df = pd.DataFrame({"Symbol": ["AAPL", "XOM", "CVX"], "Price": [1.0, 2.0, 3.0]})
        prior = pd.DataFrame({"Symbol": ["XOM"], "Price": [99.0]})
        ctx = _ctx(dashboard_df=df, symbols=["AAPL"])
        ctx.context_extras[ps._RULE_STUDY_OBSERVE_ONLY_KEY] = {"XOM", "CVX"}
        ctx.context_extras[ps._RULE_STUDY_OBSERVE_ROWS_KEY] = prior
        ps._split_rule_study_observe_rows(ctx)
        rows = ctx.context_extras[ps._RULE_STUDY_OBSERVE_ROWS_KEY].set_index("Symbol")
        assert rows.loc["XOM", "Price"] == 99.0      # the prior row wins
        assert rows.loc["CVX", "Price"] == 3.0
        assert list(ctx.dashboard_df["Symbol"]) == ["AAPL"]

    def test_split_without_observe_symbols_is_a_no_op(self):
        df = _dash()
        ctx = _ctx(dashboard_df=df, symbols=["AAPL"])
        ps._split_rule_study_observe_rows(ctx)
        assert ctx.dashboard_df is df

    def test_split_failure_still_drops_the_observe_rows(self, monkeypatch):
        df = pd.DataFrame({"Symbol": ["AAPL", "XOM"], "Price": [1.0, 2.0]})
        ctx = _ctx(dashboard_df=df, symbols=["AAPL", "XOM"])
        ctx.context_extras[ps._RULE_STUDY_OBSERVE_ONLY_KEY] = {"XOM"}
        # a non-frame "prior" with a bad concat path forces the except branch
        ctx.context_extras[ps._RULE_STUDY_OBSERVE_ROWS_KEY] = pd.DataFrame(
            {"Symbol": ["ZZZ"], "Price": [1.0]})
        with mock.patch.object(pd, "concat", side_effect=RuntimeError("concat broke")):
            ps._split_rule_study_observe_rows(ctx)
        assert list(ctx.dashboard_df["Symbol"]) == ["AAPL"]
        assert ctx.symbols == ["AAPL"]


class TestRunRuleStudyObservePass:
    def _ctx_with_observe(self):
        ctx = _ctx(symbols=["AAPL", "XOM"], tech_raw={"AAPL": _closes(3), "XOM": _closes(3),
                                                       "SPY": _closes(3)},
                   fund_raw={"XOM": {"info": {"a": 1}}, "AAPL": {"info": {}}})
        return ctx

    def test_nothing_to_observe_or_unpersistable_cycle_returns_none(self):
        ctx = self._ctx_with_observe()
        assert ps._run_rule_study_observe_pass(ctx, set(), None) is None
        mark_cycle_synthetic(ctx, REASON_MOCK_ENGINE)
        assert ps._run_rule_study_observe_pass(ctx, {"XOM"}, None) is None

    def test_observe_symbol_not_in_universe_returns_none(self):
        ctx = self._ctx_with_observe()
        assert ps._run_rule_study_observe_pass(ctx, {"NOPE"}, None) is None

    def test_success_runs_three_steps_on_an_isolated_context(self, monkeypatch):
        ctx = self._ctx_with_observe()
        seen = {"steps": []}

        def make(name):
            def run(self, obs):
                seen["steps"].append(name)
                seen["obs"] = obs
                if name == "forecast":
                    obs.dashboard_df = pd.DataFrame({"Symbol": ["XOM"], "Price": [5.0]})
            return run

        monkeypatch.setattr(ps.TrendVolatilityStep, "run", make("trend"))
        monkeypatch.setattr(ps.ProcessingStep, "run", make("processing"))
        monkeypatch.setattr(ps.ForecastingStep, "run", make("forecast"))
        monkeypatch.setattr(ps, "_score_rule_study_observe_rows", lambda o, s: 1)
        out = ps._run_rule_study_observe_pass(ctx, {"XOM"}, object())
        assert seen["steps"] == ["trend", "processing", "forecast"]
        obs = seen["obs"]
        assert obs.symbols == ["XOM"]
        assert set(obs.tech_raw) == {"XOM", "SPY"}          # observe + benchmark only
        assert set(obs.fund_raw) == {"XOM"}
        assert obs.context_extras[ps._RULE_STUDY_OBSERVE_PASS_KEY] is True
        assert list(out["Symbol"]) == ["XOM"]
        # the tradeable context is untouched
        assert ps._RULE_STUDY_OBSERVE_PASS_KEY not in ctx.context_extras

    def test_abandonment_shared_with_the_inner_context_stops_the_pass(self, monkeypatch):
        ctx = self._ctx_with_observe()
        ran = []

        def run_and_abandon(self, obs):
            ran.append("trend")
            mark_cycle_abandoned(ctx, "outer timed out")

        monkeypatch.setattr(ps.TrendVolatilityStep, "run", run_and_abandon)
        monkeypatch.setattr(ps.ProcessingStep, "run", lambda s, o: ran.append("processing"))
        assert ps._run_rule_study_observe_pass(ctx, {"XOM"}, None) is None
        assert ran == ["trend"]

    def test_empty_result_frame_returns_none(self, monkeypatch):
        ctx = self._ctx_with_observe()
        for cls in (ps.TrendVolatilityStep, ps.ProcessingStep, ps.ForecastingStep):
            monkeypatch.setattr(cls, "run", lambda s, o: setattr(o, "dashboard_df", pd.DataFrame()))
        assert ps._run_rule_study_observe_pass(ctx, {"XOM"}, None) is None

    def test_step_failure_returns_none_instead_of_raising(self, monkeypatch):
        ctx = self._ctx_with_observe()

        def boom(self, obs):
            raise RuntimeError("fit failed")

        monkeypatch.setattr(ps.TrendVolatilityStep, "run", boom)
        assert ps._run_rule_study_observe_pass(ctx, {"XOM"}, None) is None


class _FakeStrategyEngine:
    """Hand-written stand-in: evaluate_security keyed by ticker, no store."""

    def __init__(self):
        self.calls = []

    @property
    def transactions_store(self):
        raise RuntimeError("no ledger in this test")

    def evaluate_security(self, *, bar, fundamentals, macro, robinhood_position,
                          precomputed_signal_tuple, context_extras, **kw):
        self.calls.append(bar.ticker)
        if bar.ticker == "FAIL":
            raise ValueError("scoring blew up")
        return {"Action Signal": "SELL", "Action_Signal_Pre_Macro": "SELL",
                "Advice": "exit", "Kelly Target": 0.02, "Score": -40.0}


class TestScoreRuleStudyObserveRows:
    def _obs(self, symbols):
        obs = _ctx()
        obs.dashboard_df = pd.DataFrame({"Symbol": symbols, "Price": [10.0] * len(symbols)})
        obs.symbols = list(symbols)
        obs.tech_raw = {s: _closes(3) for s in symbols}
        obs.engine_context = SimpleNamespace(strategy_engine=_FakeStrategyEngine())
        return obs

    def test_unpriced_and_failing_rows_stay_unscored_never_guessed(self, monkeypatch):
        obs = self._obs(["XOM", "NOPRICE", "FAIL", "MISSING"])
        vec = pd.DataFrame({"current_price": [10.0, float("nan"), 10.0]},
                           index=["XOM", "NOPRICE", "FAIL"])
        monkeypatch.setattr(ps, "_build_scoring_inputs", lambda df, f, t: (vec, {}))
        monkeypatch.setattr(ps, "_evaluate_security_kwargs", lambda row: {})
        with mock.patch("pipeline.advisory_inputs.build_scoring_edge_ratio_map", return_value={}):
            n = ps._score_rule_study_observe_rows(obs, None)
        assert n == 1
        df = obs.dashboard_df.set_index("Symbol")
        assert df.loc["XOM", "Action Signal"] == "SELL"
        assert df.loc["XOM", "Kelly Target"] == pytest.approx(0.02, abs=1e-12)
        for sym in ("NOPRICE", "FAIL", "MISSING"):
            assert df.loc[sym, "Action Signal"] == ""
            assert pd.isna(df.loc[sym, "Kelly Target"]) and pd.isna(df.loc[sym, "Score"])
        assert pd.isna(df.loc["XOM", "Edge Ratio"])      # no measured edge, not 0.0
        assert obs.engine_context.strategy_engine.calls == ["XOM", "FAIL"]

    def test_abandoned_cycle_scores_nothing(self, monkeypatch):
        obs = self._obs(["XOM"])
        mark_cycle_abandoned(obs, "timed out")
        vec = pd.DataFrame({"current_price": [10.0]}, index=["XOM"])
        monkeypatch.setattr(ps, "_build_scoring_inputs", lambda df, f, t: (vec, {}))
        with mock.patch("pipeline.advisory_inputs.build_scoring_edge_ratio_map", return_value={}):
            assert ps._score_rule_study_observe_rows(obs, None) == 0
        assert obs.dashboard_df["Action Signal"].tolist() == [""]


# ---------------------------------------------------------------------------
# Small dashboard helpers
# ---------------------------------------------------------------------------
class TestFiniteNumber:
    @pytest.mark.parametrize("value,expected", [
        (1, True), (0.0, True), (np.float64(2.5), True),
        (float("nan"), False), (float("inf"), False), (None, False),
        (True, False), (np.bool_(True), False), ("1.0", False), (object(), False),
    ])
    def test_cases(self, value, expected):
        assert ps._finite_number(value) is expected


class TestRealPositionSizes:
    def _df(self):
        return pd.DataFrame({"Symbol": ["aapl", "MSFT"], "Price": [10.0, 20.0],
                             "VaR 95": [-0.03, float("nan")]})

    def test_unknown_holdings_leave_position_size_nan(self):
        df = self._df()
        assert ps._apply_real_position_sizes(df, None) == []
        assert df["position_size"].isna().all()

    def test_known_holdings_give_market_value_and_zero_for_flat(self):
        df = self._df()
        assert ps._apply_real_position_sizes(df, {"AAPL": -3.0}) == []
        assert df["position_size"].tolist() == [30.0, 0.0]
        assert df.loc[0, "stop_loss_pct"] == pytest.approx(0.03, abs=1e-12)
        assert pd.isna(df.loc[1, "stop_loss_pct"])

    def test_held_symbol_outside_the_universe_makes_the_whole_book_unmeasured(self):
        df = self._df()
        assert ps._apply_real_position_sizes(df, {"AAPL": 1.0, "ZZZ": 5.0}) == ["ZZZ"]
        assert df["position_size"].isna().all()

    def test_no_var_column_gives_nan_stop_not_an_invented_default(self):
        df = pd.DataFrame({"Symbol": ["AAPL"], "Price": [10.0]})
        ps._apply_real_position_sizes(df, {})
        assert df["stop_loss_pct"].isna().all()

    def test_underscore_var_column_is_used(self):
        df = pd.DataFrame({"Symbol": ["AAPL"], "Price": [10.0], "VaR_95": [-0.05]})
        ps._apply_real_position_sizes(df, {})
        assert df.loc[0, "stop_loss_pct"] == pytest.approx(0.05, abs=1e-12)


class TestPaperLedgerReaders:
    def test_holdings_unreadable_is_none_not_empty(self):
        with mock.patch("data.paper_account_store.PaperAccountStore",
                        side_effect=RuntimeError("db locked")):
            assert ps._paper_pipeline_holdings() is None

    @pytest.mark.parametrize("equity,expected", [
        (12345.5, 12345.5), (0.0, None), (-5.0, None), (float("nan"), None),
        (float("inf"), None),
    ])
    def test_equity_must_be_finite_and_positive(self, equity, expected):
        class Store:
            def __init__(self, *a, **k):
                pass

            def get_account(self):
                return SimpleNamespace(equity=equity)

        with mock.patch("data.paper_account_store.PaperAccountStore", Store):
            assert ps._paper_account_equity() == expected

    def test_equity_unreadable_is_none(self):
        with mock.patch("data.paper_account_store.PaperAccountStore",
                        side_effect=RuntimeError("no db")):
            assert ps._paper_account_equity() is None


class TestInsufficientDataLabels:
    def test_only_hold_rows_with_missing_core_inputs_are_labelled(self):
        from signals.aggregator import INSUFFICIENT_DATA_TEXT

        df = pd.DataFrame({
            "Symbol": ["A", "B", "C"], "Action Signal": ["HOLD", "BUY", "HOLD"],
            "Advice": ["x", "y", "z"], "Actionable Advice Signal": ["x", "y", "z"]})
        ps._apply_insufficient_data_labels(df, {"A": ["RSI", "MACD"], "B": ["RSI"]})
        assert df.loc[0, "Advice"].startswith(INSUFFICIENT_DATA_TEXT)
        assert "RSI, MACD" in df.loc[0, "Advice"]
        assert df.loc[0, "Action Signal"] == "HOLD"          # vocabulary unchanged
        assert df["Advice"].tolist()[1:] == ["y", "z"]       # BUY and unflagged HOLD untouched

    def test_empty_or_non_matching_is_a_no_op(self):
        df = pd.DataFrame({"Symbol": ["A"], "Action Signal": ["BUY"], "Advice": ["y"],
                           "Actionable Advice Signal": ["y"]})
        ps._apply_insufficient_data_labels(df, {})
        ps._apply_insufficient_data_labels(df, {"A": ["RSI"]})
        assert df.loc[0, "Advice"] == "y"


class TestUniverseFunnelAndBenchmarkRows:
    def test_funnel_warning_only_when_more_than_half_dropped(self, caplog):
        with caplog.at_level("WARNING", logger="ProductionPipeline"):
            ps._warn_on_universe_funnel_drop(10, 6, "forecast")
            ps._warn_on_universe_funnel_drop(0, 0, "none")
            ps._warn_on_universe_funnel_drop(5, 9, "grow")
            assert not caplog.records
            ps._warn_on_universe_funnel_drop(10, 2, "forecast")
        assert len(caplog.records) == 1 and "dropped 8/10" in caplog.records[0].getMessage()

    def test_funnel_warning_never_raises_on_bad_input(self):
        ps._warn_on_universe_funnel_drop("x", None, "stage")  # type: ignore[arg-type]

    def test_benchmark_only_row_dropped_unless_in_universe(self):
        df = pd.DataFrame({"Symbol": ["AAPL", "spy"], "Price": [1.0, 2.0]})
        out = ps._drop_benchmark_only_rows(df, ["AAPL"], ("SPY",))
        assert out["Symbol"].tolist() == ["AAPL"]
        kept = ps._drop_benchmark_only_rows(df, ["AAPL", "spy"], ("SPY",))
        assert kept is df

    def test_empty_universe_still_drops_the_benchmark(self):
        df = pd.DataFrame({"Symbol": ["SPY"], "Price": [1.0]})
        assert ps._drop_benchmark_only_rows(df, None, ("SPY",)).empty

    def test_degenerate_inputs_return_the_frame_unchanged(self):
        assert ps._drop_benchmark_only_rows(None, [], ("SPY",)) is None
        empty = pd.DataFrame()
        assert ps._drop_benchmark_only_rows(empty, [], ("SPY",)) is empty
        no_sym = pd.DataFrame({"Price": [1.0]})
        assert ps._drop_benchmark_only_rows(no_sym, [], ("SPY",)) is no_sym

    def test_scan_helpers_collect_markers_and_ignore_garbage(self):
        stale, partial = _closes(2), _closes(2)
        stale.attrs[ps._STALE_BAR_ATTR] = "2026-11-20"
        partial.attrs[ps._PARTIAL_BAR_ATTR] = "2026-11-24"
        tech = {"S": stale, "P": partial, "OK": _closes(2), "BAD": "not a frame"}
        assert ps._collect_stale_bars(tech) == {"S": "2026-11-20"}
        assert ps._collect_partial_bars(tech) == {"P": "2026-11-24"}
        assert ps._collect_stale_bars(None) == {}
        assert ps._collect_partial_bars(None) == {}

    def test_fund_raw_counts_only_non_empty_info(self):
        raw = {"A": {"info": {"x": 1}}, "B": {"info": {}}, "C": "junk", "D": {"info": None}}
        assert ps._count_fund_raw_with_info(raw) == (1, 3)
        assert ps._count_fund_raw_with_info(None) == (0, 0)


# ---------------------------------------------------------------------------
# Broker market clock helpers and BrokerExecutionStep
# ---------------------------------------------------------------------------
class TestBrokerMarketClock:
    def test_regular_reading_recorded_with_a_shared_quote_book(self):
        # The regular session shares a book too (paper-stale-exit-bid-ask):
        # the paper broker prices a stale-FMP-quote order off its bid/ask.
        ctx = _ctx()
        with mock.patch("shared.market_hours.is_us_market_open_now", return_value=True), \
             mock.patch("shared.market_hours.paper_session", return_value="regular"):
            clock = ps._record_broker_market_clock(ctx)
        assert clock["open"] is True and clock["session"] == "regular"
        assert ctx.context_extras[ps._BROKER_MARKET_CLOCK_KEY] is clock
        assert ps._cycle_quote_book(ctx) is not None
        assert ps._cycle_clock(ctx) is clock

    def test_extended_session_creates_one_shared_book_with_budget(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "PAPER_EXT_CYCLE_QUOTE_BUDGET_SECONDS", 33.0)
        ctx = _ctx()
        with mock.patch("shared.market_hours.is_us_market_open_now", return_value=False), \
             mock.patch("shared.market_hours.paper_session", return_value="pre"):
            ps._record_broker_market_clock(ctx)
            book = ps._cycle_quote_book(ctx)
            assert book is not None
            ps._record_broker_market_clock(ctx)   # second read keeps the same book
            assert ps._cycle_quote_book(ctx) is book
        assert ps._clock_kwargs(ctx, lambda quote_book=None: None) == {"quote_book": book}
        assert ps._clock_kwargs(ctx, lambda: None) == {}   # runner doesn't name it
        ps._log_ext_book_stats(ctx, "execution")
        assert ctx.context_extras["ext_quote_stats"]["after"] == "execution"

    def test_session_clock_failure_fails_closed_for_extended_hours(self):
        ctx = _ctx()
        with mock.patch("shared.market_hours.is_us_market_open_now", return_value=False), \
             mock.patch("shared.market_hours.paper_session", side_effect=RuntimeError("fmp down")):
            clock = ps._record_broker_market_clock(ctx)
        assert clock["session"] is None            # closed, never a guessed pre/post
        with mock.patch("shared.market_hours.is_us_market_open_now", return_value=True), \
             mock.patch("shared.market_hours.paper_session", side_effect=RuntimeError("fmp down")):
            assert ps._record_broker_market_clock(_ctx())["session"] == "regular"

    def test_unreadable_clock_returns_none(self):
        with mock.patch("shared.market_hours.is_us_market_open_now",
                        side_effect=RuntimeError("no clock")):
            assert ps._record_broker_market_clock(_ctx()) is None

    def test_cycle_clock_rejects_malformed_entries(self):
        ctx = _ctx()
        assert ps._cycle_clock(ctx) is None
        ctx.context_extras[ps._BROKER_MARKET_CLOCK_KEY] = {"at": "yesterday"}
        assert ps._cycle_clock(ctx) is None

    def test_log_book_stats_never_raises(self):
        from execution.extended_quotes import CTX_BOOK_KEY

        class BadBook:
            def stats(self):
                raise RuntimeError("x")

        ctx = _ctx()
        ctx.context_extras[CTX_BOOK_KEY] = BadBook()
        ps._log_ext_book_stats(ctx, "execution")
        assert "ext_quote_stats" not in ctx.context_extras


class TestBrokerExecutionStep:
    def _run_step(self, ctx, monkeypatch, *, fake_exec, clock=None, advisory_only=False):
        monkeypatch.setattr(settings_mod.settings, "ADVISORY_ONLY", advisory_only)
        monkeypatch.setattr(ps, "_record_broker_market_clock", lambda c: clock)
        with mock.patch("main_orchestrator._execute_broker_orders", fake_exec):
            _run(ps.BrokerExecutionStep().run(ctx))

    def test_empty_dashboard_is_a_no_op(self, monkeypatch):
        called = []

        async def fake(*a, **k):
            called.append(1)

        self._run_step(_ctx(dashboard_df=pd.DataFrame()), monkeypatch, fake_exec=fake)
        self._run_step(_ctx(dashboard_df=None), monkeypatch, fake_exec=fake)
        assert called == []

    def test_abandoned_cycle_places_no_orders(self, monkeypatch):
        called = []

        async def fake(*a, **k):
            called.append(1)

        ctx = _ctx(dashboard_df=_dash())
        mark_cycle_abandoned(ctx, "step timed out")
        self._run_step(ctx, monkeypatch, fake_exec=fake)
        assert called == []

    def test_advisory_only_places_no_orders(self, monkeypatch):
        called = []

        async def fake(*a, **k):
            called.append(1)

        self._run_step(_ctx(dashboard_df=_dash()), monkeypatch, fake_exec=fake,
                       advisory_only=True)
        assert called == []

    def test_clock_session_book_and_handoffs_reach_the_broker(self, monkeypatch):
        from execution.extended_quotes import CTX_BOOK_KEY, ExtendedQuoteBook

        ctx = _ctx(dashboard_df=_dash(), force_account=True)
        book = ExtendedQuoteBook()
        ctx.context_extras[CTX_BOOK_KEY] = book
        clock = {"at": datetime(2026, 11, 25, 13, 0, tzinfo=timezone.utc),
                 "open": False, "session": None}
        seen = {}

        async def fake(df, dry_run, *, macro_dto, may_persist, market_open, paper_session,
                       quote_book, entry_candidates_out, ext_quotes_out):
            seen.update(dry_run=dry_run, market_open=market_open, session=paper_session,
                        book=quote_book, persist=may_persist())
            entry_candidates_out["candidates"] = []        # a measured zero
            ext_quotes_out["reasons"] = {"AAPL": "stale"}

        self._run_step(ctx, monkeypatch, fake_exec=fake, clock=clock)
        assert seen["dry_run"] is True and seen["market_open"] is False
        assert seen["session"] == "closed"                 # None session -> "closed"
        assert seen["book"] is book and seen["persist"] is True
        assert ctx.context_extras[ps._ENTRY_CANDIDATES_KEY] == {"candidates": []}
        assert ctx.context_extras[ps._MAIN_EXT_QUOTES_KEY] == {"reasons": {"AAPL": "stale"}}
        assert ctx.context_extras["ext_quote_stats"]["after"] == "execution"

    def test_nothing_published_leaves_handoff_keys_unset(self, monkeypatch):
        async def fake(df, dry_run, *, macro_dto, may_persist, entry_candidates_out,
                       ext_quotes_out):
            return None

        ctx = _ctx(dashboard_df=_dash())
        self._run_step(ctx, monkeypatch, fake_exec=fake, clock=None)
        assert ps._ENTRY_CANDIDATES_KEY not in ctx.context_extras
        assert ps._MAIN_EXT_QUOTES_KEY not in ctx.context_extras

    def test_stand_in_broker_keeps_its_call_shape(self, monkeypatch):
        seen = {}

        async def fake(df, dry_run, *, macro_dto, may_persist):
            seen["ok"] = True

        self._run_step(_ctx(dashboard_df=_dash()), monkeypatch, fake_exec=fake,
                       clock={"at": datetime.now(timezone.utc), "open": True,
                              "session": "regular"})
        assert seen == {"ok": True}


# ---------------------------------------------------------------------------
# StateSnapshotStep
# ---------------------------------------------------------------------------
class TestStateSnapshotStep:
    @pytest.fixture
    def writers(self, monkeypatch, tmp_path):
        monkeypatch.setattr(settings_mod.settings, "OUTPUT_DIR", tmp_path)
        import main_orchestrator as mo

        rec = SimpleNamespace(snapshot=[], plotly=[], html=[])

        def snap(macro_raw, df, symbols, **kw):
            rec.snapshot.append(kw)

        def plotly(df, ticker, path):
            rec.plotly.append((ticker, path))

        def html(rows, regime, path, **kw):
            rec.html.append((rows, regime, kw))

        monkeypatch.setattr(mo, "_write_state_snapshot", snap)
        monkeypatch.setattr(mo, "generate_plotly_volatility_bands", plotly)
        monkeypatch.setattr(mo, "generate_html_report", html)
        return rec

    def _ctx(self, **kw):
        df = pd.DataFrame([{"Symbol": "AAPL", "Price": 10.0, "Action Signal": "BUY",
                            "buyRange": "9-10", "sellRange": "12", "Kelly Target": float("nan"),
                            "GARCH_Vol": 0.2, "Max Drawdown": -0.1}])
        ctx = _ctx(dashboard_df=df, symbols=["AAPL"], tech_raw={"AAPL": _closes(3)},
                   macro_raw={"T10Y2Y": 0.4, "BAMLH0A0HYM2": 3.1, "DGS10": 4.0,
                              "CPIAUCSL_YoY": 2.5}, **kw)
        return ctx

    def test_synthetic_cycle_writes_nothing(self, writers):
        ctx = self._ctx()
        mark_cycle_synthetic(ctx, REASON_MOCK_ENGINE)
        ps.StateSnapshotStep().run(ctx)
        assert not (writers.snapshot or writers.plotly or writers.html)

    def test_abandoned_cycle_writes_nothing(self, writers):
        ctx = self._ctx()
        mark_cycle_abandoned(ctx, "timed out")
        ps.StateSnapshotStep().run(ctx)
        assert not (writers.snapshot or writers.plotly or writers.html)

    def test_abandoned_after_the_chart_skips_the_snapshot_write(self, writers, monkeypatch):
        import main_orchestrator as mo

        ctx = self._ctx()

        def plotly_then_abandon(df, ticker, path):
            mark_cycle_abandoned(ctx, "timed out mid-step")

        monkeypatch.setattr(mo, "generate_plotly_volatility_bands", plotly_then_abandon)
        ps.StateSnapshotStep().run(ctx)
        assert writers.snapshot == [] and writers.html == []

    def test_unknown_macro_reads_as_none_never_a_placeholder(self, writers, capsys):
        ctx = self._ctx(macro_dto=None)
        ps.StateSnapshotStep().run(ctx)
        kw = writers.snapshot[0]
        assert kw["sahm_rule"] is None and kw["macro_kill_switch"] is None
        assert kw["macro_fabricated_keys"] is None
        assert "recommendations" not in kw and "hmm_calibration_enabled" not in kw
        _, regime, html_kw = writers.html[0]
        assert regime == "UNKNOWN" or isinstance(regime, str)
        assert html_kw["sahm_rule"] is None
        assert html_kw["real_yield"] == pytest.approx(1.5, abs=1e-9)
        out = capsys.readouterr().out
        assert '"Kelly Target": null' in out        # NaN prints as null, never 0

    def test_fabricated_raw_keys_are_hidden_from_the_report(self, writers):
        ctx = self._ctx(macro_dto=None)
        ctx.context_extras["macro_raw_fabricated_keys"] = {"T10Y2Y", "DGS10"}
        ps.StateSnapshotStep().run(ctx)
        html_kw = writers.html[0][2]
        assert html_kw["yield_curve"] is None and html_kw["real_yield"] is None
        assert html_kw["credit_spread"] == pytest.approx(3.1, abs=1e-9)

    def test_real_sahm_calibration_and_primary_mode_are_forwarded(self, writers):
        macro = SimpleNamespace(
            killSwitch=False, hmm_regime_state="bull", hmm_risk_on_probability=0.7,
            market_regime="RISK_ON", sahm_used_fallback=False, sahm_rule_indicator=0.25,
            data_unavailable=False, hmm_calibration_enabled=True,
            hmm_raw_risk_on_probability=0.6, hmm_data_as_of="2026-11-24")
        ctx = self._ctx(macro_dto=macro, recommendations=[_rec()])
        ctx.context_extras[ps.MODE_USED_KEY] = "primary"
        ps.StateSnapshotStep().run(ctx)
        kw = writers.snapshot[0]
        assert kw["sahm_rule"] == 0.25
        assert kw["hmm_calibration_enabled"] is True
        assert kw["hmm_raw_risk_on_probability"] == 0.6
        assert kw["hmm_data_as_of"] == "2026-11-24"
        assert len(kw["recommendations"]) == 1
        assert writers.html[0][2]["sahm_rule"] == 0.25

    def test_fallback_sahm_is_not_reported_as_a_reading(self, writers):
        macro = SimpleNamespace(sahm_used_fallback=True, sahm_rule_indicator=0.0)
        ps.StateSnapshotStep().run(self._ctx(macro_dto=macro))
        assert writers.snapshot[0]["sahm_rule"] is None

    def test_chart_and_report_failures_do_not_crash_the_cycle(self, writers, monkeypatch):
        import main_orchestrator as mo

        def boom(*a, **k):
            raise RuntimeError("renderer broke")

        monkeypatch.setattr(mo, "generate_plotly_volatility_bands", boom)
        monkeypatch.setattr(mo, "generate_html_report", boom)
        ps.StateSnapshotStep().run(self._ctx())   # must not raise
        assert len(writers.snapshot) == 1

    def test_empty_dashboard_prints_no_payload(self, writers, capsys):
        ctx = self._ctx()
        ctx.dashboard_df = ctx.dashboard_df.iloc[0:0]
        ps.StateSnapshotStep().run(ctx)
        assert "FINAL ACTIONABLE PAYLOAD" not in capsys.readouterr().out


# ---------------------------------------------------------------------------
# RunPipelineStep
# ---------------------------------------------------------------------------
class TestRunPipelineStep:
    def _ctx(self):
        ctx = _ctx(symbols=["AAPL", "XOM"],
                   tech_raw={"AAPL": _closes(3), "XOM": _closes(3), "SPY": _closes(3)},
                   fund_raw={"AAPL": {"info": {"a": 1}}, "XOM": {"info": {"a": 1}}},
                   macro_raw={"T10Y2Y": 0.1})
        return ctx

    def test_handoffs_reach_a_runner_that_names_them_and_attrs_are_lifted(self):
        ctx = self._ctx()
        ctx.context_extras["macro_raw_fabricated_keys"] = {"VIXCLS"}
        seen = {}
        frame = pd.DataFrame({"Symbol": ["AAPL"]})
        frame.attrs[ps._INPUT_COVERAGE_KEY] = {"n": 1}
        frame.attrs[ps._SIGNAL_WEIGHTS_USED_KEY] = {"m": 1.0}
        frame.attrs["unrelated"] = "kept"

        def fake_run(*, tickers, macro_raw, fund_raw, tech_raw, data_engine,
                     robinhood_positions, engines, progress, data_is_synthetic,
                     synthetic_reason, macro_raw_fabricated_keys, abandon_event):
            seen.update(tickers=tickers, fabricated=macro_raw_fabricated_keys,
                        event=abandon_event, synthetic=data_is_synthetic)
            return frame, "MACRO", "SHARED"

        with mock.patch("main_orchestrator.run_pipeline", fake_run):
            ps.RunPipelineStep().run(ctx)
        assert seen["tickers"] == ["AAPL", "XOM"]
        assert seen["fabricated"] == frozenset({"VIXCLS"})
        assert isinstance(seen["event"], threading.Event) and seen["synthetic"] is False
        assert ctx.dashboard_df is frame and ctx.macro_dto == "MACRO"
        assert ctx.context_extras["shared_context"] == "SHARED"
        assert ctx.context_extras[ps._INPUT_COVERAGE_KEY] == {"n": 1}
        assert ctx.context_extras[ps._SIGNAL_WEIGHTS_USED_KEY] == {"m": 1.0}
        assert frame.attrs == {"unrelated": "kept"}

    def test_stand_in_runner_keeps_its_call_shape(self):
        ctx = self._ctx()
        ctx.context_extras["macro_raw_fabricated_keys"] = {"VIXCLS"}
        ctx.context_extras[ps._RULE_STUDY_OBSERVE_ONLY_KEY] = {"XOM"}
        seen = {}

        def fake_run(*, tickers, macro_raw, fund_raw, tech_raw, data_engine,
                     robinhood_positions, engines, progress, data_is_synthetic,
                     synthetic_reason):
            seen.update(tickers=tickers, tech=set(tech_raw), fund=set(fund_raw))
            return pd.DataFrame({"Symbol": ["AAPL"]}), None, None

        with mock.patch("main_orchestrator.run_pipeline", fake_run), \
             mock.patch.object(ps, "_run_rule_study_observe_pass", return_value=None):
            ps.RunPipelineStep().run(ctx)
        # observe-only symbols never reach the tradeable run
        assert seen == {"tickers": ["AAPL"], "tech": {"AAPL", "SPY"}, "fund": {"AAPL"}}

    def test_observe_rows_and_split_are_wired(self):
        ctx = self._ctx()
        ctx.context_extras[ps._RULE_STUDY_OBSERVE_ONLY_KEY] = {"XOM"}
        observe_rows = pd.DataFrame({"Symbol": ["XOM"], "Price": [5.0]})

        def fake_run(**kw):
            return pd.DataFrame({"Symbol": ["AAPL"]}), None, None

        with mock.patch("main_orchestrator.run_pipeline", fake_run), \
             mock.patch.object(ps, "_run_rule_study_observe_pass", return_value=observe_rows):
            ps.RunPipelineStep().run(ctx)
        assert ctx.context_extras[ps._RULE_STUDY_OBSERVE_ROWS_KEY] is observe_rows
        assert ctx.symbols == ["AAPL"]

    def test_inner_pipeline_crash_surfaces_as_fatal(self):
        import main_orchestrator as mo

        def boom(**kw):
            raise RuntimeError("engine exploded")

        with mock.patch("main_orchestrator.run_pipeline", boom), \
             pytest.raises(mo.PipelineFatalError):
            ps.RunPipelineStep().run(self._ctx())


# ---------------------------------------------------------------------------
# MacroStep
# ---------------------------------------------------------------------------
class _FakeMacroEngine:
    def __init__(self, sahm=(0.2, False), hmm=None):
        self._sahm, self._hmm = sahm, hmm
        self.persist_seen = None

    def _calculate_sahm_rule_detailed(self):
        return self._sahm

    def compute_hmm_risk_on_probability(self, spy_bars, persist):
        self.persist_seen = persist
        return self._hmm


_FULL_MACRO = {"T10Y2Y": 0.4, "BAMLH0A0HYM2": 3.2, "VIXCLS": 18.0}


class TestMacroStep:
    def _ctx(self, engine, macro_raw=None, fabricated=frozenset()):
        ctx = _ctx(symbols=["AAPL"], tech_raw={"SPY": _closes(3)},
                   macro_raw=dict(_FULL_MACRO if macro_raw is None else macro_raw),
                   engine_context=SimpleNamespace(macro_engine=engine))
        ctx.context_extras["macro_raw_fabricated_keys"] = fabricated
        return ctx

    def test_measured_inputs_build_an_available_dto(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "HMM_REGIME_CALIBRATION_ENABLED", False)
        eng = _FakeMacroEngine(hmm={"risk_on_probability": 0.8, "regime_state_label": "bull"})
        ctx = self._ctx(eng)
        ps.MacroStep().run(ctx)
        dto = ctx.macro_dto
        assert dto.yield_curve == pytest.approx(0.4, abs=1e-12)
        assert dto.credit_spread == pytest.approx(3.2, abs=1e-12)
        assert dto.vix == pytest.approx(18.0, abs=1e-12)
        assert dto.sahm_rule_indicator == pytest.approx(0.2, abs=1e-12)
        assert dto.sahm_used_fallback is False and dto.data_unavailable is False
        assert dto.hmm_risk_on_probability == pytest.approx(0.8, abs=1e-12)
        assert dto.hmm_regime_state == "bull"
        # CPI / DGS10 are never in macro_raw: unmeasured, not the old 2.0 / 4.0
        assert np.isnan(dto.inflation)
        assert eng.persist_seen is True

    def test_synthetic_cycle_computes_but_does_not_persist_hmm(self):
        eng = _FakeMacroEngine()
        ctx = self._ctx(eng)
        mark_cycle_synthetic(ctx, REASON_MOCK_ENGINE)
        ps.MacroStep().run(ctx)
        assert eng.persist_seen is False
        assert ctx.macro_dto.hmm_risk_on_probability is None   # unmeasured, not 0.0
        assert ctx.macro_dto.hmm_regime_state is None

    def test_missing_critical_key_fails_the_kill_switch_closed(self):
        ctx = self._ctx(_FakeMacroEngine(), macro_raw={"T10Y2Y": 0.4})
        ps.MacroStep().run(ctx)
        assert ctx.macro_dto.data_unavailable is True
        assert ctx.macro_dto.killSwitch is True

    def test_fabricated_key_fails_closed(self):
        ctx = self._ctx(_FakeMacroEngine(), fabricated=frozenset({"VIXCLS"}))
        ps.MacroStep().run(ctx)
        assert ctx.macro_dto.data_unavailable is True

    def test_unknown_provenance_is_treated_as_every_key_fabricated(self):
        ctx = self._ctx(_FakeMacroEngine())
        ctx.context_extras.pop("macro_raw_fabricated_keys")
        ps.MacroStep().run(ctx)
        assert ctx.macro_dto.data_unavailable is True

    def test_sahm_fallback_marks_data_unavailable(self):
        ctx = self._ctx(_FakeMacroEngine(sahm=(0.0, True)))
        ps.MacroStep().run(ctx)
        assert ctx.macro_dto.sahm_used_fallback is True
        assert ctx.macro_dto.data_unavailable is True

    def test_calibration_flag_publishes_raw_probability_and_session_date(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "HMM_REGIME_CALIBRATION_ENABLED", True)
        eng = _FakeMacroEngine(hmm={
            "risk_on_probability": 0.7, "regime_state_label": "bull",
            "raw_risk_on_probability": 0.6, "calibrated_as_of": "2026-11-24"})
        ctx = self._ctx(eng)
        ps.MacroStep().run(ctx)
        assert ctx.macro_dto.hmm_calibration_enabled is True
        assert ctx.macro_dto.hmm_raw_risk_on_probability == pytest.approx(0.6, abs=1e-12)
        assert ctx.macro_dto.hmm_data_as_of == "2026-11-24"

    def test_progress_stage_started(self):
        class Progress:
            def __init__(self):
                self.started = []

            def start_stage(self, name, symbols_total):
                self.started.append((name, symbols_total))

        ctx = self._ctx(_FakeMacroEngine())
        ctx.progress = Progress()
        ps.MacroStep().run(ctx)
        assert ctx.progress.started == [("macro_volatility", 1)]


# ---------------------------------------------------------------------------
# TrendVolatilityStep
# ---------------------------------------------------------------------------
class _FakeGarch:
    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.calls = []

    def estimate_gjr_garch_volatility_term_structure(self, df, horizons):
        self.calls.append(horizons)
        action = self.behaviour(df)
        if isinstance(action, Exception):
            raise action
        return action


def _ohlcv(n=60):
    idx = pd.date_range("2025-01-01", periods=n, freq="B")
    base = pd.Series(range(n), index=idx, dtype=float) + 100.0
    return pd.DataFrame({"Open": base, "High": base + 1, "Low": base - 1,
                         "Close": base, "Volume": 1_000_000.0}, index=idx)


class TestTrendVolatilityStep:
    @pytest.fixture(autouse=True)
    def _indicators(self, monkeypatch):
        import trend_indicators

        self.indicator_calls = []

        def fake_indicators(df):
            self.indicator_calls.append(len(df))
            return {"Aroon_Oscillator": 10.0, "Coppock_Curve": 1.0,
                    "Chandelier_Long": 90.0, "Chandelier_Short": 110.0}

        monkeypatch.setattr(trend_indicators, "calculate_trend_exit_indicators", fake_indicators)

    def _ctx(self, garch, symbols, tech_raw):
        return _ctx(symbols=symbols, tech_raw=tech_raw,
                    engine_context=SimpleNamespace(garch_estimator=garch))

    def test_term_structure_feeds_garch_vol_and_is_kept_for_forecasting(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "FORECAST_MAX_CONCURRENCY", 1)
        garch = _FakeGarch(lambda df: {1: 0.25, 10: 0.3})
        ctx = self._ctx(garch, ["AAPL"], {"AAPL": _ohlcv()})
        ps.TrendVolatilityStep().run(ctx)
        assert ctx.context_extras["trend_vol_indicators"]["AAPL"]["GARCH_Vol"] == 0.25
        assert ctx.context_extras["garch_term_structures"] == {"AAPL": {1: 0.25, 10: 0.3}}
        assert garch.calls == [(1, 10, 30, 60, 90)]

    def test_unmeasurable_vol_is_nan_but_trend_indicators_survive(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "FORECAST_MAX_CONCURRENCY", 1)
        ctx = self._ctx(_FakeGarch(lambda df: None), ["AAPL"], {"AAPL": _ohlcv()})
        ps.TrendVolatilityStep().run(ctx)
        res = ctx.context_extras["trend_vol_indicators"]["AAPL"]
        assert np.isnan(res["GARCH_Vol"])
        assert res["Aroon_Oscillator"] == 10.0
        assert ctx.context_extras["garch_term_structures"] == {}

    def test_missing_data_and_failing_tickers_are_skipped_not_fatal(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "FORECAST_MAX_CONCURRENCY", 1)

        def behaviour(df):
            return RuntimeError("fit diverged") if df.attrs.get("bad") else {1: 0.2}

        bad = _ohlcv()
        bad.attrs["bad"] = True

        class Progress:
            def __init__(self):
                self.msgs = []

            def advance_symbol(self, msg):
                self.msgs.append(msg)

        ctx = self._ctx(_FakeGarch(behaviour), ["OK", "NODATA", "EMPTY", "BAD"],
                        {"OK": _ohlcv(), "EMPTY": pd.DataFrame(), "BAD": bad})
        ctx.progress = Progress()
        ps.TrendVolatilityStep().run(ctx)
        assert list(ctx.context_extras["trend_vol_indicators"]) == ["OK"]
        assert "Volatility: NODATA (no data)" in ctx.progress.msgs
        assert "Volatility: BAD (failed)" in ctx.progress.msgs
        assert "Volatility: OK" in ctx.progress.msgs

    def test_abandoned_cycle_does_no_work(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "FORECAST_MAX_CONCURRENCY", 1)
        garch = _FakeGarch(lambda df: {1: 0.2})
        ctx = self._ctx(garch, ["AAPL"], {"AAPL": _ohlcv()})
        mark_cycle_abandoned(ctx, "timed out")
        ps.TrendVolatilityStep().run(ctx)
        assert garch.calls == [] and self.indicator_calls == []
        assert ctx.context_extras["trend_vol_indicators"] == {}

    def test_parallel_path_matches_serial_results(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "FORECAST_MAX_CONCURRENCY", 4)
        syms = ["A", "B", "C"]
        ctx = self._ctx(_FakeGarch(lambda df: {1: 0.2}), syms, {s: _ohlcv() for s in syms})
        ps.TrendVolatilityStep().run(ctx)
        assert set(ctx.context_extras["trend_vol_indicators"]) == set(syms)
        assert set(ctx.context_extras["garch_term_structures"]) == set(syms)


# ---------------------------------------------------------------------------
# ProcessingStep
# ---------------------------------------------------------------------------
class _FakeProcessingEngine:
    def __init__(self):
        self.vol_map = None

    def process_macro_regime(self, macro):
        return {"regime": "x"}

    def calculate_technical_metrics(self, tech_raw, transactions_df=None):
        return {t: {"Realized_Vol_60D": 0.3} for t in tech_raw if t != "NOVOL"} | {"NOVOL": {}}

    def calculate_fundamental_metrics(self, fund_dtos, realized_vol_60d_map):
        self.vol_map = realized_vol_60d_map
        return {t: {} for t in fund_dtos}

    def compile_dashboard(self, tech, fund, regime):
        return pd.DataFrame({"Symbol": sorted(set(tech) | set(fund)),
                             "Price": 10.0})


class TestProcessingStep:
    def _ctx(self):
        ctx = _ctx(symbols=["AAPL", "NOVOL"],
                   tech_raw={"AAPL": _closes(3), "NOVOL": _closes(3), "SPY": _closes(3)},
                   fund_raw={"AAPL": {"info": {"trailingPE": 20.0}}, "BAD": {"info": None},
                             "EMPTY": {}},
                   engine_context=SimpleNamespace(processing_engine=_FakeProcessingEngine()))
        return ctx

    def test_benchmark_row_dropped_funnel_updated_and_trend_columns_nan_when_unmeasured(self):
        ctx = self._ctx()
        ctx.context_extras["universe_funnel"] = {"tracked_universe_total": 2}
        ctx.context_extras["trend_vol_indicators"] = {"AAPL": {"GARCH_Vol": 0.2}}
        ps.ProcessingStep().run(ctx)
        df = ctx.dashboard_df.set_index("Symbol")
        assert "SPY" not in df.index                         # benchmark is not a tracked symbol
        assert ctx.context_extras["universe_funnel"]["dashboard_rows"] == len(df)
        assert df.loc["AAPL", "GARCH_Vol"] == 0.2
        assert pd.isna(df.loc["NOVOL", "GARCH_Vol"])        # unmeasured, never 0.0
        assert "AAPL" in ctx.context_extras["fund_dtos"]
        assert "EMPTY" not in ctx.context_extras["fund_dtos"]

    def test_missing_realized_vol_is_nan_in_the_map_handed_to_fundamentals(self):
        ctx = self._ctx()
        ps.ProcessingStep().run(ctx)
        vol_map = ctx.engine_context.processing_engine.vol_map
        assert vol_map["AAPL"] == 0.3 and np.isnan(vol_map["NOVOL"])

    def test_one_bad_fundamental_dto_does_not_abort_the_step(self):
        import main_orchestrator as mo

        real = mo.FundamentalDataDTO.from_raw_dict

        def flaky(ticker, info, dividends=None):
            if ticker == "BAD":
                raise ValueError("garbled fundamentals")
            return real(ticker, info, dividends=dividends)

        ctx = self._ctx()
        with mock.patch.object(mo.FundamentalDataDTO, "from_raw_dict", staticmethod(flaky)):
            ps.ProcessingStep().run(ctx)
        assert "BAD" not in ctx.context_extras["fund_dtos"]
        assert ctx.dashboard_df is not None


# ---------------------------------------------------------------------------
# ForecastingStep
# ---------------------------------------------------------------------------
class _FakeForecastEngine:
    """Hand-written forecaster. ``fail`` symbols raise; Monte Carlo is a stub
    so the fallback path is deterministic."""

    def __init__(self, fail=(), guard=None, sector_configs=None):
        self.fail = set(fail)
        self.calls = []
        self._guard = guard
        if sector_configs is not None:
            self.sector_configs = sector_configs

    def generate_forecast(self, row, price, history, *, history_df, persist, **kw):
        self.calls.append((row["Symbol"], persist))
        if row["Symbol"] in self.fail:
            raise RuntimeError("model blew up")
        return {"Target_Days": 30, "Forecast_30": price * 1.1, "Forecast_30_Is_Fallback": False}

    def run_monte_carlo(self, price, mu, sigma, days, return_median=False):
        # (mean, p5, p95[, median]). The fallback publishes the MEDIAN since
        # the 2026-12 forecast review; the stub's mean sits 5% above it so a
        # test can tell them apart.
        median = price * (1 + days / 1000.0)
        out = (median * 1.05, price * 0.9, price * 1.2)
        return out + (median,) if return_median else out

    def pop_guard_stats(self):
        if isinstance(self._guard, Exception):
            raise self._guard
        return self._guard or {}


class TestForecastingStep:
    def _ctx(self, engine, rows=None, **extra):
        rows = rows or [{"Symbol": "AAPL", "Price": 100.0, "sector": "Technology"},
                        {"Symbol": "ZERO", "Price": 0.0, "sector": "Technology"}]
        ctx = _ctx(dashboard_df=pd.DataFrame(rows),
                   tech_raw={r["Symbol"]: _closes(40) for r in rows},
                   engine_context=SimpleNamespace(forecasting_engine=engine))
        ctx.context_extras.update(extra)
        return ctx

    @pytest.fixture(autouse=True)
    def _serial(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "FORECAST_MAX_CONCURRENCY", 1)
        monkeypatch.setattr(settings_mod.settings, "FORECAST_NAIVE_GATE_ENABLED", False)

    def test_unpriced_row_is_skipped_and_stays_nan_never_zero(self):
        eng = _FakeForecastEngine()
        ctx = self._ctx(eng, universe_funnel={})
        ps.ForecastingStep().run(ctx)
        df = ctx.dashboard_df.set_index("Symbol")
        assert df.loc["AAPL", "Forecast_30"] == pytest.approx(110.0, abs=1e-9)
        assert pd.isna(df.loc["ZERO", "Forecast_30"])
        assert [c[0] for c in eng.calls] == ["AAPL"]         # never forecast a zero price
        funnel = ctx.context_extras["universe_funnel"]
        assert funnel["forecasted_count"] == 1 and funnel["skipped_missing_price_count"] == 1

    def test_nan_price_row_is_skipped_like_a_zero_price(self):
        """sw003: compile_dashboard now emits NaN (not 0) for a symbol with no
        price. NaN is truthy, so the old ``not price`` guard would have
        forecast it; it must be skipped exactly like a zero price."""
        eng = _FakeForecastEngine()
        rows = [{"Symbol": "AAPL", "Price": 100.0, "sector": "Technology"},
                {"Symbol": "NOPX", "Price": float("nan"), "sector": "Technology"}]
        ctx = self._ctx(eng, rows=rows, universe_funnel={})
        ps.ForecastingStep().run(ctx)
        assert [c[0] for c in eng.calls] == ["AAPL"]
        assert pd.isna(ctx.dashboard_df.set_index("Symbol").loc["NOPX", "Forecast_30"])

    @pytest.mark.parametrize("gate", ["synthetic", "observe_pass"])
    def test_compute_only_cycles_do_not_persist(self, gate):
        eng = _FakeForecastEngine()
        ctx = self._ctx(eng)
        if gate == "synthetic":
            mark_cycle_synthetic(ctx, REASON_MOCK_ENGINE)
        else:
            ctx.context_extras[ps._RULE_STUDY_OBSERVE_PASS_KEY] = True
        ps.ForecastingStep().run(ctx)
        assert eng.calls == [("AAPL", False)]

    def test_real_cycle_persists(self):
        eng = _FakeForecastEngine()
        ps.ForecastingStep().run(self._ctx(eng))
        assert eng.calls == [("AAPL", True)]

    def test_abandoned_cycle_forecasts_nothing(self):
        eng = _FakeForecastEngine()
        ctx = self._ctx(eng)
        mark_cycle_abandoned(ctx, "timed out")
        ps.ForecastingStep().run(ctx)
        assert eng.calls == []
        assert ctx.dashboard_df["Forecast_30"].isna().all()

    def test_engine_failure_falls_back_to_a_disclosed_monte_carlo_row(self):
        eng = _FakeForecastEngine(fail={"AAPL"},
                                  sector_configs={"Technology": {"days": 10}})
        ctx = self._ctx(eng)
        ps.ForecastingStep().run(ctx)
        row = ctx.dashboard_df.set_index("Symbol").loc["AAPL"]
        assert row["Target_Days"] == 10
        assert pd.isna(row["ARIMA"])                          # no ARIMA ran: NaN, not price
        assert bool(row["Forecast_30_Is_Fallback"]) is True
        assert row["Forecast_30"] == pytest.approx(100.0 * 1.03, abs=1e-9)
        assert row["MC_Target"] == pytest.approx(100.0 * 1.01, abs=1e-9)  # the sector horizon's median
        assert row["Forecast_10"] == pytest.approx(100.0 * 1.01, abs=1e-9)  # median, not mean (x1.05)
        assert row["Forecast_10_Lower"] == pytest.approx(90.0, abs=1e-9)
        assert pd.isna(row["Forecast_30_Prophet"])            # MC percentiles are not Prophet's

    def test_fallback_without_history_has_no_invented_drift(self):
        eng = _FakeForecastEngine(fail={"AAPL"})
        ctx = self._ctx(eng)
        ctx.tech_raw = {}
        seen = []
        orig = eng.run_monte_carlo

        def spy(price, mu, sigma, days, **kw):
            seen.append((mu, sigma))
            return orig(price, mu, sigma, days, **kw)

        eng.run_monte_carlo = spy
        ps.ForecastingStep().run(ctx)
        assert seen and all(np.isnan(mu) and np.isnan(sg) for mu, sg in seen)

    def test_fallback_uses_a_measured_sigma_from_history(self):
        eng = _FakeForecastEngine(fail={"AAPL"})
        ctx = self._ctx(eng)
        seen = []
        orig = eng.run_monte_carlo
        eng.run_monte_carlo = lambda p, mu, sg, d, **kw: (seen.append((mu, sg)), orig(p, mu, sg, d, **kw))[1]
        ps.ForecastingStep().run(ctx)
        assert all(np.isfinite(mu) and np.isfinite(sg) for mu, sg in seen)

    def test_parallel_forecasting_gives_every_priced_symbol_a_result(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "FORECAST_MAX_CONCURRENCY", 4)
        rows = [{"Symbol": s, "Price": 10.0, "sector": "Technology"} for s in "ABCD"]
        eng = _FakeForecastEngine()
        ctx = self._ctx(eng, rows=rows)
        ps.ForecastingStep().run(ctx)
        assert sorted(c[0] for c in eng.calls) == list("ABCD")
        assert ctx.dashboard_df["Forecast_30"].tolist() == pytest.approx([11.0] * 4, abs=1e-9)

    def test_naive_gate_flag_adds_the_disclosure_columns(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "FORECAST_NAIVE_GATE_ENABLED", True)
        ctx = self._ctx(_FakeForecastEngine())
        ps.ForecastingStep().run(ctx)
        assert "Forecast_30_Gated_Naive" in ctx.dashboard_df.columns
        assert ctx.dashboard_df["Forecast_30_Gated_Naive"].isna().all()

    @pytest.mark.parametrize("guard", [
        {"dropped_clamp": 2, "gate_naive_horizons": 1,
         "gate_admitted_horizons": 2, "gate_stats_unavailable": 1},
        {},
        RuntimeError("stats gone"),
    ])
    def test_guard_stat_reporting_never_changes_results_or_raises(self, guard):
        ctx = self._ctx(_FakeForecastEngine(guard=guard))
        ps.ForecastingStep().run(ctx)
        assert ctx.dashboard_df.set_index("Symbol").loc["AAPL", "Forecast_30"] == \
            pytest.approx(110.0, abs=1e-9)

    def test_progress_stage_started_and_advanced(self):
        class Progress:
            def __init__(self):
                self.msgs = []

            def start_stage(self, name, symbols_total):
                self.msgs.append(("start", name, symbols_total))

            def advance_symbol(self, m):
                self.msgs.append(m)

        ctx = self._ctx(_FakeForecastEngine(fail=set()))
        ctx.progress = Progress()
        ps.ForecastingStep().run(ctx)
        assert ("start", "forecasting", 2) in ctx.progress.msgs
        assert "Forecasting: ZERO (no price)" in ctx.progress.msgs
        assert "Forecasting: AAPL" in ctx.progress.msgs


class TestForecastHelpers:
    def test_fallback_target_days_sector_lookup_and_defaults(self):
        eng = SimpleNamespace(sector_configs={"Energy": {"days": 90}, "Bad": {"nodays": 1}})
        assert ps._fallback_target_days(eng, {"sector": "Energy"}) == 90
        assert ps._fallback_target_days(eng, {"sector": "Unlisted"}) == 60
        assert ps._fallback_target_days(eng, {"sector": "Bad"}) == 60
        assert ps._fallback_target_days(eng, object()) == 60

    def test_fallback_target_days_without_engine_configs_uses_frozen_mapping(self):
        from forecasting_engine import SECTOR_FORECAST_CONFIGS_FROZEN

        sector, cfg = next(iter(SECTOR_FORECAST_CONFIGS_FROZEN.items()))
        assert ps._fallback_target_days(SimpleNamespace(), {"sector": sector}) == int(cfg["days"])

    def test_phase_timings_are_empty_for_a_non_engine(self):
        assert ps._pop_forecast_phase_timings(object()) == ({}, {})
        ps._log_forecast_phase_timings(object(), 1.0, 1)   # no timings: silent no-op

    def test_phase_timings_log_for_a_real_engine_shape(self):
        from forecasting_engine import ForecastingEngine

        class Eng(ForecastingEngine):
            def __init__(self):
                pass

            def pop_phase_timings(self):
                return {"symbols": 3, "seconds": {"total": 1.0}}

        phases, tracker = ps._pop_forecast_phase_timings(Eng())
        assert phases["symbols"] == 3 and tracker == {}
        ps._log_forecast_phase_timings(Eng(), 1.0, 2)

    def test_phase_timing_failure_is_swallowed(self):
        from forecasting_engine import ForecastingEngine

        class Eng(ForecastingEngine):
            def __init__(self):
                pass

            def pop_phase_timings(self):
                raise RuntimeError("no timers")

        assert ps._pop_forecast_phase_timings(Eng()) == ({}, {})

    def test_apply_forecast_columns_nan_fills_missing_keys(self):
        df = pd.DataFrame({"Symbol": ["A", "B"]})
        ps._apply_forecast_columns(df, {"A": {"Forecast_30": 5.0}}, ["Forecast_30", "ARIMA"])
        assert df["Forecast_30"].tolist()[0] == 5.0 and np.isnan(df["Forecast_30"].iloc[1])
        assert df["ARIMA"].isna().all()

    def test_apply_trend_vol_columns_and_score_column_nan_when_absent(self):
        df = pd.DataFrame({"Symbol": ["A", "B"]})
        ps._apply_trend_vol_columns(df, {"A": {"Aroon_Oscillator": 12.0}})
        assert df["Aroon Oscillator"].tolist()[0] == 12.0 and np.isnan(df["Aroon Oscillator"].iloc[1])
        assert df["GARCH_Vol"].isna().all()
        ps._apply_strategy_score_column(df, {"A": {"Score": 0}, "B": {"Score": "junk"}})
        assert df["Score"].iloc[0] == 0.0 and np.isnan(df["Score"].iloc[1])


# ---------------------------------------------------------------------------
# Symbol ratings
# ---------------------------------------------------------------------------
class _FakeRatingStore:
    last = None

    def __init__(self, *a, **k):
        type(self).recorded = None
        type(self).has_today = False

    def has_cycle_since(self, since):
        type(self).since = since
        if isinstance(type(self).has_today, Exception):
            raise type(self).has_today
        return type(self).has_today

    def record_ratings(self, events, cycle_id):
        type(self).recorded = (events, cycle_id)


class TestSymbolRatings:
    def test_cadence_disabled(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "SYMBOL_RATING_ENABLED", False)
        assert ps._daemon_should_record_ratings(datetime.now(timezone.utc)) is False

    def test_cadence_closed_market_never_records(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "SYMBOL_RATING_ENABLED", True)
        with mock.patch("shared.market_hours.is_us_market_open_now", return_value=False):
            assert ps._daemon_should_record_ratings(datetime.now(timezone.utc)) is False

    def test_cadence_one_cycle_per_et_day(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "SYMBOL_RATING_ENABLED", True)
        now = datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc)   # 10:00 ET
        with mock.patch("shared.market_hours.is_us_market_open_now", return_value=True), \
             mock.patch("rating.symbol_rating_store.SymbolRatingStore", _FakeRatingStore):
            assert ps._daemon_should_record_ratings(now) is True
            assert _FakeRatingStore.since.hour == 0 and _FakeRatingStore.since.day == 25
            assert _FakeRatingStore.since.utcoffset().total_seconds() == -5 * 3600

            class Done(_FakeRatingStore):
                def __init__(self, *a, **k):
                    pass

                def has_cycle_since(self, since):
                    return True

            with mock.patch("rating.symbol_rating_store.SymbolRatingStore", Done):
                assert ps._daemon_should_record_ratings(now) is False

    def test_cadence_read_failure_means_do_not_write(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "SYMBOL_RATING_ENABLED", True)

        class Boom(_FakeRatingStore):
            def has_cycle_since(self, since):
                raise RuntimeError("db unreadable")

        with mock.patch("shared.market_hours.is_us_market_open_now", return_value=True), \
             mock.patch("rating.symbol_rating_store.SymbolRatingStore", Boom):
            assert ps._daemon_should_record_ratings(datetime.now(timezone.utc)) is False

    def test_record_skips_unscored_rows_rather_than_fabricating_a_rating(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "SYMBOL_RATING_ENABLED", True)
        df = pd.DataFrame({
            "Symbol": ["GOOD", "NOSCORE", "NOACTION", "HELD"],
            "Score": [40.0, float("nan"), 10.0, -5.0],
            "Action Signal": ["BUY", "BUY", None, "HOLD"],
            "Robinhood Shares": [0.0, 0.0, 0.0, 3.0]})
        with mock.patch("rating.symbol_rating_store.SymbolRatingStore", _FakeRatingStore):
            n = ps._record_symbol_ratings(df, "cycle-1")
        events, cycle = _FakeRatingStore.recorded
        assert n == 2 and cycle == "cycle-1"
        assert [e["symbol"] for e in events] == ["GOOD", "HELD"]
        assert [e["is_held"] for e in events] == [False, True]

    def test_record_noops(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "SYMBOL_RATING_ENABLED", True)
        assert ps._record_symbol_ratings(None, "c") == 0
        assert ps._record_symbol_ratings(pd.DataFrame(), "c") == 0
        monkeypatch.setattr(settings_mod.settings, "SYMBOL_RATING_ENABLED", False)
        assert ps._record_symbol_ratings(_dash(), "c") == 0


# ---------------------------------------------------------------------------
# FMP diagnostic feeds: fail closed to NaN
# ---------------------------------------------------------------------------
class TestFmpEconCalendar:
    def _df(self):
        return pd.DataFrame({"Symbol": ["AAPL", "MSFT"]})

    def _patch(self, monkeypatch, events):
        monkeypatch.setattr(settings_mod.settings, "FMP_ECON_CALENDAR_ENABLED", True)
        seen = {}

        def fake(from_date, to_date, country=None):
            seen.update(frm=from_date, to=to_date, country=country)
            if isinstance(events, Exception):
                raise events
            return events

        return mock.patch("data.fmp_feeds_market.fetch_economics_calendar", fake), seen

    def test_disabled_or_empty_leaves_nan(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "FMP_ECON_CALENDAR_ENABLED", False)
        df = self._df()
        ps._apply_fmp_econ_calendar(df)
        assert df["Next_Macro_Event"].isna().all()
        monkeypatch.setattr(settings_mod.settings, "FMP_ECON_CALENDAR_ENABLED", True)
        empty = pd.DataFrame({"Symbol": []})
        ps._apply_fmp_econ_calendar(empty)
        assert "Next_Macro_Event" in empty.columns

    def test_prefers_us_high_impact_then_any_high_then_first_upcoming(self, monkeypatch):
        from datetime import date, timedelta
        from zoneinfo import ZoneInfo

        today = datetime.now(ZoneInfo("America/New_York")).date()
        d = lambda n: (today + timedelta(days=n)).isoformat()
        events = [
            {"date": d(-3) + " 08:30:00", "event": "Stale", "country": "US", "impact": "High"},
            {"date": d(1) + " 08:30:00", "event": "Low UK", "country": "UK", "impact": "Low"},
            {"date": d(2) + " 08:30:00", "event": "High DE", "country": "DE", "impact": "High"},
            {"date": d(3) + " 08:30:00", "event": "CPI", "country": "us", "impact": "high"},
        ]
        p, seen = self._patch(monkeypatch, events)
        df = self._df()
        with p:
            ps._apply_fmp_econ_calendar(df)
        assert df["Next_Macro_Event"].tolist() == ["CPI", "CPI"]
        assert df["Next_Macro_Event_Date"].tolist() == [d(3)] * 2
        assert (date.fromisoformat(seen["to"]) - date.fromisoformat(seen["frm"])).days == 60

        p, _ = self._patch(monkeypatch, events[:3])
        df = self._df()
        with p:
            ps._apply_fmp_econ_calendar(df)
        assert df["Next_Macro_Event"].iloc[0] == "High DE"

        p, _ = self._patch(monkeypatch, events[:2])
        df = self._df()
        with p:
            ps._apply_fmp_econ_calendar(df)
        assert df["Next_Macro_Event"].iloc[0] == "Low UK"

    def test_only_past_or_no_events_leaves_nan(self, monkeypatch):
        p, _ = self._patch(monkeypatch, [{"date": "2000-01-01", "event": "Old"}])
        df = self._df()
        with p:
            ps._apply_fmp_econ_calendar(df)
        assert df["Next_Macro_Event"].isna().all()
        p, _ = self._patch(monkeypatch, [])
        with p:
            ps._apply_fmp_econ_calendar(df)
        assert df["Next_Macro_Event_Date"].isna().all()

    def test_event_without_a_name_is_not_published(self, monkeypatch):
        p, _ = self._patch(monkeypatch, [{"date": "2999-01-01", "event": ""}])
        df = self._df()
        with p:
            ps._apply_fmp_econ_calendar(df)
        assert df["Next_Macro_Event"].isna().all()

    def test_vendor_failure_is_nan_not_a_crash(self, monkeypatch):
        p, _ = self._patch(monkeypatch, RuntimeError("fmp 500"))
        df = self._df()
        with p:
            ps._apply_fmp_econ_calendar(df)
        assert df["Next_Macro_Event"].isna().all()


class _FakeSectorStore:
    def __init__(self, latest, snapshots):
        self.latest, self.snapshots, self.upserts = latest, snapshots, []

    def latest_sector_snapshot_date(self):
        return self.latest

    def upsert_sector_snapshots(self, rows):
        self.upserts.append(rows)

    def get_sector_snapshots(self, as_of):
        return self.snapshots


class TestFmpSector:
    def _df(self):
        return pd.DataFrame({"Symbol": ["A", "B", "C"],
                             "sector": ["Technology", "Energy", "Unknown"]})

    def _run(self, monkeypatch, store, fetched=None):
        monkeypatch.setattr(settings_mod.settings, "FMP_SECTOR_SNAPSHOT_ENABLED", True)
        df = self._df()
        fetch = mock.Mock(return_value=fetched)
        with mock.patch("data.historical_store.HistoricalStore", lambda *a, **k: store), \
             mock.patch("data.fmp_feeds_market.fetch_sector_snapshot", fetch):
            ps._apply_fmp_sector(df)
        return df, fetch

    def test_disabled_or_no_sector_column_leaves_nan(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "FMP_SECTOR_SNAPSHOT_ENABLED", False)
        df = self._df()
        ps._apply_fmp_sector(df)
        assert df["Sector_PE"].isna().all()
        monkeypatch.setattr(settings_mod.settings, "FMP_SECTOR_SNAPSHOT_ENABLED", True)
        bare = pd.DataFrame({"Symbol": ["A"]})
        ps._apply_fmp_sector(bare)
        assert bare["Sector_PE"].isna().all()

    def test_uncovered_sector_stays_nan_not_an_average(self, monkeypatch):
        from datetime import date

        store = _FakeSectorStore(date.today().isoformat(), {
            "Technology": {"pe": 28.5, "change_pct": 0.4},
            "Energy": {"pe": None, "change_pct": "bad"}})
        df, fetch = self._run(monkeypatch, store)
        fetch.assert_not_called()                      # already fetched today
        assert df["Sector_PE"].iloc[0] == 28.5 and df["Sector_1D_Change"].iloc[0] == 0.4
        assert df[["Sector_PE", "Sector_1D_Change"]].iloc[1].isna().all()  # None / junk -> NaN
        assert df[["Sector_PE", "Sector_1D_Change"]].iloc[2].isna().all()  # unknown sector

    def test_stale_archive_triggers_one_fetch_and_upsert(self, monkeypatch):
        store = _FakeSectorStore("2000-01-01", {"Technology": {"pe": 1.0, "change_pct": 2.0}})
        df, fetch = self._run(monkeypatch, store, fetched=[{"sector": "Technology"}])
        fetch.assert_called_once()
        assert store.upserts == [[{"sector": "Technology"}]]
        assert df["Sector_PE"].iloc[0] == 1.0

    def test_empty_fetch_and_empty_archive_leave_nan(self, monkeypatch):
        store = _FakeSectorStore(None, {})
        df, _ = self._run(monkeypatch, store, fetched=None)
        assert store.upserts == []
        assert df["Sector_PE"].isna().all()

    def test_store_failure_is_nan_not_a_crash(self, monkeypatch):
        monkeypatch.setattr(settings_mod.settings, "FMP_SECTOR_SNAPSHOT_ENABLED", True)
        df = self._df()
        with mock.patch("data.historical_store.HistoricalStore",
                        side_effect=RuntimeError("sqlite locked")):
            ps._apply_fmp_sector(df)
        assert df["Sector_PE"].isna().all()


class TestFmpFeedsFailClosedOnStoreFailure:
    @pytest.mark.parametrize("flag,fn,cols", [
        ("FMP_ANALYST_ENABLED", "_apply_fmp_analyst", "_FMP_ANALYST_COLUMNS"),
        ("FMP_EARNINGS_ENABLED", "_apply_fmp_earnings", "_FMP_EARNINGS_COLUMNS"),
        ("FMP_INSIDER_ENABLED", "_apply_fmp_insider", "_FMP_INSIDER_COLUMNS"),
    ])
    def test_unreadable_archive_leaves_every_column_nan(self, monkeypatch, flag, fn, cols):
        monkeypatch.setattr(settings_mod.settings, flag, True)
        df = pd.DataFrame({"Symbol": ["AAPL"], "Price": [10.0]})
        with mock.patch("data.historical_store.HistoricalStore",
                        side_effect=RuntimeError("sqlite locked")):
            getattr(ps, fn)(df)
        for col in getattr(ps, cols):
            assert df[col].isna().all(), col

    @pytest.mark.parametrize("flag,fn,cols", [
        ("FMP_ANALYST_ENABLED", "_apply_fmp_analyst", "_FMP_ANALYST_COLUMNS"),
        ("FMP_EARNINGS_ENABLED", "_apply_fmp_earnings", "_FMP_EARNINGS_COLUMNS"),
        ("FMP_INSIDER_ENABLED", "_apply_fmp_insider", "_FMP_INSIDER_COLUMNS"),
    ])
    def test_empty_frame_or_missing_symbol_column_never_touch_the_store(self, monkeypatch, flag, fn, cols):
        monkeypatch.setattr(settings_mod.settings, flag, True)
        with mock.patch("data.historical_store.HistoricalStore",
                        side_effect=AssertionError("store must not be opened")):
            for df in (pd.DataFrame(), pd.DataFrame({"Price": [1.0]})):
                getattr(ps, fn)(df)
                for col in getattr(ps, cols):
                    assert df[col].isna().all()

    def test_next_feed_deadline_shares_budget_and_never_starves_the_last_feed(self):
        import time

        now = time.monotonic()
        # plenty left: this feed may not eat the floor reserved for the two behind it
        d = ps._fmp_next_feed_deadline(now + 100.0, 10.0, 3)
        assert 0.0 < d - now <= 100.0 - 10.0 * 2 + 0.5
        # too little for everyone's floor: plain even split
        d = ps._fmp_next_feed_deadline(now + 6.0, 10.0, 3)
        assert d - now == pytest.approx(2.0, abs=0.5)
        # the last feed gets whatever genuinely remains
        d = ps._fmp_next_feed_deadline(now + 50.0, 10.0, 1)
        assert d - now == pytest.approx(50.0, abs=0.5)
        # exhausted budget: deadline is "now", not a negative share
        assert ps._fmp_next_feed_deadline(now - 5.0, 10.0, 2) <= time.monotonic() + 0.01
        assert ps._fmp_next_feed_deadline(now + 9.0, 10.0, 0) == now + 9.0
