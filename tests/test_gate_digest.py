"""Tests for ``execution/gate_digest.py`` (read-only execution-queue gate digest).

Covers: every risk-gate reason format parses into check / observed /
threshold; an unrecognized reason stays unparsed with no guessed number
(CONSTRAINT #4); the per-check blocked summary; missing / corrupt /
wrong-shape queue and block log fail closed as ``unavailable`` with exit 2
(CONSTRAINT #6); the ``--history`` per-day counts; and that the parsers
track the real f-strings in ``execution/risk_gate.py``.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from execution import gate_digest as gd

NOW = datetime(2026, 11, 16, 18, 0, tzinfo=timezone.utc)


def _intent(symbol, *, side="buy", notional=50.0, allowed=False, place=False, reasons=()):
    return {
        "symbol": symbol, "side": side, "action": side.upper(), "qty": None,
        "target_notional": notional, "gate_allowed": allowed,
        "gate_reasons": list(reasons), "allow_place": place,
    }


def _write_queue(tmp_path: Path, intents, **top) -> Path:
    payload = {"generated_at": "2026-11-16T17:34:02+00:00", "mode": "review",
               "kill_switch_active": False, "max_notional_per_order": 50.0,
               "deferred_account_checks": ["portfolio_heat"],
               "n_intents": len(intents), "intents": intents}
    payload.update(top)
    path = tmp_path / gd.QUEUE_FILENAME
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


# ── reason parsing ──────────────────────────────────────────────────────────


class TestParseReason:
    @pytest.mark.parametrize("reason, check, observed, threshold, comparator", [
        ("hmm_regime: HMM risk-off=1.000 > block threshold 0.80", "hmm_regime", 1.0, 0.8, ">"),
        ("portfolio_heat: portfolio heat 7.25% > limit 6.00% — halting new long exposure",
         "portfolio_heat", 7.25, 6.0, ">"),
        ("max_position_size: AAPL notional $12,500 > max $10,000 (10% of $100,000 equity)",
         "max_position_size", 12500.0, 10000.0, ">"),
        ("max_correlation: AAPL ↔ MSFT: |r|=0.912 > threshold 0.85",
         "max_correlation", 0.912, 0.85, ">"),
        ("daily_loss_limit: intraday P&L -3.10% < limit -2.00% — halting",
         "daily_loss_limit", -3.1, -2.0, "<"),
        ("stress_scenario: VIX=34.2 > 30 — blocking premium-sell orders",
         "stress_scenario", 34.2, 30.0, ">"),
        ("max_order_rate: 12 orders in past 60 s ≥ limit 10", "max_order_rate", 12.0, 10.0, ">="),
    ])
    def test_numeric_reasons(self, reason, check, observed, threshold, comparator):
        p = gd.parse_reason(reason)
        assert p.parsed is True
        assert p.check == check
        assert p.observed == pytest.approx(observed)
        assert p.threshold == pytest.approx(threshold)
        assert p.comparator == comparator
        assert p.raw == reason

    def test_macro_kill_switch_fields_no_invented_threshold(self):
        p = gd.parse_reason(
            "macro_kill_switch: macro kill switch active (regime=RECESSION, vix=31.2, sahm=0.55)")
        assert p.parsed is True
        assert p.fields == {"regime": "RECESSION", "vix": 31.2, "sahm": 0.55}
        assert p.observed is None and p.threshold is None  # composite verdict, no single bar

    def test_macro_kill_switch_without_sahm(self):
        p = gd.parse_reason("macro_kill_switch: macro kill switch active (regime=RISK ON, vix=33.0)")
        assert p.fields == {"regime": "RISK ON", "vix": 33.0}

    def test_market_hours(self):
        p = gd.parse_reason(
            "market_hours: market closed: 18:05 ET is outside RTH (09:30–16:00 ET)")
        assert p.parsed is True
        assert p.fields == {"now_et": "18:05", "session_et": "09:30–16:00 ET"}

    def test_halt_and_validation(self):
        assert gd.parse_reason(
            "kill_switch_halt: SOFT_HALT active: operator — risk-increasing BUY orders blocked"
        ).fields == {"halt_state": "SOFT_HALT"}
        p = gd.parse_reason("minimum_validation: strategy 'advisory' is deployable=False — blocked")
        assert p.fields == {"strategy_id": "advisory", "state": "is deployable=False"}

    def test_stress_fail_closed_has_no_observed_value(self):
        p = gd.parse_reason("stress_scenario: macro data unavailable — blocking premium-sell "
                            "orders (fail closed)")
        assert p.parsed is True
        assert p.observed is None and p.threshold is None

    def test_degenerate_correlation_has_no_observed_value(self):
        p = gd.parse_reason("max_correlation: AAPL ↔ XYZ: correlation is NaN (degenerate)")
        assert p.parsed is True
        assert p.observed is None and p.threshold is None

    def test_bare_tokens(self):
        assert gd.parse_reason("notional_cap_unset").check == "notional_cap_unset"
        assert gd.parse_reason("notional_cap_unset").parsed is True
        p = gd.parse_reason("gate_error: boom")
        assert (p.check, p.parsed, p.message) == ("gate_error", True, "boom")

    def test_known_check_with_changed_wording_stays_unparsed(self):
        """No number is scraped from text the pattern does not recognise."""
        p = gd.parse_reason("hmm_regime: HMM says no (risk-off 0.95 vs 0.80)")
        assert p.check == "hmm_regime"
        assert p.parsed is False
        assert p.observed is None and p.threshold is None and p.fields == {}

    def test_unknown_check_and_free_text(self):
        p = gd.parse_reason("brand_new_check: value 5 > 3")
        assert (p.check, p.parsed, p.observed) == ("brand_new_check", False, None)
        p = gd.parse_reason("Something Went Wrong 42")
        assert (p.check, p.parsed, p.observed) == ("unrecognized", False, None)

    @pytest.mark.parametrize("junk", [None, 7, "", {"a": 1}])
    def test_never_raises_on_junk(self, junk):
        p = gd.parse_reason(junk)
        assert p.parsed in (True, False)
        assert p.observed is None

    def test_separate_check_argument_for_block_log_rows(self):
        p = gd.parse_reason("HMM risk-off=0.910 > block threshold 0.80", check="hmm_regime")
        assert (p.check, p.observed, p.threshold) == ("hmm_regime", 0.91, 0.8)


class TestParsersTrackRiskGateWording:
    """Generate reasons from the real PreTradeRiskGate checks, so a wording
    change in execution/risk_gate.py breaks this test instead of silently
    turning the digest's numbers into 'unparsed'."""

    def _intent(self, symbol="AAPL", qty=100.0, price=150.0):
        from execution.broker_base import OrderIntent, OrderSide, OrderType

        return OrderIntent(symbol=symbol, side=OrderSide.BUY, qty=qty,
                           order_type=OrderType.MARKET, limit_price=price,
                           strategy_id="advisory", client_order_id="cid-test")

    def _queue_reason(self, result):
        # The exact join execution/queue_builder.py::gate_intent uses.
        return f"{result.check_name}: {result.reason}"

    def test_hmm_regime(self):
        from types import SimpleNamespace

        from execution.risk_gate import PreTradeRiskGate, RiskContext

        gate = PreTradeRiskGate()
        ctx = RiskContext(macro=SimpleNamespace(hmm_risk_on_probability=0.0))
        res = gate.hmm_regime_check(self._intent(), ctx)
        assert res.passed is False
        p = gd.parse_reason(self._queue_reason(res))
        assert p.parsed is True and p.observed == pytest.approx(1.0)
        assert p.threshold is not None

    def test_max_position_size(self):
        # (portfolio_heat is not generated here: its failing branch sends an alert.)
        from types import SimpleNamespace

        from execution.risk_gate import PreTradeRiskGate, RiskContext

        gate = PreTradeRiskGate()
        ctx = RiskContext(account=SimpleNamespace(equity=10_000.0),
                          current_prices={"AAPL": 150.0})
        res = gate.max_position_size_check(self._intent(qty=1000.0), ctx)
        assert res.passed is False
        p = gd.parse_reason(self._queue_reason(res))
        assert p.parsed is True, res.reason
        assert p.observed == pytest.approx(150_000.0)
        assert p.threshold is not None and p.fields["equity"] == pytest.approx(10_000.0)

    def test_stress_scenario(self):
        from types import SimpleNamespace

        from execution.risk_gate import PreTradeRiskGate, RiskContext

        gate = PreTradeRiskGate()
        ctx = RiskContext(macro=SimpleNamespace(vix=34.2), is_premium_sell_strategy=True)
        res = gate.stress_scenario_check(self._intent(), ctx)
        if res.passed:  # pragma: no cover - the check's applicability rules changed
            pytest.skip(f"stress_scenario did not block: {res.reason}")
        p = gd.parse_reason(self._queue_reason(res))
        assert p.parsed is True and p.observed == pytest.approx(34.2)


