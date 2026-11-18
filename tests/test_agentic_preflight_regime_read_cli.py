"""The agentic preflight CLI's live regime read: run as ``python -m``, clock order, skip.

Regressions for three bugs in ``execution/agentic_preflight.py::main`` /
``_live_regime_now`` (all with AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED=true):

* Under ``python -m execution.agentic_preflight`` (how the rh-risk-manager runs
  it) this file is ``__main__``, while ``regime_explainer.live_regime_now``
  builds its reading with ``from execution.agentic_preflight import RegimeNow``
  -- a second copy of the module, so a different class. The old
  ``isinstance(value, RegimeNow)`` rejected every valid reading and every BUY
  was vetoed ``regime_unavailable``.
* ``now`` was taken BEFORE the regime read (which can take up to
  DATA_FETCH_TASK_TIMEOUT_SECONDS), so quote / input / queue ages were measured
  against a stale clock.
* With no BUY in the queue the read could not change any verdict but still ran.

Fully offline: the live read is always stubbed.
"""

from __future__ import annotations

import json
import runpy
import sys
import warnings
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Optional

import pytest

from execution import agentic_preflight as ap
from tests.test_agentic_preflight import cli_env, intent, queue  # noqa: F401 -- fixture
from tests.test_agentic_preflight_regime_check import _cli_setup, ctx, today_bar

_ = cli_env


@pytest.fixture
def regime_on(monkeypatch):
    from settings import settings
    monkeypatch.setattr(settings, "AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED", True, raising=False)
    monkeypatch.setattr(settings, "HMM_RISK_OFF_BLOCK_THRESHOLD", 0.8, raising=False)
    monkeypatch.setattr(settings, "HMM_RISK_ON_DOWNGRADE_THRESHOLD", 0.3, raising=False)
    return settings


class TestRunAsMainModule:
    def test_python_dash_m_accepts_the_canonical_modules_reading(self, cli_env, regime_on,
                                                                  monkeypatch, capsys):
        """Run the module exactly as ``python -m`` does (``runpy`` as ``__main__``)
        with the real ``regime_explainer.live_regime_now`` replaced by one that
        returns ``execution.agentic_preflight.RegimeNow`` -- the class the real
        explainer imports. A valid risk-on reading must pass, not veto."""
        import execution.regime_explainer as rex
        import shared.market_hours as mh

        seen = {}

        def canonical_reading():
            seen["main_cls"] = getattr(sys.modules["__main__"], "RegimeNow", None)
            return ap.RegimeNow(0.95, "RISK ON", as_of="2026-11-17T15:00:00+00:00",
                                source="canonical-stub", data_as_of=today_bar())

        monkeypatch.setattr(rex, "live_regime_now", canonical_reading)
        # the __main__ copy has its own _market_open_now (cli_env patched the
        # canonical one), so open the market where it actually looks
        monkeypatch.setattr(mh, "is_us_market_open_now", lambda now: True)
        monkeypatch.setattr(sys, "argv", ["agentic_preflight", *_cli_setup(cli_env)])
        with warnings.catch_warnings():
            # runpy warns that the module is already in sys.modules -- that IS the scenario
            warnings.simplefilter("ignore", RuntimeWarning)
            with pytest.raises(SystemExit) as exit_info:
                runpy.run_module("execution.agentic_preflight", run_name="__main__", alter_sys=True)
        assert exit_info.value.code == 0
        # the scenario really had two classes
        assert seen["main_cls"] is not None and seen["main_cls"] is not ap.RegimeNow
        out = json.loads(capsys.readouterr().out)
        (v,) = out["verdicts"]
        assert out["limits"]["regime_check_enabled"] is True
        assert out["limits"]["regime_error"] is None
        assert out["limits"]["regime_source"] == "canonical-stub"
        assert out["limits"]["hmm_risk_on_probability_now"] == 0.95
        assert out["limits"]["market_regime_now"] == "RISK ON"
        # data_as_of survives the __main__ rebuild (a dropped field would veto regime_data_age_unknown)
        assert out["limits"]["regime_data_as_of"] == today_bar()
        assert not any(r.startswith("regime_") for r in v["reasons"]), v["reasons"]
        assert v["passed"] is True, v["reasons"]

    def test_reading_is_rebuilt_as_this_modules_class(self, monkeypatch):
        """A reading from a second copy of the module comes back as this module's
        ``RegimeNow`` with every field intact."""
        import execution.regime_explainer as rex
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            main_copy = runpy.run_module("execution.agentic_preflight",
                                         run_name="agentic_preflight_copy", alter_sys=True)
        other_cls = main_copy["RegimeNow"]
        assert other_cls is not ap.RegimeNow
        # the copy's _regime_now_classes resolves the canonical module -> ap.RegimeNow
        monkeypatch.setattr(rex, "live_regime_now",
                            lambda: ap.RegimeNow(0.42, "NEUTRAL", as_of="t", source="s", error=None,
                                                 data_as_of="2026-11-13"))
        rn = main_copy["_live_regime_now"](timeout_s=5)
        assert type(rn) is other_cls
        assert (rn.hmm_risk_on_probability, rn.market_regime, rn.as_of, rn.source, rn.error,
                rn.data_as_of) == (0.42, "NEUTRAL", "t", "s", None, "2026-11-13")


