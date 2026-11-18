"""
tests/test_pipeline_stale_bars_and_macro_report.py
===================================================
Data-pipeline review (2026-11-18) fixes in ``main_orchestrator.py`` /
``pipeline/production_steps.py`` / ``pipeline/advisory_inputs.py`` /
``pipeline/synthetic_gate.py``.

Covers:
  1. Fabricated macro keys travel with the data. ``fetch_all_data_async(...,
     macro_report=...)`` reads ``last_macro_raw_fabricated_keys`` /
     ``last_macro_raw_as_of`` in the fetch's own worker thread, so a later
     overwrite of the engine attribute (the daemon reuses one engine across
     cycles) or a straggler thread from a timed-out fetch cannot change what
     the cycle sees. Without ``macro_report`` the call is the exact old
     ``asyncio.to_thread(de.fetch_macro_raw)``. ``AsyncDataFetchStep`` stores the
     result in ``context_extras``, ``RunPipelineStep`` hands it to
     ``run_pipeline`` (which puts it on the inner ``RunContext``), and
     ``MacroStep`` prefers it over the engine attribute. A stand-in
     ``fetch_all_data_async`` / ``run_pipeline`` that does not name the new
     parameter keeps working.
  2. A cycle whose bars carry ``df.attrs["stale_last_bar_date"]`` (the due
     top-up failed) records the stale symbols, warns, skips the freshness
     stamp, and goes synthetic (``REASON_ALL_BARS_STALE``) only when EVERY
     frame is stale.
  3. ``universe_funnel["fund_raw_count"]`` counts only symbols with a
     non-empty ``info``.
"""
from __future__ import annotations

import asyncio
import threading
import time
import types
from datetime import datetime, timezone
from unittest import mock

import pandas as pd
import pytest

import data_engine
import main_orchestrator as mo
from data_engine import MockDataEngine
from macro_engine import MacroEngine
from main_orchestrator import EngineContext
from pipeline import synthetic_gate
from pipeline.advisory_inputs import macro_as_of_from_engine, macro_fabricated_keys_from_engine
from pipeline.context import RunContext
from pipeline.production_steps import (
    AsyncDataFetchStep,
    MacroStep,
    RunPipelineStep,
    _collect_stale_bars,
    _count_fund_raw_with_info,
)

STALE_ATTR = "stale_last_bar_date"

