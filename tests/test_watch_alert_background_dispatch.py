"""Background watch-alert dispatch: cheaper alert model, cache key, off-cycle send.

Covers ``.claude/alert_commentary_offcycle_implementation_plan.md``:

* the alert provider (only) gets ``LLM_COMMENTARY_ALERT_CLAUDE_MODEL``;
* the alert-commentary cache key describes the alert (detail + template + model);
* ``run_watch_engine`` queues alerts instead of waiting on the LLM, the
  dispatcher keeps the original order, bounds concurrency and the batch wait,
  falls back to the template, and flushes at shutdown inside its timeout.

No network: ``alerting.notify`` and the commentary generator are faked, and the
root conftest stops the dispatcher thread after every test.
"""

from __future__ import annotations

import json
import threading
import time
import types
from typing import Any, Dict, List, Optional, Tuple

import pytest

import settings as settings_mod
import watch_engine
from llm import commentary as commentary_mod
from llm import router as router_mod
from llm.cache import make_cache_key
from llm.schemas import AlertCommentary
from pipeline import agentic_queue
from watch_engine import WatchAlert

S = settings_mod.settings


def _alert(i: int, detail: Optional[str] = None) -> WatchAlert:
    return WatchAlert(
        symbol=f"SYM{i}",
        rule_type="action_change",
        priority="default",
        title=f"Alert {i}",
        message=f"template {i}",
        trigger_detail=detail or f"detail {i}",
    )


@pytest.fixture
def pushes(monkeypatch) -> List[Tuple[str, str, str]]:
    captured: List[Tuple[str, str, str]] = []
    lock = threading.Lock()

    def _notify(title, message, priority="default"):
        with lock:
            captured.append((title, message, priority))

    import alerting

    monkeypatch.setattr(alerting, "notify", _notify)
    return captured


@pytest.fixture
def commentary_on(monkeypatch):
    monkeypatch.setattr(S, "LLM_COMMENTARY_ENABLED", True)
    monkeypatch.setattr(S, "LLM_COMMENTARY_ALERT_PROVIDER", "claude")
    monkeypatch.setattr(S, "ANTHROPIC_API_KEY", "test-key", raising=False)
    monkeypatch.setattr(S, "LLM_COMMENTARY_ALERT_BACKGROUND", True)


def _fake_generator(monkeypatch, fn):
    monkeypatch.setattr(commentary_mod, "generate_alert_commentary", fn)


def _body(alert_skeleton) -> AlertCommentary:
    return AlertCommentary(body=f"LLM about {alert_skeleton['symbol']}", urgency_hint="normal")


def _drain():
    assert watch_engine.drain_watch_alerts(10.0), "dispatcher did not drain"


class TestOffTheCycle:
    def test_run_watch_engine_returns_before_the_slow_llm(self, monkeypatch, pushes, commentary_on):
        release = threading.Event()

        def slow(alert_skeleton, context=None, **_kw):
            release.wait(5.0)
            return _body(alert_skeleton)

        _fake_generator(monkeypatch, slow)
        alerts = [_alert(i) for i in range(3)]
        monkeypatch.setattr(watch_engine, "load_watch_rules", lambda f: [])
        monkeypatch.setattr(watch_engine, "load_watch_state", lambda p: None)
        monkeypatch.setattr(watch_engine, "evaluate_watch_rules", lambda r, recs, st: (alerts, None))
        monkeypatch.setattr(watch_engine, "save_watch_state", lambda st, p: None)

        t0 = time.monotonic()
        out = agentic_queue.run_watch_engine(
            [], rules_file=None, state_path=None, dashboard_url=None, owner_token=None
        )
        elapsed = time.monotonic() - t0
        assert out == alerts
        assert elapsed < 2.0
        assert pushes == []  # nothing sent while the LLM is still working
        release.set()
        _drain()
        assert [p[0] for p in pushes] == ["Alert 0", "Alert 1", "Alert 2"]
        assert all("LLM about" in p[1] for p in pushes)

    def test_order_is_kept_when_the_first_commentary_finishes_last(self, monkeypatch, pushes, commentary_on):
        def varying(alert_skeleton, context=None, **_kw):
            time.sleep(0.3 if alert_skeleton["symbol"] == "SYM0" else 0.0)
            return _body(alert_skeleton)

        _fake_generator(monkeypatch, varying)
        watch_engine.submit_watch_alerts([_alert(i) for i in range(4)], dashboard_url=None)
        _drain()
        assert [p[0] for p in pushes] == [f"Alert {i}" for i in range(4)]

    def test_dashboard_link_is_appended_after_commentary(self, monkeypatch, pushes, commentary_on):
        _fake_generator(monkeypatch, lambda alert_skeleton, context=None, **_kw: _body(alert_skeleton))
        watch_engine.submit_watch_alerts([_alert(0)], dashboard_url="http://dash")
        _drain()
        msg = pushes[0][1]
        assert msg.index("template 0") < msg.index("LLM about SYM0") < msg.index("http://dash")