class TestStillFailsClosedOnWrongType:
    @pytest.mark.parametrize("value", [
        None,
        {"hmm_risk_on_probability": 0.9, "market_regime": "RISK ON"},
        SimpleNamespace(hmm_risk_on_probability=0.9, market_regime="RISK ON",
                        as_of=None, source=None, error=None),
    ])
    def test_non_regime_now_value_is_rejected(self, value, monkeypatch):
        import execution.regime_explainer as rex
        monkeypatch.setattr(rex, "live_regime_now", lambda: value)
        rn = ap._live_regime_now(timeout_s=5)
        assert (rn.hmm_risk_on_probability, rn.market_regime) == (None, None)
        assert rn.error == f"live regime read returned {type(value).__name__}"

    def test_unrelated_class_named_regime_now_is_rejected(self, monkeypatch):
        import execution.regime_explainer as rex

        @dataclass(frozen=True)
        class RegimeNow:   # same name and fields, not the preflight's class
            hmm_risk_on_probability: Optional[float]
            market_regime: Optional[str]
            as_of: Optional[str] = None
            source: Optional[str] = None
            error: Optional[str] = None

        monkeypatch.setattr(rex, "live_regime_now", lambda: RegimeNow(0.99, "RISK ON"))
        rn = ap._live_regime_now(timeout_s=5)
        assert (rn.hmm_risk_on_probability, rn.market_regime) == (None, None)
        assert "returned RegimeNow" in rn.error

    def test_canonical_import_failure_keeps_own_class_only(self, monkeypatch):
        import importlib
        real = importlib.import_module

        def broken(name, *a, **k):
            if name == "execution.agentic_preflight":
                raise ImportError("boom")
            return real(name, *a, **k)
        monkeypatch.setattr(importlib, "import_module", broken)
        assert ap._regime_now_classes() == (ap.RegimeNow,)


class _Clock:
    """A ``datetime`` stand-in whose ``now()`` is the real time plus a settable offset."""

    def __init__(self):
        self.offset = timedelta(0)
        clock = self

        class FakeDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) + clock.offset
        self.cls = FakeDateTime


class TestClockTakenAfterRegimeRead:
    def test_ages_are_measured_after_a_slow_regime_read(self, cli_env, regime_on, monkeypatch, capsys):
        args = _cli_setup(cli_env)          # inputs + quote ~1 min old, queue ~2 min old
        start = datetime.now(timezone.utc)
        clock = _Clock()
        monkeypatch.setattr(ap, "datetime", clock.cls)

        def slow_read():
            clock.offset = timedelta(minutes=20)   # the read "took" 20 minutes
            return ap.RegimeNow(0.97, "RISK ON", source="slow-stub")
        monkeypatch.setattr(ap, "_live_regime_now", slow_read)

        captured = {}
        real_preflight = ap.preflight

        def spy(*a, **kw):
            captured.update(kw)
            return real_preflight(*a, **kw)
        monkeypatch.setattr(ap, "preflight", spy)

        assert ap.main(args) == 0
        now = captured["now"]
        assert now - start >= timedelta(minutes=20)
        assert all(age is not None and age >= 20 * 60 - 5 for age in captured["input_ages_s"].values())
        out = json.loads(capsys.readouterr().out)
        assert datetime.fromisoformat(out["evaluated_at"]) - start >= timedelta(minutes=20)
        # measured on the post-read clock, the inputs and the quote are now stale
        assert ap.INPUTS_STALE in out["run_blockers"]
        (v,) = out["verdicts"]
        assert ap.QUOTE_STALE in v["reasons"]

    def test_fast_read_leaves_fresh_inputs_fresh(self, cli_env, regime_on, monkeypatch, capsys):
        monkeypatch.setattr(ap, "_live_regime_now",
                            lambda: ap.RegimeNow(0.97, "RISK ON", data_as_of=today_bar()))
        assert ap.main(_cli_setup(cli_env)) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["run_blockers"] == []
        assert out["verdicts"][0]["passed"] is True


class TestSkipWhenNoBuy:
    def _sell_only(self, tmp_path):
        args = _cli_setup(tmp_path)
        now = datetime.now(timezone.utc)
        (tmp_path / "execution_queue.json").write_text(json.dumps(queue(
            intent("F", side="sell", qty=1, notional=None, ctx=ctx("RISK ON")),
            generated=now - timedelta(minutes=2), sectors={"F": "Consumer Cyclical"})))
        return args

    def test_sell_only_queue_does_not_read_the_regime(self, cli_env, regime_on, monkeypatch, capsys):
        monkeypatch.setattr(ap, "_live_regime_now", lambda: pytest.fail("no BUY: must not read"))
        assert ap.main(self._sell_only(cli_env)) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["limits"]["regime_check_enabled"] is True
        assert out["limits"]["regime_error"] == ap.REGIME_NOT_READ_NO_BUY
        assert out["limits"]["hmm_risk_on_probability_now"] is None
        (v,) = out["verdicts"]
        assert not any(r.startswith("regime_") for r in v["reasons"])

    def test_buy_present_reads_once(self, cli_env, regime_on, monkeypatch, capsys):
        calls = []
        monkeypatch.setattr(ap, "_live_regime_now",
                            lambda: calls.append(1) or ap.RegimeNow(0.97, "RISK ON"))
        assert ap.main(_cli_setup(cli_env)) == 0
        assert calls == [1]

    @pytest.mark.parametrize("q,expected", [
        ({"intents": [{"side": "sell"}]}, False),
        ({"intents": []}, False),
        ({}, False),
        ({"intents": [{"side": "SELL"}, {"side": "Buy"}]}, True),
        ({"intents": [None, "x", {"side": "buy"}]}, True),
        ({"intents": 5}, True),            # unknown shape -> read (fail closed)
        (None, True),
    ])
    def test_queue_has_buy(self, q, expected):
        assert ap._queue_has_buy(q) is expected
