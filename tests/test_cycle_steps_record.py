"""
tests/test_cycle_steps_record.py
================================
``pipeline/cycle_steps_record.py`` (the ``OUTPUT_DIR/cycle_steps.json``
writer, contract C-1) and its call site in
``main_orchestrator._main_body_impl``:

* payload shape and ``outcome`` derivation;
* atomic write (no temp file left, a failed replace keeps the old file);
* skipped on a synthetic cycle; written on an abandoned (timed-out) cycle;
* never raises;
* the orchestrator writes it for mode ``full`` on success AND when the runner
  raises (the exception still propagates), and not for ``data``/``metrics``.

Every path is under ``tmp_path`` (``settings.OUTPUT_DIR`` is patched to it;
the root conftest already redirects it away from the real dir).
"""
from __future__ import annotations

import asyncio
import json
import math
import os
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict

import pytest

import pipeline.cycle_steps_record as rec_mod
from pipeline.context import RunContext
from pipeline.cycle_abandon import is_cycle_abandoned, mark_cycle_abandoned
from pipeline.cycle_steps_record import (
    build_cycle_steps_payload,
    cycle_steps_path,
    derive_outcome,
    normalize_step_records,
    write_cycle_steps,
)
from pipeline.synthetic_gate import SYNTHETIC_FLAG_KEY
from settings import settings


def _noop(*_a: Any, **_kw: Any) -> None:
    return None


def _ctx(records=None) -> RunContext:
    ctx = RunContext(
        force_account=False,
        started_at=datetime.now(),
        watchlist_file="watchlist.txt",
        fetch_account_snapshot_fn=_noop,
        build_macro_dto_fn=_noop,
        get_provider_fn=_noop,
        fetch_bars_fn=lambda *a: {},
        build_context_extras_fn=lambda *a: {},
        advisory_evaluate_fn=_noop,
    )
    if records is not None:
        ctx.step_records = list(records)
    return ctx


def _row(index: int, status: str, name: str = "s", duration: Any = 1.0, error=None) -> Dict[str, Any]:
    return {"index": index, "name": name, "step_class": "X", "status": status,
            "duration_seconds": duration, "error": error}


_START = datetime(2026, 11, 26, 19, 1, tzinfo=timezone.utc)
_END = datetime(2026, 11, 26, 19, 5, 12, tzinfo=timezone.utc)


def _write(ctx, tmp_path, **kw):
    return write_cycle_steps(
        ctx, cycle_started_at=_START, cycle_finished_at=_END, total_seconds=252.1,
        output_dir=tmp_path, **kw,
    )


class TestPayload:
    def test_shape_and_values(self):
        ctx = _ctx([_row(0, "ran", "data"), _row(1, "ran", "snapshot", 0.5)])
        payload = build_cycle_steps_payload(
            ctx, cycle_started_at=_START, cycle_finished_at=_END, total_seconds=252.1,
        )
        assert set(payload) == {"cycle_started_at", "cycle_finished_at", "outcome",
                                "data_is_synthetic", "total_seconds", "steps"}
        assert payload["cycle_started_at"] == "2026-11-26T19:01:00+00:00"
        assert payload["cycle_finished_at"] == "2026-11-26T19:05:12+00:00"
        assert payload["outcome"] == "succeeded"
        assert payload["data_is_synthetic"] is False
        assert payload["total_seconds"] == 252.1
        assert [s["name"] for s in payload["steps"]] == ["data", "snapshot"]

    @pytest.mark.parametrize("statuses,raised,expected", [
        (["ran", "skipped"], False, "succeeded"),
        (["ran", "failed", "not_reached"], False, "failed"),
        (["ran", "timed_out", "not_reached"], False, "timed_out"),
        (["ran", "failed", "timed_out"], False, "timed_out"),
        (["ran", "not_reached"], True, "failed"),
        (["ran", "cancelled", "not_reached"], True, "cancelled"),
        (["ran", "cancelled"], False, "cancelled"),
        (["failed", "cancelled"], True, "failed"),
        (["timed_out", "cancelled"], True, "timed_out"),
        ([], True, "failed"),
        ([], False, "succeeded"),
    ])
    def test_outcome(self, statuses, raised, expected):
        steps = [_row(i, s) for i, s in enumerate(statuses)]
        assert derive_outcome(steps, raised=raised) == expected

    def test_malformed_rows_are_dropped_and_nan_is_null(self):
        rows = [
            _row(1, "ran", "b", float("nan")),
            {"index": "2", "status": "ran"},          # non-int index
            {"index": True, "status": "ran"},         # bool index
            {"index": 3, "status": "healthy"},        # unknown status
            "not a dict",
            _row(0, "ran", "a", float("inf")),
        ]
        out = normalize_step_records(rows)
        assert [(r["index"], r["name"]) for r in out] == [(0, "a"), (1, "b")]
        assert all(r["duration_seconds"] is None for r in out)

    def test_missing_step_records_attribute(self):
        payload = build_cycle_steps_payload(
            SimpleNamespace(context_extras={}), cycle_started_at=_START,
            cycle_finished_at=_END, total_seconds=float("nan"), raised=True,
        )
        assert payload["steps"] == []
        assert payload["outcome"] == "failed"
        assert payload["total_seconds"] is None