#: Pinned "now" for the FRED staleness bound (data_engine.
#: FRED_MAX_OBSERVATION_AGE_DAYS, folded in by the merge with #1186): the
#: SAHMREALTIME fake below ends 2026-09-01, which the 100-day monthly bound
#: would reject from 2026-12-11 on.
PINNED_NOW = datetime(2026, 11, 18, 15, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _pin_fred_now(monkeypatch):
    monkeypatch.setattr(data_engine, "_utc_now", lambda: PINNED_NOW)


# ── shared builders ───────────────────────────────────────────────────────────

def _bars(rows: int = 3, stale: str | None = None) -> pd.DataFrame:
    df = pd.DataFrame(
        {"Open": [1.0] * rows, "High": [1.0] * rows, "Low": [1.0] * rows,
         "Close": [1.0] * rows, "Volume": [1] * rows},
        index=pd.date_range("2025-01-01", periods=rows),
    )
    if stale is not None:
        df.attrs[STALE_ATTR] = stale
    return df


def _make_ctx(**kwargs) -> RunContext:
    return RunContext(
        force_account=False,
        started_at=datetime.now(timezone.utc),
        watchlist_file="watchlist.txt",
        fetch_account_snapshot_fn=lambda *a, **k: None,
        build_universe_fn=lambda *a, **k: [],
        build_macro_dto_fn=lambda *a, **k: None,
        get_provider_fn=lambda *a, **k: None,
        fetch_bars_fn=lambda *a, **k: {},
        build_context_extras_fn=lambda *a, **k: {},
        advisory_evaluate_fn=lambda *a, **k: None,
        **kwargs,
    )


class _MacroEngine:
    """Real-engine stand-in: fetch_macro_raw publishes the two attributes."""

    def __init__(self, fabricated=frozenset({"VIXCLS"}), as_of=None, *, delay=0.0):
        self.last_macro_raw_fabricated_keys = frozenset()
        self.last_macro_raw_as_of = {}
        self._fabricated = frozenset(fabricated)
        self._as_of = as_of if as_of is not None else {"VIXCLS": None}
        self._delay = delay
        self.macro_calls = 0

    def fetch_macro_raw(self):
        self.macro_calls += 1
        if self._delay:
            time.sleep(self._delay)
        self.last_macro_raw_fabricated_keys = self._fabricated
        self.last_macro_raw_as_of = dict(self._as_of)
        return {"T10Y2Y": 0.5, "BAMLH0A0HYM2": 3.0, "VIXCLS": 15.0}

    def fetch_fundamentals_raw(self, tickers):
        return {t: {"info": {"sym": t}} for t in tickers}

    def fetch_technical_raw_cached(self, tickers):
        return {t: _bars() for t in tickers}


# ── 1a. fetch_all_data_async(macro_report=...) ────────────────────────────────

class TestFetchAllDataMacroReport:
    def test_report_captures_keys_and_survives_a_later_overwrite(self):
        engine = _MacroEngine(fabricated={"VIXCLS"}, as_of={"VIXCLS": None, "T10Y2Y": "2026-11-17"})
        report: dict = {}
        macro_raw, _, _ = asyncio.run(mo.fetch_all_data_async(engine, ["AAPL"], macro_report=report))

        # Another fetch (or a straggler thread) overwrites the shared engine
        # attributes after this cycle's fetch returned.
        engine.last_macro_raw_fabricated_keys = frozenset()
        engine.last_macro_raw_as_of = {}

        assert macro_raw["VIXCLS"] == 15.0
        assert report["fabricated_keys"] == frozenset({"VIXCLS"})
        assert isinstance(report["fabricated_keys"], frozenset)
        assert report["as_of"] == {"VIXCLS": None, "T10Y2Y": "2026-11-17"}

    def test_attributes_are_read_in_the_same_worker_thread_as_the_fetch(self):
        seen: dict = {}

        class _Spy(_MacroEngine):
            def fetch_macro_raw(self):
                seen["fetch_thread"] = threading.get_ident()
                return super().fetch_macro_raw()

            @property
            def last_macro_raw_fabricated_keys(self):
                seen["read_thread"] = threading.get_ident()
                return frozenset({"VIXCLS"})

            @last_macro_raw_fabricated_keys.setter
            def last_macro_raw_fabricated_keys(self, value):
                pass

        engine = _Spy()
        asyncio.run(mo.fetch_all_data_async(engine, ["AAPL"], macro_report={}))
        assert seen["read_thread"] == seen["fetch_thread"]
        assert seen["fetch_thread"] != threading.get_ident()

    def test_mistyped_attributes_read_as_empty_and_unknown(self):
        # A MagicMock attribute is neither a set nor a dict.
        engine = mock.MagicMock()
        engine.fetch_macro_raw.return_value = {"VIXCLS": 18.0}
        engine.fetch_fundamentals_raw.return_value = {}
        engine.fetch_technical_raw_cached.return_value = {}
        report: dict = {}
        macro_raw, _, _ = asyncio.run(mo.fetch_all_data_async(engine, ["AAPL"], macro_report=report))
        assert macro_raw == {"VIXCLS": 18.0}
        assert report["fabricated_keys"] == frozenset()
        assert report["as_of"] is None

    def test_failed_macro_fetch_leaves_the_report_empty(self):
        engine = _MacroEngine()

        def _boom():
            raise RuntimeError("FRED down")

        engine.fetch_macro_raw = _boom
        report = {"fabricated_keys": frozenset({"STALE"}), "as_of": {"X": None}}
        macro_raw, _, tech = asyncio.run(mo.fetch_all_data_async(engine, ["AAPL"], macro_report=report))
        assert macro_raw == {}
        assert "fabricated_keys" not in report and "as_of" not in report
        assert tech  # the other sub-fetches are unaffected

    def test_timed_out_macro_fetch_leaves_the_report_empty_even_after_the_straggler_finishes(
        self, monkeypatch,
    ):
        monkeypatch.setattr(mo.settings, "DATA_FETCH_TASK_TIMEOUT_SECONDS", 0.1)
        engine = _MacroEngine(delay=0.5)
        report: dict = {}
        # asyncio.run() joins the executor on exit, so the straggler worker has
        # finished (and set the engine attributes) by the time this returns.
        macro_raw, _, _ = asyncio.run(mo.fetch_all_data_async(engine, ["AAPL"], macro_report=report))
        assert macro_raw == {}
        assert engine.last_macro_raw_fabricated_keys == frozenset({"VIXCLS"})  # straggler did run
        assert report == {}

    def test_without_macro_report_the_call_is_the_exact_old_one(self, monkeypatch):
        engine = _MacroEngine()
        called = []
        real_to_thread = asyncio.to_thread

        async def _spy(func, *args, **kwargs):
            called.append(func)
            return await real_to_thread(func, *args, **kwargs)

        monkeypatch.setattr(mo.asyncio, "to_thread", _spy)
        macro_raw, _, _ = asyncio.run(mo.fetch_all_data_async(engine, ["AAPL"]))
        assert macro_raw["VIXCLS"] == 15.0
        assert engine.fetch_macro_raw in called
        assert mo._fetch_macro_with_report not in called

    def test_return_shape_is_unchanged_with_macro_report(self):
        engine = _MacroEngine()
        out = asyncio.run(mo.fetch_all_data_async(engine, ["AAPL"], macro_report={}))
        assert isinstance(out, tuple) and len(out) == 3
        macro_raw, fund_raw, tech_raw = out
        assert isinstance(macro_raw, dict) and "VIXCLS" in macro_raw
        assert set(fund_raw) == {"AAPL"}
        assert {"AAPL", "SPY"} <= set(tech_raw)


class TestEngineAttributeHelpers:
    def test_fabricated_keys_validated(self):
        ok = types.SimpleNamespace(last_macro_raw_fabricated_keys={"A", "B"})
        assert macro_fabricated_keys_from_engine(ok) == frozenset({"A", "B"})
        assert isinstance(macro_fabricated_keys_from_engine(ok), frozenset)
        assert macro_fabricated_keys_from_engine(types.SimpleNamespace()) == frozenset()
        assert macro_fabricated_keys_from_engine(mock.MagicMock()) == frozenset()
        bad = types.SimpleNamespace(last_macro_raw_fabricated_keys="VIXCLS")
        assert macro_fabricated_keys_from_engine(bad) == frozenset()

    def test_as_of_validated(self):
        ok = types.SimpleNamespace(last_macro_raw_as_of={"VIXCLS": "2026-11-17", "T10Y2Y": None})
        assert macro_as_of_from_engine(ok) == {"VIXCLS": "2026-11-17", "T10Y2Y": None}
        assert macro_as_of_from_engine(types.SimpleNamespace()) is None
        assert macro_as_of_from_engine(mock.MagicMock()) is None

    def test_build_macro_dto_uses_the_validated_reads(self, monkeypatch):
        """build_macro_dto (advisory path): a MagicMock engine's auto-attributes
        no longer reach macro_killswitch_data_unavailable / the DTO as-of."""
        import pipeline.advisory_inputs as ai

        engine = mock.MagicMock()
        engine.fetch_macro_raw.return_value = {"T10Y2Y": 0.5, "BAMLH0A0HYM2": 3.0, "VIXCLS": 16.0}
        engine.fetch_technical_raw.return_value = {}
        me = mock.MagicMock()
        me.data_engine = engine
        me._calculate_sahm_rule_detailed.return_value = (0.1, False)
        me.compute_hmm_risk_on_probability.return_value = None
        monkeypatch.setattr(ai, "get_macro_engine", lambda key: me)
        monkeypatch.setattr("settings.settings.FRED_API_KEY", "k", raising=False)
        monkeypatch.setattr("settings.settings.HISTORICAL_STORE_ENABLED", False, raising=False)
        dto = ai.build_macro_dto()
        assert dto.data_unavailable is False
        assert dto.macro_data_as_of is None


# ── 1b. MacroStep prefers the context value ───────────────────────────────────

class _FakeFred:
    """Models FRED's ordering: ascending by default, newest first with
    ``sort_order='desc'``, ``limit`` applied after ordering (the Sahm read now
    asks for the latest observations through ``data_engine.fred_latest_observation``)."""

    def get_series(self, series_id, limit=None, sort_order="asc", **_kwargs):
        if series_id != "SAHMREALTIME":
            return pd.Series(dtype=float)
        s = pd.Series(
            [0.1, 0.2, 0.15],
            index=pd.to_datetime(["2026-07-01", "2026-08-01", "2026-09-01"]),
        )
        if sort_order == "desc":
            s = s.iloc[::-1]
        return s.iloc[:limit] if limit else s


class _FredEngine:
    fred = _FakeFred()


_HEALTHY_RAW = {"T10Y2Y": 0.5, "BAMLH0A0HYM2": 3.5, "UNRATE": 3.8, "VIXCLS": 15.0}


def _macro_ctx(market, extras=None) -> RunContext:
    ctx = _make_ctx(
        symbols=[], market=market, tech_raw={}, macro_raw=dict(_HEALTHY_RAW),
        engine_context=EngineContext(macro_engine=MacroEngine(data_engine=_FredEngine())),
    )
    ctx.context_extras.update(extras or {})
    return ctx


class TestMacroStepPrefersContextValue:
    def test_context_value_marks_fabricated_even_when_the_engine_attribute_was_cleared(self):
        # The straggler scenario: the shared engine's attribute was overwritten
        # with an empty set after this cycle's fetch.
        market = types.SimpleNamespace(last_macro_raw_fabricated_keys=frozenset())
        ctx = _macro_ctx(market, {"macro_raw_fabricated_keys": frozenset({"VIXCLS"})})
        MacroStep().run(ctx)
        assert ctx.macro_dto.data_unavailable is True
        assert ctx.macro_dto.killSwitch is True

    def test_context_value_wins_over_a_stale_engine_attribute_the_other_way(self):
        market = types.SimpleNamespace(last_macro_raw_fabricated_keys=frozenset({"VIXCLS"}))
        ctx = _macro_ctx(market, {"macro_raw_fabricated_keys": frozenset()})
        MacroStep().run(ctx)
        assert ctx.macro_dto.data_unavailable is False

    def test_no_captured_keys_fails_closed_whatever_the_engine_attribute_says(self):
        # Unknown provenance fails closed (same as AsyncDataFetchStep): the
        # racy engine attribute is never consulted, even when it says measured.
        for attr in (frozenset({"VIXCLS"}), frozenset()):
            market = types.SimpleNamespace(last_macro_raw_fabricated_keys=attr)
            ctx = _macro_ctx(market)
            MacroStep().run(ctx)
            assert ctx.macro_dto.data_unavailable is True
            assert ctx.macro_dto.killSwitch is True

    def test_a_mistyped_context_value_is_ignored_and_fails_closed(self):
        market = types.SimpleNamespace(last_macro_raw_fabricated_keys=frozenset())
        ctx = _macro_ctx(market, {"macro_raw_fabricated_keys": "VIXCLS"})
        MacroStep().run(ctx)
        assert ctx.macro_dto.data_unavailable is True


class TestMacroSnapshotRaceAndFallbacks:
    """fetch_macro_raw_snapshot() closes the attribute race; uncaptured
    fabricated keys fail closed instead of reading the racy attribute."""

    class _SnapshotEngine:
        # Legacy attributes say "nothing fabricated" (a straggler overwrote
        # them); the snapshot, frozen with the values, says VIXCLS is a placeholder.
        last_macro_raw_fabricated_keys = frozenset()
        last_macro_raw_as_of = {}

        def __init__(self):
            self.raw_calls = 0

        def fetch_macro_raw(self):
            self.raw_calls += 1
            return {"VIXCLS": 99.0}

        def fetch_macro_raw_snapshot(self):
            return types.SimpleNamespace(
                values={"T10Y2Y": 0.5, "VIXCLS": 15.0},
                fabricated_keys=frozenset({"VIXCLS"}),
                as_of={"VIXCLS": None, "T10Y2Y": "2026-11-17"},
            )

    def test_fetch_macro_with_report_uses_the_snapshot_not_the_attributes(self):
        engine = self._SnapshotEngine()
        values, fabricated, as_of = mo._fetch_macro_with_report(engine)
        assert values == {"T10Y2Y": 0.5, "VIXCLS": 15.0}
        assert fabricated == frozenset({"VIXCLS"})
        assert as_of == {"VIXCLS": None, "T10Y2Y": "2026-11-17"}
        assert engine.raw_calls == 0  # never a second fetch

    def test_fetch_all_data_async_report_carries_the_snapshot_keys(self):
        class _E(self._SnapshotEngine):
            def fetch_fundamentals_raw(self, tickers):
                return {}

            def fetch_technical_raw_cached(self, tickers):
                return {}

        report: dict = {}
        asyncio.run(mo.fetch_all_data_async(_E(), ["AAPL"], macro_report=report))
        assert report["fabricated_keys"] == frozenset({"VIXCLS"})

    def test_legacy_engine_without_snapshot_method_still_works(self):
        engine = _MacroEngine(fabricated={"VIXCLS"}, as_of={"VIXCLS": None})
        values, fabricated, as_of = mo._fetch_macro_with_report(engine)
        assert values["VIXCLS"] == 15.0
        assert fabricated == frozenset({"VIXCLS"})
        assert as_of == {"VIXCLS": None}
        assert engine.macro_calls == 1

    def test_snapshot_fallback_never_reads_the_attribute(self):
        from pipeline.production_steps import _macro_fabricated_keys_for_snapshot

        market = types.SimpleNamespace(last_macro_raw_fabricated_keys=frozenset())
        ctx = types.SimpleNamespace(market=market, context_extras={})
        assert _macro_fabricated_keys_for_snapshot(ctx) is None
        ctx.context_extras["macro_raw_fabricated_keys"] = frozenset({"VIXCLS"})
        assert _macro_fabricated_keys_for_snapshot(ctx) == frozenset({"VIXCLS"})


# ── 1c. run_pipeline / RunPipelineStep threading ──────────────────────────────

class TestRunPipelineThreading:
    def test_run_pipeline_puts_the_keys_on_the_inner_context(self, monkeypatch):
        captured = {}

        class _FakeRunner:
            def __init__(self, steps):
                pass

            def run(self, ctx, progress=None):
                captured["extras"] = dict(ctx.context_extras)

        monkeypatch.setattr("pipeline.runner.PipelineRunner", _FakeRunner)
        mo.run_pipeline(
            ["AAPL"], {}, {}, {}, macro_raw_fabricated_keys=frozenset({"VIXCLS"}),
        )
        assert captured["extras"]["macro_raw_fabricated_keys"] == frozenset({"VIXCLS"})

        mo.run_pipeline(["AAPL"], {}, {}, {})
        assert "macro_raw_fabricated_keys" not in captured["extras"]

    def test_step_passes_the_keys_to_a_run_pipeline_that_names_the_parameter(self, monkeypatch):
        seen = {}

        def _run_pipeline(tickers, macro_raw, fund_raw, tech_raw, data_engine=None,
                          robinhood_positions=None, engines=None, progress=None, *,
                          data_is_synthetic=False, synthetic_reason=None,
                          macro_raw_fabricated_keys=None):
            seen["keys"] = macro_raw_fabricated_keys
            return pd.DataFrame(), None, None

        monkeypatch.setattr(mo, "run_pipeline", _run_pipeline)
        ctx = _make_ctx(symbols=["AAPL"], macro_raw={}, fund_raw={}, tech_raw={})
        ctx.context_extras["macro_raw_fabricated_keys"] = frozenset({"VIXCLS"})
        RunPipelineStep().run(ctx)
        assert seen["keys"] == frozenset({"VIXCLS"})

    def test_step_keeps_the_old_call_shape_for_a_stand_in_without_the_parameter(self, monkeypatch):
        seen = {}

        def _fake(tickers, macro_raw, fund_raw, tech_raw, **kwargs):
            seen["kwargs"] = dict(kwargs)
            return pd.DataFrame(), None, None

        monkeypatch.setattr(mo, "run_pipeline", _fake)
        ctx = _make_ctx(symbols=["AAPL"], macro_raw={}, fund_raw={}, tech_raw={})
        ctx.context_extras["macro_raw_fabricated_keys"] = frozenset({"VIXCLS"})
        RunPipelineStep().run(ctx)
        assert "macro_raw_fabricated_keys" not in seen["kwargs"]

    def test_step_passes_nothing_when_no_keys_were_captured(self, monkeypatch):
        seen = {}

        def _run_pipeline(tickers, macro_raw, fund_raw, tech_raw, data_engine=None,
                          robinhood_positions=None, engines=None, progress=None, *,
                          data_is_synthetic=False, synthetic_reason=None,
                          macro_raw_fabricated_keys=None):
            seen["called_with"] = macro_raw_fabricated_keys
            return pd.DataFrame(), None, None

        monkeypatch.setattr(mo, "run_pipeline", _run_pipeline)
        ctx = _make_ctx(symbols=["AAPL"], macro_raw={}, fund_raw={}, tech_raw={})
        RunPipelineStep().run(ctx)
        assert seen["called_with"] is None


# ── AsyncDataFetchStep harness ────────────────────────────────────────────────

class _RealLookingEngine:
    """Not a MockDataEngine, so the cycle is not synthetic by engine identity."""

    last_macro_raw_fabricated_keys = frozenset()
    last_macro_raw_as_of = {}


class _Harness:
    """Drives ``AsyncDataFetchStep.run`` with every non-fetch dependency patched."""

    def __init__(self, monkeypatch, fetch):
        self.refreshed = []
        self.telemetry = mock.MagicMock(name="telemetry")
        build = types.SimpleNamespace(
            symbols=["AAA", "BBB"], watchlist=[], discovered=[], held=set(),
            recently_closed=set(), default_tickers_is_fallback=False,
        )
        monkeypatch.setattr("pipeline.advisory_inputs.build_universe_detailed", lambda *a, **k: build)
        self._patches = [
            mock.patch("main_orchestrator.fetch_account_snapshot", side_effect=RuntimeError("no RH")),
            mock.patch("main_orchestrator.fetch_all_data_async", fetch),
            mock.patch(
                "main_orchestrator.GlobalKillSwitch",
                lambda *a, **k: type("K", (), {"is_active": lambda s: False, "reason": lambda s: None})(),
            ),
            mock.patch("main_orchestrator._mark_data_refreshed", lambda: self.refreshed.append(True)),
            mock.patch("main_orchestrator.telemetry", self.telemetry),
        ]

    def run(self, ctx=None) -> RunContext:
        ctx = ctx or _make_ctx()
        if ctx.market is None:
            ctx.market = _RealLookingEngine()
        for p in self._patches:
            p.start()
        try:
            asyncio.run(AsyncDataFetchStep().run(ctx))
        finally:
            for p in reversed(self._patches):
                p.stop()
        return ctx

    def warnings(self) -> list:
        return [str(c.args[0]) for c in self.telemetry.warning.call_args_list]


def _fetch_returning(tech, fund=None, macro=None):
    async def _fetch(de, tickers, *, macro_report=None, **kwargs):
        if macro_report is not None:
            macro_report["fabricated_keys"] = frozenset({"VIXCLS"})
            macro_report["as_of"] = {"VIXCLS": None}
        return (macro if macro is not None else {"VIXCLS": 15.0}), (fund or {}), tech
    return _fetch


# ── 1d. AsyncDataFetchStep stores the report ──────────────────────────────────

class TestAsyncDataFetchStepMacroReport:
    def test_report_lands_in_context_extras(self, monkeypatch):
        h = _Harness(monkeypatch, _fetch_returning({"AAA": _bars(), "BBB": _bars()}))
        ctx = h.run()
        assert ctx.context_extras["macro_raw_fabricated_keys"] == frozenset({"VIXCLS"})
        assert ctx.context_extras["macro_raw_as_of"] == {"VIXCLS": None}

    def test_stand_in_without_macro_report_keeps_working(self, monkeypatch):
        calls = []

        async def _old_style(de, tickers):
            calls.append((de, tuple(tickers)))
            return {"VIXCLS": 15.0}, {}, {"AAA": _bars()}

        h = _Harness(monkeypatch, _old_style)
        ctx = h.run()
        assert len(calls) == 1
        # Nothing travelled with the data: unknown -> fail closed (all keys).
        from pipeline.advisory_inputs import MACRO_SNAPSHOT_KEYS
        assert ctx.context_extras["macro_raw_fabricated_keys"] == MACRO_SNAPSHOT_KEYS
        assert "macro_raw_as_of" not in ctx.context_extras

    def test_failed_macro_fetch_fails_closed_in_the_context(self, monkeypatch):
        async def _fetch(de, tickers, *, macro_report=None, **kwargs):
            return {}, {}, {"AAA": _bars()}  # macro failed: report left empty

        h = _Harness(monkeypatch, _fetch)
        ctx = h.run()
        assert ctx.macro_raw == {}
        from pipeline.advisory_inputs import MACRO_SNAPSHOT_KEYS
        assert ctx.context_extras["macro_raw_fabricated_keys"] == MACRO_SNAPSHOT_KEYS
        assert "macro_raw_as_of" not in ctx.context_extras

    def test_mock_fallback_branch_reports_the_mock_engines_keys(self, monkeypatch):
        h = _Harness(monkeypatch, _fetch_returning({"AAA": pd.DataFrame()}))
        ctx = h.run()
        assert ctx.context_extras["data_is_synthetic_reason"] == "empty_price_fetch"
        assert type(ctx.market).__name__ == "MockDataEngine"
        mock_keys = macro_fabricated_keys_from_engine(MockDataEngine())
        assert ctx.context_extras["macro_raw_fabricated_keys"] == mock_keys
        assert isinstance(ctx.context_extras["macro_raw_fabricated_keys"], frozenset)


# ── 2. stale bars ─────────────────────────────────────────────────────────────

class TestCollectStaleBars:
    def test_collects_only_marked_dataframes(self):
        tech = {
            "A": _bars(stale="2026-11-12"),
            "B": _bars(),
            "C": "not a frame",
            "D": None,
            "E": _bars(stale="2026-11-10"),
        }
        assert _collect_stale_bars(tech) == {"A": "2026-11-12", "E": "2026-11-10"}

    def test_never_raises_on_bad_input(self):
        assert _collect_stale_bars(None) == {}
        assert _collect_stale_bars(["not", "a", "mapping"]) == {}


class TestStaleBarsCycle:
    def test_some_stale_records_warns_and_skips_the_freshness_stamp(self, monkeypatch):
        tech = {"AAA": _bars(stale="2026-11-12"), "BBB": _bars(), "SPY": _bars(stale="2026-11-10")}
        h = _Harness(monkeypatch, _fetch_returning(tech))
        ctx = h.run()

        summary = ctx.context_extras["data_fetch_stale_bars"]
        assert summary == {"count": 2, "symbols": ["AAA", "SPY"], "oldest_last_bar": "2026-11-10"}
        assert ctx.context_extras["universe_funnel"]["stale_bars"] == summary
        assert h.refreshed == []
        stale_warnings = [w for w in h.warnings() if w.startswith("Stale price bars")]
        assert len(stale_warnings) == 1
        assert "2 of 3" in stale_warnings[0]
        # Mixed fresh/stale is NOT synthetic: durable writes proceed.
        assert synthetic_gate.is_cycle_synthetic(ctx) is False

    def test_all_stale_marks_the_cycle_synthetic(self, monkeypatch):
        tech = {"AAA": _bars(stale="2026-11-12"), "BBB": _bars(stale="2026-11-12")}
        h = _Harness(monkeypatch, _fetch_returning(tech))
        ctx = h.run()

        assert synthetic_gate.is_cycle_synthetic(ctx) is True
        assert synthetic_gate.synthetic_reason(ctx) == synthetic_gate.REASON_ALL_BARS_STALE == "all_bars_stale"
        assert ctx.context_extras["data_fetch_stale_bars"]["count"] == 2
        assert h.refreshed == []

    def test_fresh_cycle_still_stamps_the_marker_and_records_nothing(self, monkeypatch):
        h = _Harness(monkeypatch, _fetch_returning({"AAA": _bars(), "BBB": _bars()}))
        ctx = h.run()
        assert h.refreshed == [True]
        assert "data_fetch_stale_bars" not in ctx.context_extras
        assert "stale_bars" not in ctx.context_extras["universe_funnel"]
        assert not [w for w in h.warnings() if w.startswith("Stale price bars")]
        assert synthetic_gate.is_cycle_synthetic(ctx) is False

    def test_symbol_list_is_sorted_and_capped_at_fifty(self, monkeypatch):
        tech = {f"S{i:03d}": _bars(stale=f"2026-11-{10 + i % 5:02d}") for i in range(60)}
        tech["FRESH"] = _bars()
        h = _Harness(monkeypatch, _fetch_returning(tech))
        ctx = h.run()
        summary = ctx.context_extras["data_fetch_stale_bars"]
        assert summary["count"] == 60
        assert summary["symbols"] == sorted(f"S{i:03d}" for i in range(60))[:50]
        assert len(summary["symbols"]) == 50
        assert summary["oldest_last_bar"] == "2026-11-10"

    def test_already_synthetic_cycle_keeps_its_first_reason(self, monkeypatch):
        # A MockDataEngine cycle is synthetic before any fetch; bars from it
        # carry no stale marker, but even a marked frame must not replace the reason.
        tech = {"AAA": _bars(stale="2026-11-12")}
        h = _Harness(monkeypatch, _fetch_returning(tech))
        ctx = _make_ctx()
        ctx.market = MockDataEngine()
        ctx = h.run(ctx)
        assert synthetic_gate.synthetic_reason(ctx) == synthetic_gate.REASON_MOCK_ENGINE

    def test_all_bars_stale_reason_has_text_and_remedy(self):
        reason = synthetic_gate.REASON_ALL_BARS_STALE
        assert reason in synthetic_gate._REASON_TEXT
        assert reason in synthetic_gate._REMEDY_TEXT
        assert "unrecognised" not in synthetic_gate.describe_reason(reason)
        assert synthetic_gate.SYNTHETIC_PROGRESS_MESSAGE_PREFIX in synthetic_gate.synthetic_progress_message(reason)


# ── 3. honest fundamentals count ──────────────────────────────────────────────

class TestFundRawCount:
    def test_helper_counts_only_non_empty_info(self):
        fund = {
            "A": {"info": {"sector": "Tech"}, "dividends": pd.Series(dtype="float64")},
            "B": {"info": {}},
            "C": {},
            "D": {"info": None},
            "E": "garbage",
            "F": {"info": {"trailingPE": 12.0}},
        }
        assert _count_fund_raw_with_info(fund) == (2, 4)
        assert _count_fund_raw_with_info({}) == (0, 0)
        assert _count_fund_raw_with_info(None) == (0, 0)

    def test_step_records_both_counts_in_the_funnel(self, monkeypatch):
        fund = {"AAA": {"info": {"sector": "Tech"}}, "BBB": {"info": {}}}
        h = _Harness(monkeypatch, _fetch_returning({"AAA": _bars(), "BBB": _bars()}, fund=fund))
        ctx = h.run()
        funnel = ctx.context_extras["universe_funnel"]
        assert funnel["fund_raw_count"] == 1
        assert funnel["fund_raw_empty_info_count"] == 1
        assert funnel["tech_raw_count"] == 2


def test_stale_marker_key_matches_the_bar_store_constant():
    """The pipeline keeps a local copy of the attr key (production_steps imports
    the bar store lazily); it must stay equal to the producer's constant."""
    from data.historical_store import STALE_BARS_ATTR
    from pipeline import production_steps

    assert production_steps._STALE_BAR_ATTR == STALE_BARS_ATTR


def test_all_stale_alert_says_treated_as_synthetic_not_synthetic_data():
    from pipeline import synthetic_gate as sg

    stale = sg._alert_message(sg.REASON_ALL_BARS_STALE)
    assert stale.startswith("Pipeline cycle treated as synthetic (no current price data):")
    assert "ran on SYNTHETIC data" not in stale
    other = next(r for r in sg._REASON_TEXT if r != sg.REASON_ALL_BARS_STALE) if hasattr(sg, "_REASON_TEXT") else None
    if other is not None:
        assert sg._alert_message(other).startswith("Pipeline cycle ran on SYNTHETIC data:")
