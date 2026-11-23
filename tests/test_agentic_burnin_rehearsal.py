"""Tests for the agentic burn-in rehearsal mode.

Plan: .claude/agentic_burnin_rehearsal_implementation_plan.md (operator, 2026-11-23).
In review mode only, when every queued intent was blocked by the daemon's
``hmm_regime`` risk-gate check and nothing else, the four-agent chain runs
anyway as a rehearsal: the preflight waives that block (keeping ``passed``
False), the Scout/Analyst cover the ``rehearsal_selected`` intents, the Trader
only previews, and the day counts toward the burn-in with a disclosure.

Fully offline: market hours, the kill switch and the regime read are patched.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from execution import agentic_cycle as ac
from execution import agentic_preflight as ap
from execution import agentic_research as ar_research
from execution import agentic_review as arv
from execution import agentic_order_guard as guard
from tests.test_agentic_order_guard import (
    PLACE, assemble_account_input, buy_input, decide, env)
from tests.test_agentic_preflight import (
    NO_OPEN_ORDERS, _cli_args, _iso, cli_env, portfolio, positions, quotes, quotes_at)

_ = cli_env  # re-exported fixture

# 10:10 ET on a Tuesday: inside regular hours.
NOW = datetime(2026, 11, 10, 15, 10, tzinfo=timezone.utc)
GEN = "2026-11-10T15:00:00+00:00"
RUN_ID = "20261110T150000Z"
HMM = "hmm_regime: HMM risk-off 1.000 > 0.80"


def blocked_intent(symbol, *, side="buy", reasons=(HMM,), notional=200.0, coid=None, conviction=0.9,
                   qty=None, ctx=None):
    d = {"client_order_id": coid or f"c-{symbol}-{side}", "symbol": symbol, "side": side,
         "conviction": conviction, "target_notional": notional, "qty": qty, "order_type": "market",
         "allow_place": False, "gate_allowed": False, "gate_reasons": list(reasons)}
    if ctx is not None:
        d["context"] = ctx
    return d


def rq(*intents, mode="review", gen=GEN):
    return {"mode": mode, "generated_at": gen, "kill_switch_active": False,
            "intents": list(intents) or [blocked_intent("T"), blocked_intent("F")]}


def run_gate(q=None, **kw):
    args = dict(now=NOW, settings_mode="review", kill_switch_active=False, market_open=True,
                rehearsals_today={"completed": 0, "started": 0})
    args.update(kw)
    return ac.gate(rq() if q is None else q, **args)


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------

class TestGate:
    def test_rehearses_when_hmm_regime_is_the_only_block_in_review(self):
        g = run_gate()
        assert g.run and g.reason is None and g.rehearsal is True
        assert g.mode == "review" and g.run_id == RUN_ID and g.n_actionable == 2
        assert g.gate_blocked_checks == {"hmm_regime": 2}
        assert g.to_dict()["rehearsal"] is True

    def test_notional_cap_unset_alongside_hmm_still_rehearses(self):
        q = rq(blocked_intent("T", reasons=(HMM, "notional_cap_unset")))
        assert run_gate(q).rehearsal is True

    def test_live_settings_never_rehearse(self):
        g = run_gate(settings_mode="live")
        assert not g.run and g.reason == ac.SKIP_ALL_GATE_BLOCKED and g.rehearsal is False

    def test_live_queue_with_review_settings_never_rehearses(self):
        g = run_gate(rq(mode="live"))
        assert not g.run and g.reason == ac.SKIP_ALL_GATE_BLOCKED and not g.rehearsal

    def test_mixed_block_skips(self):
        q = rq(blocked_intent("T"), blocked_intent("F", reasons=(HMM, "stress: shock window")))
        g = run_gate(q)
        assert not g.run and g.reason == ac.SKIP_ALL_GATE_BLOCKED
        assert g.gate_blocked_checks == {"hmm_regime": 2, "stress": 1}

    def test_other_check_alone_skips(self):
        g = run_gate(rq(blocked_intent("T", reasons=("macro_kill_switch: on",))))
        assert not g.run and g.reason == ac.SKIP_ALL_GATE_BLOCKED

    def test_blocked_intent_without_a_reason_skips(self):
        g = run_gate(rq(blocked_intent("T"), blocked_intent("F", reasons=())))
        assert not g.run and g.reason == ac.SKIP_ALL_GATE_BLOCKED

    def test_empty_queue_skips(self):
        q = rq()
        q["intents"] = []
        assert run_gate(q).reason == ac.SKIP_NO_ACTIONABLE

    def test_some_intent_gate_allowed_runs_normally(self):
        allowed = dict(blocked_intent("X"), gate_allowed=True, gate_reasons=[])
        g = run_gate(rq(blocked_intent("T"), allowed))
        assert g.run and g.rehearsal is False and g.n_actionable == 1

    def test_done_today_skips(self):
        g = run_gate(rehearsals_today={"completed": 1, "started": 1})
        assert not g.run and g.reason == ac.SKIP_REHEARSAL_DONE_TODAY == "rehearsal_done_today"

    def test_attempts_exhausted_skips(self):
        g = run_gate(rehearsals_today={"completed": 0, "started": 2})
        assert not g.run and g.reason == ac.SKIP_REHEARSAL_ATTEMPTS_EXHAUSTED == "rehearsal_attempts_exhausted"

    def test_one_failed_start_still_allows_a_retry(self):
        assert run_gate(rehearsals_today={"completed": 0, "started": 1}).run

    def test_unreadable_rehearsal_count_skips(self):
        g = run_gate(rehearsals_today=None)
        assert not g.run and g.reason == ac.SKIP_ALL_GATE_BLOCKED and not g.rehearsal

    def test_this_queues_own_cycle_is_already_handled_first(self):
        g = run_gate(existing_cycle={"status": "completed"},
                     rehearsals_today={"completed": 1, "started": 1})
        assert g.reason == ac.SKIP_ALREADY_HANDLED and g.rehearsal is True

    def test_later_checks_still_apply(self):
        assert run_gate(running_run_id="20261110T140000Z").reason == ac.SKIP_IN_PROGRESS
        assert run_gate(dryrun_active={"dryrun_id": "d1"}).reason == ac.SKIP_DRYRUN_ACTIVE
        assert run_gate(handled={("T", "buy"), ("F", "buy")}).reason == ac.SKIP_ALL_INTENTS_HANDLED

    def test_waivable_set_is_one_source(self):
        assert ac.REHEARSAL_WAIVABLE_GATE_CHECKS is ap.REHEARSAL_WAIVABLE_GATE_CHECKS
        assert ap.REHEARSAL_WAIVABLE_GATE_CHECKS == frozenset({"hmm_regime"})
        assert ac.NON_RISK_GATE_REASONS is ap.NON_RISK_GATE_REASONS


def _cycle_json(out: Path, run_id: str, *, rehearsal=True, status="completed", started=None):
    d = out / "agentic" / run_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "cycle.json").write_text(json.dumps({
        "run_id": run_id, "mode": "review", "rehearsal": rehearsal, "status": status,
        "started_at": started or ac._iso(ac._run_id_time(run_id))}))


class TestRehearsalsToday:
    def test_counts_todays_rehearsals_only(self, tmp_path):
        _cycle_json(tmp_path, "20261110T140000Z", status="failed")
        _cycle_json(tmp_path, "20261110T150000Z", status="completed")
        _cycle_json(tmp_path, "20261110T130000Z", rehearsal=False, status="completed")
        _cycle_json(tmp_path, "20261109T150000Z", status="completed")    # yesterday
        assert ac.rehearsals_today(tmp_path, now=NOW) == {"completed": 1, "started": 2}

    def test_no_agentic_folder_is_zero(self, tmp_path):
        assert ac.rehearsals_today(tmp_path, now=NOW) == {"completed": 0, "started": 0}

    def test_unreadable_todays_cycle_is_unknown(self, tmp_path):
        d = tmp_path / "agentic" / "20261110T140000Z"
        d.mkdir(parents=True)
        (d / "cycle.json").write_text("{not json")
        assert ac.rehearsals_today(tmp_path, now=NOW) is None

    def test_evaluate_gate_passes_the_count(self, tmp_path, monkeypatch):
        from settings import settings
        import execution.kill_switch as ks
        monkeypatch.setattr(settings, "ROBINHOOD_EXECUTION_MODE", "review", raising=False)
        monkeypatch.setattr(ks, "KILL_SWITCH_FILE", tmp_path / "KILL_SWITCH", raising=False)
        monkeypatch.setattr("shared.market_hours.is_us_market_open_now", lambda now=None: True)
        (tmp_path / "execution_queue.json").write_text(json.dumps(rq()))
        g = ac.evaluate_gate(tmp_path, now=NOW)
        assert g.run and g.rehearsal, g
        _cycle_json(tmp_path, "20261110T140000Z", status="completed")
        g = ac.evaluate_gate(tmp_path, now=NOW)
        assert not g.run and g.reason == ac.SKIP_REHEARSAL_DONE_TODAY


# ---------------------------------------------------------------------------
# The preflight
# ---------------------------------------------------------------------------

P_NOW = datetime(2026, 11, 3, 15, 0, tzinfo=timezone.utc)
P_GEN = (P_NOW - timedelta(minutes=5)).isoformat()
RISK_OFF = ap.RegimeNow(0.0, "NEUTRAL", as_of="2026-11-03T14:58:00+00:00", source="test",
                        data_as_of="2026-11-03")


def p_run(q, *, rehearsal=True, regime=True, **kw):
    kw.setdefault("kill_switch_active", False)
    kw.setdefault("max_notional", 500.0)
    kw.setdefault("max_position_weight", 1.0)
    kw.setdefault("max_portfolio_gross", 2.0)
    if regime:
        kw.setdefault("regime_now", RISK_OFF)
        kw.setdefault("hmm_risk_off_block_threshold", 0.8)
        kw.setdefault("hmm_flip_threshold", 0.3)
    acct = kw.pop("acct", None) or ap.AccountState.from_mcp(portfolio(), positions())
    qts = ap.quotes_from_mcp(quotes(AAPL=100.0, MSFT=50.0, F=12.34))
    return ap.preflight(q, acct, qts, now=P_NOW, rehearsal=rehearsal, **kw)


def p_queue(*intents, mode="review"):
    return {"mode": mode, "generated_at": P_GEN, "kill_switch_active": False, "intents": list(intents)}


class TestPreflight:
    @pytest.fixture(autouse=True)
    def _pin_hmm_regime_gate_block_mode(self, monkeypatch):
        # Rehearsal waives the REGIME_RISK_OFF veto, which exists only in
        # HMM_REGIME_GATE_MODE=block (size_down drops it; 2026-11-23).
        from settings import settings
        monkeypatch.setattr(settings, "HMM_REGIME_GATE_MODE", "block", raising=False)

    def test_rehearsal_selected_never_passed_with_real_sizes(self):
        r = p_run(p_queue(blocked_intent("AAPL", ctx={"regime": "RISK ON"})))
        (v,) = r.verdicts
        assert v.passed is False and v.placeable is False and v.rehearsal_selected is True
        assert v.reasons == []
        assert ap.GATE_BLOCKED in v.rehearsal_waived and ap.REGIME_RISK_OFF in v.rehearsal_waived
        assert v.qty == 2.0 and v.est_notional == 200.0      # floor(200 / 100), the real size
        d = r.to_dict()
        assert d["rehearsal"] is True and d["n_passed"] == 0 and d["n_rehearsal_selected"] == 1
        assert d["verdicts"][0]["rehearsal_selected"] is True

    def test_other_veto_still_blocks(self):
        r = p_run(p_queue(blocked_intent("AAPL", notional=400.0)), max_notional=300.0)
        (v,) = r.verdicts
        assert ap.OVER_NOTIONAL_CAP in v.reasons
        assert v.rehearsal_selected is False and v.passed is False

    def test_run_blocker_blocks_selection(self):
        (v,) = p_run(p_queue(blocked_intent("AAPL")), kill_switch_active=True).verdicts
        assert v.rehearsal_selected is False and v.passed is False

    def test_non_waivable_gate_block_is_a_veto(self):
        (v,) = p_run(p_queue(blocked_intent("AAPL", reasons=(HMM, "stress: x")))).verdicts
        assert ap.GATE_BLOCKED in v.reasons and ap.REGIME_RISK_OFF in v.reasons
        assert v.rehearsal_waived == [] and v.rehearsal_selected is False

    def test_live_mode_ignores_rehearsal(self):
        r = p_run(p_queue(blocked_intent("AAPL"), mode="live"))
        (v,) = r.verdicts
        assert r.rehearsal is False and ap.GATE_BLOCKED in v.reasons
        assert v.rehearsal_waived == [] and v.rehearsal_selected is False
        assert "rehearsal" not in r.to_dict() and "rehearsal_selected" not in r.to_dict()["verdicts"][0]

    def test_not_a_rehearsal_keeps_the_old_shape(self):
        r = p_run(p_queue(blocked_intent("AAPL")), rehearsal=False)
        d = r.to_dict()
        assert "rehearsal" not in d and "n_rehearsal_selected" not in d
        assert {"rehearsal_waived", "rehearsal_selected"}.isdisjoint(d["verdicts"][0])
        assert ap.GATE_BLOCKED in r.verdicts[0].reasons

    def test_sizing_covers_rehearsal_intents_cumulatively(self):
        acct = ap.AccountState.from_mcp(portfolio(total="1000", bp="300"), positions())
        r = p_run(p_queue(blocked_intent("AAPL", notional=200.0, conviction=0.9),
                          blocked_intent("MSFT", notional=200.0, conviction=0.5)), acct=acct)
        by = {v.symbol: v for v in r.verdicts}
        assert by["AAPL"].rehearsal_selected is True
        assert ap.BUYING_POWER_EXHAUSTED in by["MSFT"].reasons and not by["MSFT"].rehearsal_selected

    def test_covered_verdicts(self):
        normal = {"verdicts": [{"client_order_id": "a", "passed": True},
                               {"client_order_id": "b", "passed": False, "rehearsal_selected": True}]}
        assert [v["client_order_id"] for v in ap.covered_verdicts(normal)] == ["a"]
        reh = dict(normal, rehearsal=True)
        assert [v["client_order_id"] for v in ap.covered_verdicts(reh)] == ["b"]
        assert ap.covered_verdicts(None) == [] and ap.covered_verdicts({"verdicts": "x"}) == []


class TestPreflightCli:
    def _setup(self, tmp_path, cycle):
        now = datetime.now(timezone.utc)
        gen = (now - timedelta(minutes=2)).isoformat()
        run_dir = tmp_path / "agentic" / "RUN"
        run_dir.mkdir(parents=True)
        q = {"mode": "review", "generated_at": gen, "kill_switch_active": False,
             "intents": [blocked_intent("F", notional=100.0, ctx={"decision_price": 12.34})],
             "symbol_sectors": {"F": "Consumer Cyclical"}}
        qpath = run_dir / "execution_queue.json"
        qpath.write_text(json.dumps(q))
        if cycle is not None:
            if cycle == "garbage":
                (run_dir / "cycle.json").write_text("{nope")
            else:
                (run_dir / "cycle.json").write_text(json.dumps(
                    {"mode": "review", "queue_generated_at": gen, **cycle}))
        files = {"portfolio": portfolio(total="250", bp="250"), "positions": positions(),
                 "quotes": quotes_at(_iso(now - timedelta(minutes=1)), F=12.34),
                 "approvals": {"data": {"approvals": []}}, "open-orders": NO_OPEN_ORDERS}
        return _cli_args(tmp_path, files, extra=["--queue", str(qpath), "--no-write"])

    @pytest.mark.parametrize("cycle,expect", [
        ({"rehearsal": True}, True),
        ({"rehearsal": False}, False),
        (None, False),
        ("garbage", False),
        ({"rehearsal": True, "mode": "live"}, False),
        ({"rehearsal": True, "queue_generated_at": "2026-01-01T00:00:00+00:00"}, False),
        ({"rehearsal": "true"}, False),
    ])
    def test_reads_cycle_json(self, cli_env, capsys, cycle, expect):
        args = self._setup(cli_env, cycle)
        assert ap.main(args) == 0
        out = json.loads(capsys.readouterr().out)
        (v,) = out["verdicts"]
        assert out["n_passed"] == 0 and v["passed"] is False and v["placeable"] is False
        if expect:
            assert out["rehearsal"] is True and v["rehearsal_selected"] is True
            assert v["rehearsal_waived"] == [ap.GATE_BLOCKED] and v["qty"] == 8.0
        else:
            assert "rehearsal" not in out and ap.GATE_BLOCKED in v["reasons"]


# ---------------------------------------------------------------------------
# preflight_passed / finish --nothing-passed / research coverage / summary
# ---------------------------------------------------------------------------

def _start(out: Path, *, rehearsal: bool, q=None):
    q = q or rq()
    raw = json.dumps(q).encode("utf-8")
    out.mkdir(parents=True, exist_ok=True)
    (out / "execution_queue.json").write_bytes(raw)
    g = ac.GateResult(True, None, run_id=RUN_ID, mode="review", n_actionable=2, rehearsal=rehearsal)
    state = ac.start_cycle(g, q, now=NOW, output_dir=out, raw=raw)
    ac.record_stage(RUN_ID, "risk", "started", output_dir=out)
    ac.record_stage(RUN_ID, "risk", "completed", output_dir=out)
    return state


def _pf(out: Path, verdicts, *, rehearsal: bool):
    doc = {"queue_generated_at": GEN, "run_blockers": [], "verdicts": verdicts}
    if rehearsal:
        doc["rehearsal"] = True
    (out / "agentic" / RUN_ID / "preflight.json").write_text(json.dumps(doc))


SELECTED = {"client_order_id": "c-T-buy", "symbol": "T", "side": "buy", "passed": False,
            "placeable": False, "rehearsal_selected": True, "rehearsal_waived": ["gate_blocked"],
            "qty": 4.0, "limit_price": None, "reasons": []}
VETOED = {"client_order_id": "c-F-buy", "symbol": "F", "side": "buy", "passed": False,
          "placeable": False, "rehearsal_selected": False, "rehearsal_waived": ["gate_blocked"],
          "qty": 2.0, "reasons": ["spread_too_wide"]}


class TestCycleConsumers:
    def test_start_cycle_records_rehearsal(self, tmp_path):
        assert _start(tmp_path, rehearsal=True)["rehearsal"] is True
        assert ac.read_cycle(RUN_ID, tmp_path)["rehearsal"] is True

    def test_start_cycle_normal_is_false(self, tmp_path):
        assert _start(tmp_path, rehearsal=False)["rehearsal"] is False

    def test_preflight_passed_covers_rehearsal_selected(self, tmp_path):
        _start(tmp_path, rehearsal=True)
        _pf(tmp_path, [SELECTED, VETOED], rehearsal=True)
        facts = ac.preflight_passed(RUN_ID, tmp_path)
        assert facts == {"n_passed": 1, "passed_client_order_ids": ["c-T-buy"], "symbols": ["T"],
                         "run_blockers": [], "rehearsal": True}
        with pytest.raises(ValueError, match="passed 1 intent"):
            ac.finish_cycle(RUN_ID, output_dir=tmp_path, nothing_passed=True)

    def test_rehearsal_with_nothing_selected_finishes_nothing_passed(self, tmp_path):
        _start(tmp_path, rehearsal=True)
        _pf(tmp_path, [VETOED], rehearsal=True)
        state = ac.finish_cycle(RUN_ID, output_dir=tmp_path, nothing_passed=True)
        assert state["status"] == "completed" and state["rehearsal"] is True
        log = (tmp_path / "agentic" / ac.CYCLE_LOG_FILENAME).read_text().splitlines()
        assert json.loads(log[-1])["rehearsal"] is True

    def test_normal_run_ignores_rehearsal_selected(self, tmp_path):
        _start(tmp_path, rehearsal=False)
        _pf(tmp_path, [SELECTED, VETOED], rehearsal=False)
        facts = ac.preflight_passed(RUN_ID, tmp_path)
        assert facts["n_passed"] == 0 and "rehearsal" not in facts

    def test_cycle_and_preflight_disagree_covers_nothing(self, tmp_path):
        _start(tmp_path, rehearsal=True)
        _pf(tmp_path, [SELECTED], rehearsal=False)
        assert ac.preflight_passed(RUN_ID, tmp_path)["n_passed"] == 0

    def test_research_required_coverage_uses_selected(self):
        q = rq(blocked_intent("T", coid="c-T-buy"), blocked_intent("F", coid="c-F-buy"))
        pf = {"queue_generated_at": GEN, "rehearsal": True, "verdicts": [SELECTED, VETOED]}
        assert ar_research.required_coverage(q, pf) == (["c-T-buy"], {"T"})
        pf_normal = {"queue_generated_at": GEN, "verdicts": [SELECTED, VETOED]}
        assert ar_research.required_coverage(q, pf_normal) == ([], set())

    def test_summary_title_and_lines(self):
        pf = {"queue_generated_at": GEN, "rehearsal": True, "run_blockers": [],
              "verdicts": [SELECTED, VETOED]}
        title, body = ac.build_summary(mode="review", preflight=pf, placed_records=[],
                                       valid_theses={}, rehearsal=True)
        assert title == "Rehearsal: 1 previewed (blocked by the regime gate), 1 vetoed"
        assert "Previewed (rehearsal, not placed) BUY 4 T" in body
        assert "Vetoed: F BUY (spread_too_wide)" in body
        assert "Would send" not in body

    def test_summary_rehearsal_ignored_in_live(self):
        pf = {"queue_generated_at": GEN, "rehearsal": True, "verdicts": [SELECTED]}
        title, _ = ac.build_summary(mode="live", preflight=pf, placed_records=[], valid_theses={},
                                    rehearsal=True)
        assert title == "Agentic cycle: no orders sent"


# ---------------------------------------------------------------------------
# The order guard: a rehearsal verdict can never be placed
# ---------------------------------------------------------------------------

GUARD_COID = "c-T-buy-1"


def real_rehearsal_preflight(coid=GUARD_COID, symbol="T"):
    """A rehearsal preflight.json produced by the real ``preflight()`` (review
    queue for ``GEN``, the hmm_regime-only block, a risk-off regime reading),
    so these tests break if a rehearsal verdict ever comes out ``passed``."""
    q = {"mode": "review", "generated_at": GEN, "kill_switch_active": False,
         "intents": [blocked_intent(symbol, coid=coid, notional=100.0)]}
    acct = ap.AccountState.from_mcp(portfolio(), positions())
    qts = ap.quotes_from_mcp(quotes(**{symbol: 25.0}))
    regime = ap.RegimeNow(0.0, "NEUTRAL", as_of=GEN, source="test", data_as_of="2026-11-10")
    report = ap.preflight(q, acct, qts, now=NOW, kill_switch_active=False, max_notional=500.0,
                          max_position_weight=1.0, max_portfolio_gross=2.0, regime_now=regime,
                          hmm_risk_off_block_threshold=0.8, hmm_flip_threshold=0.3, rehearsal=True)
    doc = json.loads(json.dumps(report.to_dict()))
    (v,) = doc["verdicts"]
    assert v["rehearsal_selected"] is True and v["qty"] == 4.0, v
    return doc


class TestOrderGuard:
    def _cycle(self, out: Path, *, mode: str):
        """A running cycle with a real rehearsal preflight. ``mode="live"`` is an
        artificial cycle state (a real rehearsal is always review) used to show
        the verdict check alone denies the order."""
        q = {"mode": mode, "generated_at": GEN, "kill_switch_active": False, "intents": [
            blocked_intent("T", coid=GUARD_COID, notional=100.0)]}
        raw = json.dumps(q).encode("utf-8")
        out.mkdir(parents=True, exist_ok=True)
        (out / "execution_queue.json").write_bytes(raw)
        g = ac.GateResult(True, None, run_id=RUN_ID, mode=mode, n_actionable=1, rehearsal=True)
        ac.start_cycle(g, q, now=NOW, output_dir=out, raw=raw)
        assemble_account_input(out, "AGENTIC1")
        (out / "agentic" / RUN_ID / "preflight.json").write_text(json.dumps(real_rehearsal_preflight()))

    def _order(self):
        return buy_input(type="market", limit_price=None, quantity="4")

    def test_review_rehearsal_denied(self, tmp_path):
        self._cycle(tmp_path, mode="review")
        with env(mode="review"):
            allow, reason = decide(PLACE, self._order(), tmp_path)
        assert not allow and reason.split(":", 1)[0] == guard.DENY_CYCLE_MODE

    def test_rehearsal_verdict_is_not_a_passed_verdict(self, tmp_path):
        self._cycle(tmp_path, mode="live")
        with env(mode="live"):
            allow, reason = decide(PLACE, self._order(), tmp_path)
        assert not allow and reason.split(":", 1)[0] == guard.DENY_NO_VERDICT

    def test_real_preflight_rehearsal_verdict_is_never_passed(self):
        r = p_run(p_queue(blocked_intent("AAPL"), blocked_intent("MSFT")))
        assert all(v.rehearsal_selected for v in r.verdicts)
        assert not any(v.passed or v.placeable for v in r.verdicts)


# ---------------------------------------------------------------------------
# The review
# ---------------------------------------------------------------------------

class TestReview:
    def _cycles(self):
        return [
            {"run_id": "20261110T150000Z", "status": "completed", "mode": "review", "rehearsal": True},
            {"run_id": "20261111T150000Z", "status": "completed", "mode": "review"},
            {"run_id": "20261112T150000Z", "status": "completed", "mode": "review", "rehearsal": True},
            {"run_id": "20261112T160000Z", "status": "completed", "mode": "review"},
            {"run_id": "20261113T150000Z", "status": "failed", "mode": "review", "rehearsal": True},
        ]

    def test_rehearsal_days_count_and_are_disclosed(self):
        pfs = {"20261110T150000Z": {"rehearsal": True, "verdicts": [SELECTED, VETOED]}}
        h = arv.cycle_health(self._cycles(), pfs, {})
        assert h["review_days"] == ["2026-11-10", "2026-11-11", "2026-11-12"]
        assert h["rehearsal_days"] == ["2026-11-10"]           # 11-12 also had a plain review
        assert h["n_would_pass"] == 0 and h["n_rehearsed"] == 1
        assert "gate_blocked" not in h["vetoes"]                # waived, not a veto
        b = arv.burnin_status(invariants={k: [] for k in arv.INVARIANTS}, health=h,
                              cycles=self._cycles(), reconciliation={"ok": True}, max_notional=100.0)
        assert b["review_days"] == 3 and b["rehearsal_days"] == 1
        assert b["disclosures"] and "1 of 3 review day(s) were rehearsals" in b["disclosures"][0]
        assert not any("rehearsal" in u for u in b["unmet"])   # a disclosure, not a blocker
        title, body, _ = arv.build_push({"burnin": b, "health": h})
        assert title.startswith("Burn-in day 3/10 (1 rehearsal): ")
        assert "Rehearsal orders previewed (never placed): 1." in body
        assert "were rehearsals" in body

    def test_no_rehearsal_no_disclosure(self):
        cycles = [{"run_id": "20261111T150000Z", "status": "completed", "mode": "review"}]
        h = arv.cycle_health(cycles, {}, {})
        b = arv.burnin_status(invariants={}, health=h, cycles=cycles, reconciliation={"ok": True},
                              max_notional=100.0)
        assert h["rehearsal_days"] == [] and b["disclosures"] == [] and b["rehearsal_days"] == 0
        assert "rehearsal" not in arv.build_push({"burnin": b, "health": h})[0]

    def test_placed_rehearsal_order_trips_the_invariants(self):
        placed = [{"run_id": RUN_ID, "symbol": "T", "side": "buy", "qty": 4.0,
                   "client_order_id": GUARD_COID, "ref_id": "r1"}]
        cycles = [{"run_id": RUN_ID, "status": "completed", "mode": "review", "rehearsal": True}]
        pfs = {RUN_ID: real_rehearsal_preflight()}
        inv = arv.check_invariants(orders=[], placed=placed, cycles=cycles, preflights=pfs)
        assert [x["client_order_id"] for x in inv["placed_vetoed_or_oversized"]] == [GUARD_COID]
        assert inv["placed_in_review_cycle"]

    def test_real_rehearsal_preflight_counts_as_rehearsed_not_would_pass(self):
        cycles = [{"run_id": RUN_ID, "status": "completed", "mode": "review", "rehearsal": True}]
        h = arv.cycle_health(cycles, {RUN_ID: real_rehearsal_preflight()}, {})
        assert h["n_would_pass"] == 0 and h["n_rehearsed"] == 1