# ── queue digest ────────────────────────────────────────────────────────────


class TestDigestQueue:
    def test_live_shape(self, tmp_path):
        path = _write_queue(tmp_path, [
            _intent("CRAC", reasons=["hmm_regime: HMM risk-off=1.000 > block threshold 0.80"]),
            _intent("MFIN", reasons=["hmm_regime: HMM risk-off=1.000 > block threshold 0.80"]),
            _intent("WFC", allowed=True, reasons=[]),
            _intent("XOM", side="sell", notional=None, reasons=["market_hours: market closed: "
                                                                  "18:05 ET is outside RTH (09:30–16:00 ET)"]),
        ])
        d = gd.digest_queue(path, now=NOW)
        assert d["status"] == "ok"
        assert d["mode"] == "review"
        assert d["queue_age_minutes"] == pytest.approx(26.0, abs=0.1)
        s = d["summary"]
        assert s["n_intents"] == 4
        assert s["n_gate_blocked"] == 3
        assert s["n_gate_allowed"] == 1
        assert s["n_gate_passed_not_placeable"] == 1  # WFC: review mode
        assert s["blocked_by_check"] == {"hmm_regime": 2, "market_hours": 1}
        crac = d["intents"][0]
        assert crac["symbol"] == "CRAC" and crac["target_notional"] == 50.0
        assert crac["reasons"][0]["observed"] == 1.0
        assert crac["reasons"][0]["threshold"] == 0.8
        assert d["intents"][3]["target_notional"] is None  # missing stays None, never 0.0

    def test_empty_queue_is_ok_with_zero_intents(self, tmp_path):
        d = gd.digest_queue(_write_queue(tmp_path, []), now=NOW)
        assert d["status"] == "ok"
        assert d["summary"]["n_intents"] == 0
        assert d["summary"]["blocked_by_check"] == {}

    def test_malformed_fields_are_reported_not_coerced(self, tmp_path):
        path = _write_queue(tmp_path, [
            "not-a-dict",
            {"symbol": "AAPL", "gate_allowed": "no", "gate_reasons": "oops",
             "target_notional": "NaN", "allow_place": 0},
            _intent("MSFT", reasons=[]),
        ])
        d = gd.digest_queue(path, now=NOW)
        s = d["summary"]
        assert s["n_malformed_intents"] == 1
        assert s["n_gate_unknown"] == 1
        aapl = d["intents"][0]
        assert aapl["gate_allowed"] is None and aapl["allow_place"] is None
        assert aapl["gate_reasons_valid"] is False
        assert aapl["target_notional"] is None
        assert s["n_blocked_without_reason"] == 1  # MSFT blocked with no reason

    def test_counts_each_check_once_per_intent(self, tmp_path):
        r = "hmm_regime: HMM risk-off=1.000 > block threshold 0.80"
        d = gd.digest_queue(_write_queue(tmp_path, [_intent("A", reasons=[r, r])]), now=NOW)
        assert d["summary"]["blocked_by_check"] == {"hmm_regime": 1}

    @pytest.mark.parametrize("content", ["{not json", "[]", '{"intents": {}}', '"x"', ""])
    def test_corrupt_or_wrong_shape_is_unavailable(self, tmp_path, content):
        path = tmp_path / gd.QUEUE_FILENAME
        path.write_text(content, encoding="utf-8")
        d = gd.digest_queue(path, now=NOW)
        assert d["status"] == "unavailable"
        assert d["reason"]
        assert "summary" not in d and "intents" not in d

    def test_missing_is_unavailable(self, tmp_path):
        d = gd.digest_queue(tmp_path / "nope.json", now=NOW)
        assert d["status"] == "unavailable"
        assert "not found" in d["reason"]