class TestSyntheticUnknown:
    def test_gate_failure_is_unknown_not_false(self, monkeypatch):
        import pipeline.synthetic_gate as sg

        def boom(ctx):
            raise RuntimeError("gate broke")

        monkeypatch.setattr(sg, "is_cycle_synthetic", boom)
        payload = build_cycle_steps_payload(_ctx([_row(0, "ran")]), cycle_started_at=_START,
                                            cycle_finished_at=_END, total_seconds=1.0)
        assert payload["data_is_synthetic"] is None


class TestWrite:
    def test_writes_atomically_and_leaves_no_temp_file(self, tmp_path):
        ctx = _ctx([_row(0, "ran", "data")])
        path = _write(ctx, tmp_path)
        assert path == tmp_path / "cycle_steps.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["steps"][0]["name"] == "data"
        assert [p.name for p in tmp_path.iterdir()] == ["cycle_steps.json"]

    def test_failed_replace_keeps_the_old_file_and_cleans_up(self, tmp_path, monkeypatch):
        old = tmp_path / "cycle_steps.json"
        old.write_text('{"old": true}', encoding="utf-8")

        def _boom(*_a, **_kw):
            raise OSError("disk full")

        monkeypatch.setattr(rec_mod.os, "replace", _boom)
        assert _write(_ctx([_row(0, "ran")]), tmp_path) is None
        assert json.loads(old.read_text(encoding="utf-8")) == {"old": True}
        assert [p.name for p in tmp_path.iterdir()] == ["cycle_steps.json"]

    def test_synthetic_cycle_is_skipped(self, tmp_path):
        ctx = _ctx([_row(0, "ran")])
        ctx.context_extras[SYNTHETIC_FLAG_KEY] = True
        assert _write(ctx, tmp_path) is None
        assert not (tmp_path / "cycle_steps.json").exists()

    def test_abandoned_cycle_still_writes(self, tmp_path):
        ctx = _ctx([_row(0, "ran"), _row(1, "timed_out", "advisory"), _row(2, "not_reached")])
        mark_cycle_abandoned(ctx, "step 'advisory' timed out")
        assert is_cycle_abandoned(ctx)
        path = _write(ctx, tmp_path)
        assert path is not None
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["outcome"] == "timed_out"
        assert [s["status"] for s in data["steps"]] == ["ran", "timed_out", "not_reached"]

    def test_never_raises_when_output_dir_is_a_file(self, tmp_path):
        not_a_dir = tmp_path / "file"
        not_a_dir.write_text("x", encoding="utf-8")
        assert write_cycle_steps(
            _ctx([_row(0, "ran")]), cycle_started_at=_START, cycle_finished_at=_END,
            total_seconds=1.0, output_dir=not_a_dir,
        ) is None

    def test_never_raises_on_a_broken_ctx(self, tmp_path):
        class _Broken:
            @property
            def context_extras(self):
                raise RuntimeError("broken")

            @property
            def step_records(self):
                raise RuntimeError("broken")

        # A broken ctx writes an honest empty record or nothing; never raises.
        _write(_Broken(), tmp_path)

    def test_default_path_follows_settings_output_dir(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        assert cycle_steps_path() == tmp_path / "cycle_steps.json"
        write_cycle_steps(_ctx([_row(0, "ran")]), cycle_started_at=_START,
                          cycle_finished_at=_END, total_seconds=1.0)
        assert (tmp_path / "cycle_steps.json").exists()

    def test_written_json_is_strict(self, tmp_path):
        ctx = _ctx([_row(0, "ran", "a", float("nan"))])
        path = _write(ctx, tmp_path)
        text = path.read_text(encoding="utf-8")
        assert "NaN" not in text
        json.loads(text, parse_constant=lambda c: pytest.fail(f"non-strict {c}"))


# ---------------------------------------------------------------------------
# main_orchestrator._main_body_impl call site
# ---------------------------------------------------------------------------

def _patch_runner(monkeypatch, fake_run):
    import pipeline.runner as runner_mod

    monkeypatch.setattr(runner_mod.AsyncPipelineRunner, "run", fake_run)


@pytest.fixture
def _orchestrator(tmp_path, monkeypatch):
    import main_orchestrator

    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(main_orchestrator, "_dispatch_daily_summary", lambda ctx: None)
    return main_orchestrator


class TestOrchestratorWriter:
    def test_full_mode_success_writes(self, _orchestrator, tmp_path, monkeypatch):
        async def _fake_run(self, ctx, progress=None):
            for i, step in enumerate(self._steps):
                ctx.step_records.append(_row(i, "ran", step.name, 0.1))

        _patch_runner(monkeypatch, _fake_run)
        asyncio.run(_orchestrator._main_body_impl(False, mode="full"))
        data = json.loads((tmp_path / "cycle_steps.json").read_text(encoding="utf-8"))
        assert data["outcome"] == "succeeded"
        assert data["data_is_synthetic"] is False
        assert [s["index"] for s in data["steps"]] == list(range(16))  # AdviceLogStep made it 16
        names = [s["name"] for s in data["steps"]]
        assert names.index("options_shadow") == names.index("lab_sleeves") + 1
        assert names.index("agent_paper") == names.index("options_shadow") + 1
        assert names.index("advice_log") > names.index("agent_paper")  # after every trading step
        started = datetime.fromisoformat(data["cycle_started_at"])
        finished = datetime.fromisoformat(data["cycle_finished_at"])
        assert started.tzinfo is not None and finished >= started
        assert data["total_seconds"] is not None and math.isfinite(data["total_seconds"])

    def test_full_mode_raise_still_writes_and_propagates(self, _orchestrator, tmp_path, monkeypatch):
        boom = RuntimeError("step blew up")

        async def _fake_run(self, ctx, progress=None):
            ctx.step_records.append(_row(0, "ran", "data"))
            ctx.step_records.append(_row(1, "failed", "paper_corporate_actions",
                                         error="RuntimeError: step blew up"))
            raise boom

        _patch_runner(monkeypatch, _fake_run)
        with pytest.raises(RuntimeError) as ei:
            asyncio.run(_orchestrator._main_body_impl(False, mode="full"))
        assert ei.value is boom
        data = json.loads((tmp_path / "cycle_steps.json").read_text(encoding="utf-8"))
        assert data["outcome"] == "failed"
        assert data["steps"][1]["error"] == "RuntimeError: step blew up"

    def test_full_mode_timeout_writes_even_though_abandoned(self, _orchestrator, tmp_path, monkeypatch):
        async def _fake_run(self, ctx, progress=None):
            ctx.step_records.append(_row(0, "timed_out", "data"))
            mark_cycle_abandoned(ctx, "step 'data' timed out")
            raise TimeoutError()

        _patch_runner(monkeypatch, _fake_run)
        with pytest.raises(TimeoutError):
            asyncio.run(_orchestrator._main_body_impl(False, mode="full"))
        data = json.loads((tmp_path / "cycle_steps.json").read_text(encoding="utf-8"))
        assert data["outcome"] == "timed_out"

    def test_runner_raise_with_no_failed_row_is_failed(self, _orchestrator, tmp_path, monkeypatch):
        async def _fake_run(self, ctx, progress=None):
            raise ValueError("before any record")

        _patch_runner(monkeypatch, _fake_run)
        with pytest.raises(ValueError):
            asyncio.run(_orchestrator._main_body_impl(False, mode="full"))
        data = json.loads((tmp_path / "cycle_steps.json").read_text(encoding="utf-8"))
        assert data["outcome"] == "failed"

    def test_synthetic_cycle_writes_nothing(self, _orchestrator, tmp_path, monkeypatch):
        async def _fake_run(self, ctx, progress=None):
            ctx.context_extras[SYNTHETIC_FLAG_KEY] = True
            ctx.step_records.append(_row(0, "ran", "data"))

        _patch_runner(monkeypatch, _fake_run)
        asyncio.run(_orchestrator._main_body_impl(False, mode="full"))
        assert not (tmp_path / "cycle_steps.json").exists()

    @pytest.mark.parametrize("mode", ["data", "metrics"])
    def test_partial_modes_write_nothing(self, _orchestrator, tmp_path, monkeypatch, mode):
        async def _fake_run(self, ctx, progress=None):
            ctx.step_records.append(_row(0, "ran", "data"))

        _patch_runner(monkeypatch, _fake_run)
        asyncio.run(_orchestrator._main_body_impl(False, mode=mode))
        assert not (tmp_path / "cycle_steps.json").exists()

    def test_writer_failure_never_fails_the_cycle(self, _orchestrator, tmp_path, monkeypatch):
        async def _fake_run(self, ctx, progress=None):
            ctx.step_records.append(_row(0, "ran", "data"))

        def _boom(*_a, **_kw):
            raise OSError("read-only fs")

        _patch_runner(monkeypatch, _fake_run)
        monkeypatch.setattr(rec_mod, "_atomic_write_json", _boom)
        asyncio.run(_orchestrator._main_body_impl(False, mode="full"))
        assert not (tmp_path / "cycle_steps.json").exists()
        assert not any(p.name.startswith("cycle_steps.json.tmp") for p in tmp_path.iterdir())
        assert os.path.isdir(tmp_path)


def test_cancelled_status_survives_normalize_and_payload():
    ctx = SimpleNamespace(step_records=[
        {"index": 0, "name": "a", "step_class": "A", "status": "ran", "duration_seconds": 1.0, "error": None},
        {"index": 1, "name": "b", "step_class": "B", "status": "cancelled", "duration_seconds": 2.0,
         "error": "CancelledError: "}])
    payload = build_cycle_steps_payload(ctx, cycle_started_at=_START, cycle_finished_at=_END,
                                        total_seconds=3.0, raised=True)
    assert payload["outcome"] == "cancelled"
    assert [s["status"] for s in payload["steps"]] == ["ran", "cancelled"]