class TestFallbacks:
    def test_slow_provider_past_the_deadline_sends_the_template(self, monkeypatch, pushes, commentary_on, caplog):
        release = threading.Event()

        def stuck(alert_skeleton, context=None, **_kw):
            release.wait(5.0)
            return _body(alert_skeleton)

        _fake_generator(monkeypatch, stuck)
        monkeypatch.setattr(S, "LLM_COMMENTARY_ALERT_BATCH_DEADLINE_SECONDS", 0.2)
        with caplog.at_level("INFO", logger="watch_engine"):
            watch_engine.submit_watch_alerts([_alert(0), _alert(1)], dashboard_url=None)
            _drain()
        release.set()
        assert [p[1] for p in pushes] == ["template 0", "template 1"]
        assert any("2 deadline" in r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize("mode", ["raise", "none"])
    def test_failed_call_sends_the_template(self, monkeypatch, pushes, commentary_on, caplog, mode):
        def bad(alert_skeleton, context=None, **_kw):
            if mode == "raise":
                raise RuntimeError("boom")
            return None

        _fake_generator(monkeypatch, bad)
        with caplog.at_level("INFO", logger="watch_engine"):
            watch_engine.submit_watch_alerts([_alert(0)], dashboard_url=None)
            _drain()
        assert [p[1] for p in pushes] == ["template 0"]
        assert any("1 failed" in r.getMessage() for r in caplog.records)

    def test_summary_line_counts_commentary(self, monkeypatch, pushes, commentary_on, caplog):
        _fake_generator(monkeypatch, lambda alert_skeleton, context=None, **_kw: _body(alert_skeleton))
        with caplog.at_level("INFO", logger="watch_engine"):
            watch_engine.submit_watch_alerts([_alert(0), _alert(1)], dashboard_url=None)
            _drain()
        assert any(
            "Watch alerts sent: 2 (2 with commentary, 0 template-only: 0 deadline, 0 failed)" in r.getMessage()
            for r in caplog.records
        )


class TestConcurrencyBound:
    def test_never_more_than_the_setting_in_flight(self, monkeypatch, pushes, commentary_on):
        monkeypatch.setattr(S, "LLM_COMMENTARY_ALERT_MAX_CONCURRENCY", 2)
        lock = threading.Lock()
        state: Dict[str, int] = {"now": 0, "peak": 0}

        def counted(alert_skeleton, context=None, **_kw):
            with lock:
                state["now"] += 1
                state["peak"] = max(state["peak"], state["now"])
            time.sleep(0.05)
            with lock:
                state["now"] -= 1
            return _body(alert_skeleton)

        _fake_generator(monkeypatch, counted)
        watch_engine.submit_watch_alerts([_alert(i) for i in range(8)], dashboard_url=None)
        _drain()
        assert len(pushes) == 8
        assert state["peak"] == 2


class TestShutdownFlush:
    def test_flush_sends_queued_alerts_as_templates_within_the_timeout(self, monkeypatch, pushes, commentary_on):
        release = threading.Event()

        def stuck(alert_skeleton, context=None, **_kw):
            release.wait(5.0)
            return _body(alert_skeleton)

        _fake_generator(monkeypatch, stuck)
        watch_engine.submit_watch_alerts([_alert(i) for i in range(3)], dashboard_url=None)
        t0 = time.monotonic()
        left = watch_engine.flush_watch_alerts(3.0)
        elapsed = time.monotonic() - t0
        release.set()
        assert left == 0
        assert elapsed < 3.0
        assert [p[1] for p in pushes] == ["template 0", "template 1", "template 2"]

    def test_flush_reports_what_it_could_not_send_and_respects_its_timeout(self, monkeypatch, commentary_on, caplog):
        gate = threading.Event()

        def slow_notify(title, message, priority="default"):
            gate.wait(3.0)

        import alerting

        monkeypatch.setattr(alerting, "notify", slow_notify)
        _fake_generator(monkeypatch, lambda alert_skeleton, context=None, **_kw: None)
        watch_engine.submit_watch_alerts([_alert(0), _alert(1)], dashboard_url=None)
        t0 = time.monotonic()
        with caplog.at_level("WARNING", logger="watch_engine"):
            left = watch_engine.flush_watch_alerts(0.3)
        elapsed = time.monotonic() - t0
        gate.set()
        assert left >= 1
        assert elapsed < 1.5
        assert any("not sent" in r.getMessage() for r in caplog.records)

    def test_flush_with_no_dispatcher_is_a_noop(self):
        assert watch_engine.flush_watch_alerts(0.1) == 0


class TestSwitchesAndGates:
    def test_background_switch_off_is_synchronous(self, monkeypatch, pushes, commentary_on):
        monkeypatch.setattr(S, "LLM_COMMENTARY_ALERT_BACKGROUND", False)
        assert watch_engine.background_alerts_active() is False
        _fake_generator(monkeypatch, lambda alert_skeleton, context=None, **_kw: _body(alert_skeleton))
        alerts = [_alert(0)]
        monkeypatch.setattr(watch_engine, "load_watch_rules", lambda f: [])
        monkeypatch.setattr(watch_engine, "load_watch_state", lambda p: None)
        monkeypatch.setattr(watch_engine, "evaluate_watch_rules", lambda r, recs, st: (alerts, None))
        monkeypatch.setattr(watch_engine, "save_watch_state", lambda st, p: None)
        agentic_queue.run_watch_engine([], rules_file=None, state_path=None, dashboard_url=None)
        assert len(pushes) == 1  # sent before run_watch_engine returned
        assert watch_engine._DISPATCHER is None

    def test_no_llm_configured_runs_synchronously_and_starts_no_thread(self, monkeypatch, pushes):
        monkeypatch.setattr(S, "LLM_COMMENTARY_ENABLED", False)
        assert watch_engine.background_alerts_active() is False
        alerts = [_alert(0), _alert(1)]
        monkeypatch.setattr(watch_engine, "load_watch_rules", lambda f: [])
        monkeypatch.setattr(watch_engine, "load_watch_state", lambda p: None)
        monkeypatch.setattr(watch_engine, "evaluate_watch_rules", lambda r, recs, st: (alerts, None))
        monkeypatch.setattr(watch_engine, "save_watch_state", lambda st, p: None)
        before = {t.name for t in threading.enumerate()}
        agentic_queue.run_watch_engine([], rules_file=None, state_path=None, dashboard_url=None)
        assert [p[1] for p in pushes] == ["template 0", "template 1"]
        assert watch_engine._DISPATCHER is None
        assert "WatchAlertDispatcher" not in {t.name for t in threading.enumerate()} - before

    def test_missing_key_means_not_configured(self, monkeypatch):
        monkeypatch.setattr(S, "LLM_COMMENTARY_ENABLED", True)
        monkeypatch.setattr(S, "LLM_COMMENTARY_ALERT_PROVIDER", "claude")
        monkeypatch.setattr(S, "ANTHROPIC_API_KEY", None, raising=False)
        assert watch_engine.alert_commentary_configured() is False

    def test_synchronous_dispatch_still_appends_commentary(self, monkeypatch, pushes, commentary_on):
        _fake_generator(monkeypatch, lambda alert_skeleton, context=None, **_kw: _body(alert_skeleton))
        watch_engine.dispatch_watch_alerts([_alert(0)], dashboard_url=None)
        assert "LLM about SYM0" in pushes[0][1]


class TestModelRouting:
    def _capture_claude(self, monkeypatch) -> List[Dict[str, Any]]:
        calls: List[Dict[str, Any]] = []

        class _Fake:
            name = "claude"

            def __init__(self, **kw):
                calls.append(kw)

        monkeypatch.setattr(router_mod, "ClaudeProvider", _Fake)
        monkeypatch.setattr(S, "LLM_COMMENTARY_ENABLED", True)
        monkeypatch.setattr(S, "ANTHROPIC_API_KEY", "test-key", raising=False)
        monkeypatch.setattr(S, "LLM_COMMENTARY_ALERT_PROVIDER", "claude")
        monkeypatch.setattr(S, "LLM_COMMENTARY_RATIONALE_PROVIDER", "claude")
        monkeypatch.setattr(S, "LLM_COMMENTARY_ALERT_CLAUDE_MODEL", "alert-model-x")
        return calls

    def test_alert_provider_gets_the_alert_model(self, monkeypatch):
        calls = self._capture_claude(monkeypatch)
        assert router_mod.get_alert_provider() is not None
        assert calls[-1]["model"] == "alert-model-x"

    def test_rationale_provider_gets_no_model_override(self, monkeypatch):
        calls = self._capture_claude(monkeypatch)
        assert router_mod.get_rationale_provider() is not None
        assert "model" not in calls[-1]


class TestCacheKey:
    @pytest.fixture
    def counted(self, monkeypatch, tmp_path):
        monkeypatch.setattr(S, "LLM_COMMENTARY_ENABLED", True)
        monkeypatch.setattr(S, "LLM_COMMENTARY_ALERT_PROVIDER", "claude")
        monkeypatch.setattr(S, "LLM_COMMENTARY_CACHE_PATH", str(tmp_path / "cache.json"))
        keys: List[str] = []
        calls = {"n": 0}

        class _Provider:
            name = "claude"

            def call_structured(self, system, user, schema_model):
                calls["n"] += 1
                return AlertCommentary(body=f"text {calls['n']}", urgency_hint="normal")

        monkeypatch.setattr(commentary_mod, "get_alert_provider", lambda: _Provider())
        real = commentary_mod.make_cache_key

        def spy(**kw):
            k = real(**kw)
            keys.append(k)
            return k

        monkeypatch.setattr(commentary_mod, "make_cache_key", spy)
        return keys, calls

    @staticmethod
    def _skeleton(detail: str) -> Dict[str, Any]:
        return {
            "symbol": "OKTA",
            "rule_type": "action_change",
            "priority": "default",
            "trigger_detail": detail,
            "template": f"OKTA {detail}",
        }

    def test_different_detail_gets_a_different_key_and_its_own_text(self, counted):
        keys, calls = counted
        a = commentary_mod.generate_alert_commentary(self._skeleton("BUY -> HOLD"))
        b = commentary_mod.generate_alert_commentary(self._skeleton("HOLD -> BUY"))
        assert keys[0] != keys[1]
        assert calls["n"] == 2
        assert a is not None and b is not None and a.body != b.body

    def test_same_alert_twice_hits_the_cache(self, counted):
        keys, calls = counted
        a = commentary_mod.generate_alert_commentary(self._skeleton("BUY -> HOLD"))
        b = commentary_mod.generate_alert_commentary(self._skeleton("BUY -> HOLD"))
        assert keys[0] == keys[1]
        assert calls["n"] == 1
        assert a is not None and b is not None and a.body == b.body

    def test_model_change_misses_the_cache(self, counted, monkeypatch):
        keys, _ = counted
        monkeypatch.setattr(S, "LLM_COMMENTARY_ALERT_CLAUDE_MODEL", "model-a")
        commentary_mod.generate_alert_commentary(self._skeleton("BUY -> HOLD"))
        monkeypatch.setattr(S, "LLM_COMMENTARY_ALERT_CLAUDE_MODEL", "model-b")
        commentary_mod.generate_alert_commentary(self._skeleton("BUY -> HOLD"))
        assert keys[0] != keys[1]

    def test_variantless_key_is_the_exact_pre_change_string(self):
        # sha256("claude|X|A|2026-01-01|0|R"), the key format before the variant existed.
        assert make_cache_key(
            provider="claude", schema_name="X", symbol="A", score=0.0, action="R", date_iso="2026-01-01"
        ) == "064dbfd77db4063d792a2597c2fdacb930f811a2ded0f23395808022dff851d3"

    def test_priority_is_part_of_the_variant(self, counted):
        keys, _ = counted
        low = dict(self._skeleton("BUY -> HOLD"), priority="low")
        high = dict(self._skeleton("BUY -> HOLD"), priority="high")
        commentary_mod.generate_alert_commentary(low)
        commentary_mod.generate_alert_commentary(high)
        assert keys[0] != keys[1]

    def test_concurrent_puts_lose_no_entry(self, monkeypatch, tmp_path):
        from llm import cache as cache_mod

        monkeypatch.setattr(S, "LLM_COMMENTARY_CACHE_PATH", str(tmp_path / "c.json"))
        n = 40
        barrier = threading.Barrier(8)

        def put(k):
            barrier.wait(5.0) if k < 8 else None
            cache_mod.cache_put(f"k{k}", {"v": k})

        threads = [threading.Thread(target=put, args=(k,)) for k in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(20.0)
        assert all(cache_mod.cache_get(f"k{k}") == {"v": k} for k in range(n))


class TestGlobalConcurrencyAndLifecycle:
    def test_stragglers_of_a_deadline_batch_count_against_the_next_batch(self, monkeypatch, pushes, commentary_on):
        monkeypatch.setattr(S, "LLM_COMMENTARY_ALERT_MAX_CONCURRENCY", 2)
        monkeypatch.setattr(S, "LLM_COMMENTARY_ALERT_BATCH_DEADLINE_SECONDS", 0.2)
        lock = threading.Lock()
        state: Dict[str, int] = {"now": 0, "peak": 0}
        release = threading.Event()

        def counted(alert_skeleton, context=None, **_kw):
            with lock:
                state["now"] += 1
                state["peak"] = max(state["peak"], state["now"])
            release.wait(0.6)
            with lock:
                state["now"] -= 1
            return _body(alert_skeleton)

        _fake_generator(monkeypatch, counted)
        watch_engine.submit_watch_alerts([_alert(0), _alert(1)], dashboard_url=None)
        watch_engine.submit_watch_alerts([_alert(2), _alert(3)], dashboard_url=None)
        _drain()
        release.set()
        time.sleep(0.8)
        assert state["peak"] <= 2
        assert len(pushes) == 4

    def test_commentary_phase_failure_sends_every_alert_as_template(self, monkeypatch, pushes, commentary_on):
        def boom(self, *a, **k):
            raise RuntimeError("cannot start threads")

        monkeypatch.setattr(watch_engine._AlertDispatcher, "_fetch_all", boom)
        watch_engine.submit_watch_alerts([_alert(0), _alert(1)], dashboard_url=None)
        _drain()
        assert [p[1] for p in pushes] == ["template 0", "template 1"]

    def test_submit_after_flush_sends_templates_synchronously(self, monkeypatch, pushes, commentary_on):
        _fake_generator(monkeypatch, lambda alert_skeleton, context=None, **_kw: _body(alert_skeleton))
        watch_engine.submit_watch_alerts([_alert(0)], dashboard_url=None)
        assert watch_engine.flush_watch_alerts(3.0) == 0
        n_before = len(pushes)
        watch_engine.submit_watch_alerts([_alert(7)], dashboard_url=None)
        assert len(pushes) == n_before + 1  # sent before submit returned
        assert pushes[-1][1] == "template 7"

    def test_stopped_dispatcher_starts_no_new_thread(self, monkeypatch, pushes, commentary_on):
        d = watch_engine._AlertDispatcher()
        d.stop()
        d.submit([_alert(0)], None)
        assert d._thread is None
        assert [p[1] for p in pushes] == ["template 0"]

    def test_summary_is_logged_before_drain_returns(self, monkeypatch, pushes, commentary_on, caplog):
        _fake_generator(monkeypatch, lambda alert_skeleton, context=None, **_kw: _body(alert_skeleton))
        with caplog.at_level("INFO", logger="watch_engine"):
            for _ in range(20):
                caplog.clear()
                watch_engine.submit_watch_alerts([_alert(0)], dashboard_url=None)
                _drain()
                assert any("Watch alerts sent: 1" in r.getMessage() for r in caplog.records)


class TestDispatcherIsolation:
    def test_reset_stops_the_thread_and_clears_the_global(self, monkeypatch, pushes, commentary_on):
        _fake_generator(monkeypatch, lambda alert_skeleton, context=None, **_kw: _body(alert_skeleton))
        watch_engine.submit_watch_alerts([_alert(0)], dashboard_url=None)
        _drain()
        assert watch_engine._DISPATCHER is not None
        watch_engine.reset_watch_alert_dispatcher()
        assert watch_engine._DISPATCHER is None
        assert "WatchAlertDispatcher" not in {t.name for t in threading.enumerate()}


class TestBatchReview28:
    def test_br003_a_batch_resolves_the_alert_provider_once(self, monkeypatch, pushes, commentary_on):
        sentinel = object()
        resolved: List[int] = []
        seen: List[Any] = []

        def fake_get_alert_provider():
            resolved.append(1)
            return sentinel

        def fake_generate(alert_skeleton, context=None, provider=None):
            seen.append(provider)
            return _body(alert_skeleton)

        monkeypatch.setattr(router_mod, "get_alert_provider", fake_get_alert_provider)
        monkeypatch.setattr(commentary_mod, "get_alert_provider", fake_get_alert_provider)
        _fake_generator(monkeypatch, fake_generate)
        watch_engine.submit_watch_alerts([_alert(i) for i in range(5)], dashboard_url=None)
        _drain()
        assert len(pushes) == 5
        assert len(resolved) == 1
        assert seen == [sentinel] * 5

    def test_br003_a_passed_provider_skips_the_per_call_resolution(self, monkeypatch, tmp_path):
        from llm import cache as cache_mod

        monkeypatch.setattr(cache_mod.settings, "LLM_COMMENTARY_CACHE_PATH", str(tmp_path / "c.json"), raising=False)
        monkeypatch.setattr(S, "LLM_COMMENTARY_ENABLED", True)
        monkeypatch.setattr(S, "LLM_COMMENTARY_ALERT_PROVIDER", "claude")

        class _Provider:
            name = "fake"

            def call_structured(self, *, system, user, schema_model):
                return AlertCommentary(body="from the passed provider", urgency_hint="normal")

        def boom():
            raise AssertionError("must not resolve a provider when one is passed")

        monkeypatch.setattr(commentary_mod, "get_alert_provider", boom)
        out = commentary_mod.generate_alert_commentary(
            {"symbol": "ZZZ", "rule_type": "action_change", "trigger_detail": "d", "template": "t"},
            provider=_Provider(),
        )
        assert out is not None and out.body == "from the passed provider"

    def test_br008_a_live_concurrency_change_resizes_the_slots(self, monkeypatch, pushes, commentary_on):
        lock = threading.Lock()
        state: Dict[str, int] = {"now": 0, "peak": 0}

        def counted(alert_skeleton, context=None, **_kw):
            with lock:
                state["now"] += 1
                state["peak"] = max(state["peak"], state["now"])
            time.sleep(0.25)
            with lock:
                state["now"] -= 1
            return _body(alert_skeleton)

        _fake_generator(monkeypatch, counted)
        monkeypatch.setattr(S, "LLM_COMMENTARY_ALERT_MAX_CONCURRENCY", 4)
        watch_engine.submit_watch_alerts([_alert(i) for i in range(8)], dashboard_url=None)
        _drain()
        assert state["peak"] == 4
        state["peak"] = 0
        monkeypatch.setattr(S, "LLM_COMMENTARY_ALERT_MAX_CONCURRENCY", 8)
        watch_engine.submit_watch_alerts([_alert(i) for i in range(8)], dashboard_url=None)
        _drain()
        assert state["peak"] == 8
        assert len(pushes) == 16

    def test_br009_an_alert_finishing_mid_summary_is_counted_once(self, monkeypatch, pushes, commentary_on, caplog):
        class _FlipEvent:
            """False on the first read, True after: a straggler finishing mid-loop."""

            def __init__(self):
                self._n = 0

            def is_set(self):
                self._n += 1
                return self._n > 1

            def set(self):
                pass

        def fake_fetch_all(self, alerts, results, finished, failed):
            finished[0] = _FlipEvent()

        monkeypatch.setattr(watch_engine._AlertDispatcher, "_fetch_all", fake_fetch_all)
        with caplog.at_level("INFO", logger="watch_engine"):
            watch_engine.submit_watch_alerts([_alert(0)], dashboard_url=None)
            _drain()
        assert len(pushes) == 1
        assert any("1 deadline, 0 failed" in r.getMessage() for r in caplog.records)


class _ProcessDied(BaseException):
    """Stands in for the process ending while a push is in flight: it is not an
    ``Exception``, so nothing in the dispatcher swallows it and the thread ends."""


_SYMS = ("AAA", "BBB", "CCC", "DDD")
_RULES_YAML = "rules:\n  - symbol: '*'\n    alert_on: action_change\n    priority: default\n"


def _rec(sym: str, action: str) -> Any:
    return types.SimpleNamespace(
        symbol=sym, action=action, conviction=0.6, suggested_position_pct=0.02, rationale="Because."
    )


@pytest.fixture
def watch_env(tmp_path):
    rules = tmp_path / "watch_rules.yaml"
    rules.write_text(_RULES_YAML, encoding="utf-8")
    return rules, tmp_path / "watch_state.json"


def _cycle(env, action: str, token: Optional[int] = None):
    """One real ``run_watch_engine`` call: real rules, real state file, real evaluation."""
    rules, state = env
    return agentic_queue.run_watch_engine(
        [_rec(s, action) for s in _SYMS],
        rules_file=rules, state_path=state, dashboard_url=None, owner_token=token,
    )


def _capture_pushes(monkeypatch) -> List[Tuple[str, str]]:
    got: List[Tuple[str, str]] = []

    def _notify(title, message, priority="default"):
        got.append((title, message))
        return True

    import alerting

    monkeypatch.setattr(alerting, "notify", _notify)
    return got


class TestBatchReview28Br007:
    """br007: ``watch_state.json`` is saved right after the batch is queued, so an
    alert the process never got to push was gone together with its consumed edge."""

    @pytest.fixture
    def dying_notify(self, monkeypatch):
        """``notify`` that pushes the first alert, then hangs on the second; when
        ``die`` is set the push thread ends (``_ProcessDied``), as a killed process does."""
        sent: List[str] = []
        die = threading.Event()
        reached = threading.Event()

        def _notify(title, message, priority="default"):
            if not sent:
                sent.append(title)
                return True
            reached.set()
            die.wait(10.0)
            raise _ProcessDied()

        import alerting

        monkeypatch.setattr(alerting, "notify", _notify)
        previous = threading.excepthook
        monkeypatch.setattr(
            threading, "excepthook", lambda a: None if a.exc_type is _ProcessDied else previous(a)
        )
        return types.SimpleNamespace(sent=sent, die=die, reached=reached)

    def test_alerts_unsent_when_the_process_dies_are_delivered_after_restart(
        self, monkeypatch, commentary_on, watch_env, dying_notify
    ):
        _fake_generator(monkeypatch, lambda alert_skeleton, context=None, **_kw: _body(alert_skeleton))
        assert _cycle(watch_env, "HOLD") == []  # first run: state only
        alerts = _cycle(watch_env, "BUY")
        assert [a.symbol for a in alerts] == list(_SYMS)
        # The finding's state: the edge is already consumed on disk.
        assert json.loads(watch_env[1].read_text())["AAA"]["action"] == "BUY"

        assert dying_notify.reached.wait(5.0), "the dispatcher never reached its second push"
        assert watch_engine.flush_watch_alerts(0.3) >= 1  # the shutdown flush gives up
        dying_notify.die.set()  # ... and the process ends mid-push
        watch_engine.reset_watch_alert_dispatcher()
        assert dying_notify.sent == [alerts[0].title]

        # Restart: a fresh process, the next cycle sees the same BUY (no new edge).
        restarted = _capture_pushes(monkeypatch)
        assert _cycle(watch_env, "BUY") == []
        assert watch_engine.drain_watch_alerts(10.0)
        assert [t for t, _ in restarted] == [a.title for a in alerts[1:]]  # the 3 unsent, once
        assert all("Delayed" in m for _, m in restarted)
        assert not any("LLM about" in m for _, m in restarted)  # replay is template text

        # Never twice.
        assert _cycle(watch_env, "BUY") == []
        assert watch_engine.drain_watch_alerts(10.0)
        assert len(restarted) == 3

    def test_alerts_never_pushed_before_a_hard_kill_are_delivered_by_the_next_cycle(
        self, monkeypatch, commentary_on, watch_env
    ):
        _fake_generator(monkeypatch, lambda alert_skeleton, context=None, **_kw: _body(alert_skeleton))
        _cycle(watch_env, "HOLD")
        with monkeypatch.context() as m:  # SIGKILL right after the cycle: no push ever happens
            m.setattr(watch_engine._AlertDispatcher, "submit", lambda self, alerts, url, **kw: None)
            alerts = _cycle(watch_env, "BUY")
        assert len(alerts) == 4
        watch_engine.reset_watch_alert_dispatcher()

        restarted = _capture_pushes(monkeypatch)
        assert _cycle(watch_env, "BUY") == []
        assert watch_engine.drain_watch_alerts(10.0)
        assert [t for t, _ in restarted] == [a.title for a in alerts]

    def test_replay_never_duplicates_alerts_still_in_flight(
        self, monkeypatch, commentary_on, watch_env
    ):
        _fake_generator(monkeypatch, lambda alert_skeleton, context=None, **_kw: _body(alert_skeleton))
        gate = threading.Event()
        got: List[str] = []

        def slow_notify(title, message, priority="default"):
            gate.wait(5.0)
            got.append(title)
            return True

        import alerting

        monkeypatch.setattr(alerting, "notify", slow_notify)
        _cycle(watch_env, "HOLD")
        _cycle(watch_env, "BUY")  # 4 alerts queued, the first push is held at the gate
        assert _cycle(watch_env, "BUY") == []  # a second cycle while the batch is in flight
        gate.set()
        assert watch_engine.drain_watch_alerts(10.0)
        assert sorted(got) == sorted(f"InvestYo 🔄 {s}: HOLD → BUY" for s in _SYMS)

    def test_a_cycle_that_lost_ownership_between_check_and_commit_queues_nothing(
        self, monkeypatch, commentary_on, watch_env
    ):
        _fake_generator(monkeypatch, lambda alert_skeleton, context=None, **_kw: _body(alert_skeleton))
        pushes_seen = _capture_pushes(monkeypatch)
        _cycle(watch_env, "HOLD")
        before = watch_env[1].read_text()
        token = agentic_queue.claim_queue_writer()
        agentic_queue.release_queue_writer(token)  # the cycle ended; the token is not current
        # The early check passes (a race), the commit guard then refuses.
        monkeypatch.setattr(agentic_queue, "is_current_queue_writer", lambda t: True)
        assert _cycle(watch_env, "BUY", token=token) is None
        assert watch_engine.drain_watch_alerts(5.0)
        assert pushes_seen == []
        assert watch_env[1].read_text() == before  # edge not consumed either: next cycle re-fires
        restarted = _capture_pushes(monkeypatch)
        assert len(_cycle(watch_env, "BUY")) == 4  # the edge is still there
        assert watch_engine.drain_watch_alerts(10.0)
        assert len(restarted) == 4