# ── block-log history ───────────────────────────────────────────────────────


def _block(ts: datetime, check: str, reason: str = "x") -> str:
    return json.dumps({"ts": ts.isoformat(), "check": check, "reason": reason,
                       "symbol": "AAPL", "side": "buy", "qty": 1.0, "strategy_id": "advisory"})


class TestDigestHistory:
    def test_counts_per_check_per_et_day(self, tmp_path):
        log = tmp_path / gd.BLOCK_LOG_FILENAME
        lines = [
            _block(NOW - timedelta(hours=1), "hmm_regime"),
            _block(NOW - timedelta(hours=2), "hmm_regime"),
            _block(NOW - timedelta(days=1), "portfolio_heat"),
            # 01:00 UTC on 11-16 is 20:00 ET on 11-15
            _block(datetime(2026, 11, 16, 1, 0, tzinfo=timezone.utc), "market_hours"),
            _block(NOW - timedelta(days=30), "hmm_regime"),  # outside a 7-day window
            "{corrupt",
            json.dumps({"ts": "not-a-time", "check": "hmm_regime"}),
            "",
        ]
        log.write_text("\n".join(lines) + "\n", encoding="utf-8")
        d = gd.digest_history(log, days=7, now=NOW)
        assert d["status"] == "ok"
        assert d["day_tz"] == "America/New_York"
        assert d["n_in_window"] == 4
        assert d["n_corrupt_lines"] == 1
        assert d["n_bad_timestamp"] == 1
        assert d["by_day"]["2026-11-16"] == {"hmm_regime": 2}
        assert d["by_day"]["2026-11-15"] == {"market_hours": 1, "portfolio_heat": 1}
        assert d["totals_by_check"] == {"hmm_regime": 2, "market_hours": 1, "portfolio_heat": 1}

    def test_missing_log_is_unavailable(self, tmp_path):
        d = gd.digest_history(tmp_path / gd.BLOCK_LOG_FILENAME, now=NOW)
        assert d["status"] == "unavailable"

    def test_bad_days_is_unavailable(self, tmp_path):
        log = tmp_path / gd.BLOCK_LOG_FILENAME
        log.write_text("", encoding="utf-8")
        assert gd.digest_history(log, days=0, now=NOW)["status"] == "unavailable"

    def test_empty_log_is_ok_and_empty(self, tmp_path):
        log = tmp_path / gd.BLOCK_LOG_FILENAME
        log.write_text("", encoding="utf-8")
        d = gd.digest_history(log, now=NOW)
        assert d["status"] == "ok" and d["by_day"] == {} and d["n_in_window"] == 0


# ── CLI ─────────────────────────────────────────────────────────────────────


class TestCli:
    def test_json_ok_exit_zero(self, tmp_path, capsys):
        _write_queue(tmp_path, [_intent("CRAC", reasons=[
            "hmm_regime: HMM risk-off=1.000 > block threshold 0.80"])])
        rc = gd.main(["--json", "--output-dir", str(tmp_path)])
        out = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert out["summary"]["blocked_by_check"] == {"hmm_regime": 1}

    def test_text_ok(self, tmp_path, capsys):
        path = _write_queue(tmp_path, [_intent("CRAC", reasons=[
            "hmm_regime: HMM risk-off=1.000 > block threshold 0.80"])])
        rc = gd.main(["--queue", str(path)])
        text = capsys.readouterr().out
        assert rc == 0
        assert "CRAC buy" in text
        assert "observed 1.000 > threshold 0.800" in text
        assert "hmm_regime: 1" in text

    def test_missing_queue_exit_two_json(self, tmp_path, capsys):
        rc = gd.main(["--json", "--queue", str(tmp_path / "missing.json")])
        out = json.loads(capsys.readouterr().out)
        assert rc == 2
        assert out["status"] == "unavailable"

    def test_corrupt_queue_exit_two_text(self, tmp_path, capsys):
        (tmp_path / gd.QUEUE_FILENAME).write_text("{", encoding="utf-8")
        rc = gd.main(["--output-dir", str(tmp_path)])
        assert rc == 2
        assert "UNAVAILABLE" in capsys.readouterr().out

    def test_history_cli(self, tmp_path, capsys):
        log = tmp_path / gd.BLOCK_LOG_FILENAME
        log.write_text(_block(datetime.now(timezone.utc) - timedelta(minutes=5), "hmm_regime") + "\n",
                       encoding="utf-8")
        rc = gd.main(["--history", "--days", "3", "--json", "--output-dir", str(tmp_path)])
        out = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert out["totals_by_check"] == {"hmm_regime": 1}

    def test_history_missing_exit_two(self, tmp_path, capsys):
        assert gd.main(["--history", "--output-dir", str(tmp_path)]) == 2

    def test_default_path_comes_from_settings_output_dir(self, tmp_path, monkeypatch, capsys):
        from settings import settings

        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path, raising=False)
        _write_queue(tmp_path, [])
        rc = gd.main(["--json"])
        out = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert out["queue_path"] == str(tmp_path / gd.QUEUE_FILENAME)

    def test_unexpected_error_fails_closed(self, tmp_path, monkeypatch, capsys):
        def _boom(*a, **k):
            raise RuntimeError("kaboom")

        monkeypatch.setattr(gd, "digest_queue", _boom)
        rc = gd.main(["--json", "--output-dir", str(tmp_path)])
        out = json.loads(capsys.readouterr().out)
        assert rc == 2
        assert out["status"] == "unavailable" and "kaboom" in out["reason"]

    def test_never_writes_files(self, tmp_path):
        _write_queue(tmp_path, [_intent("A", reasons=["notional_cap_unset"])])
        before = sorted(p.name for p in tmp_path.iterdir())
        gd.main(["--output-dir", str(tmp_path)])
        assert sorted(p.name for p in tmp_path.iterdir()) == before
