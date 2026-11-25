"""ROBINHOOD_MIN_NOTIONAL_PER_ORDER: the real-money BUY round-up floor (2026-11-25).

The operator wants real Robinhood buys of at least $100 once they go live, while
the hard per-order cap (ROBINHOOD_MAX_NOTIONAL_PER_ORDER) stays the ceiling. The
floor ships at 0 (off), like every real-money switch.

Pinned here, through the real ``build_execution_queue``:
* floor 0 -> the queue is byte-identical to building it without the feature;
* a sized BUY under the floor is rounded UP to it, with provenance on the intent --
  but only when the floor fits under every limit (the per-order cap, the advisory's
  5% single-name cap x equity, and buying power); otherwise that BUY is DROPPED and
  listed in ``min_notional_dropped`` (O1 on PR #1390, 2026-11-25);
* unknown or non-finite buying power drops a below-floor BUY (fail closed);
* the cap is applied last and always wins for a BUY at or above the floor;
* a BUY sized at 0 (fail-closed sizing) still emits no intent -- never rounded up;
* SELLs are untouched;
* the setting defaults to 0, rejects negatives, is GUI-writable and a DANGEROUS key.
"""
from __future__ import annotations

import json
import logging

import pytest

import execution.queue_builder as qb
from tests.test_queue_builder import _RTH, _Rec, _RR, _Snap, _rr

EQUITY = 10_000.0  # _rr's default equity: pct 0.004 -> $40, 0.03 -> $300, 0.09 -> $900


def _floor(monkeypatch, *, min_usd: float, cap_usd: float) -> None:
    monkeypatch.setattr(qb, "_min_notional", lambda: min_usd)
    monkeypatch.setattr(qb, "_max_notional", lambda: cap_usd)


def _buy(pct: float, symbol: str = "AAPL"):
    p = qb.build_execution_queue(
        _rr([_Rec(symbol, "BUY", 0.9, suggested_position_pct=pct)]), mode="review", now=_RTH,
    )
    hits = [i for i in p["intents"] if i["symbol"] == symbol]
    return p, (hits[0] if hits else None)


class TestFloorOffIsIdentical:
    def test_floor_zero_queue_is_byte_identical(self, monkeypatch):
        recs = [_Rec("AAPL", "BUY", 0.9, suggested_position_pct=0.004),
                _Rec("MSFT", "BUY", 0.9, suggested_position_pct=0.09),
                _Rec("NVDA", "SELL", 0.9)]
        monkeypatch.setattr(qb, "_max_notional", lambda: 500.0)
        monkeypatch.setattr(qb, "_min_notional", lambda: 0.0)
        with_feature = qb.build_execution_queue(_rr(recs), mode="review", now=_RTH)
        # The feature's whole footprint is gated on min > 0: no provenance keys,
        # no payload key, and the same sizes as the plain cap.
        assert "min_notional_per_order" not in with_feature
        for i in with_feature["intents"]:
            assert "min_notional_applied" not in i and "sized_notional" not in i
        sizes = {i["symbol"]: i["target_notional"] for i in with_feature["intents"]}
        assert sizes["AAPL"] == 40.0 and sizes["MSFT"] == 500.0
        assert "min_notional_dropped" not in with_feature

    def test_floor_zero_never_reads_the_bounds_and_drops_nothing(self, monkeypatch):
        # Floor off: the bounds check (and its engine.advisory read) never runs,
        # nothing is dropped, and a tiny BUY with unknown buying power is emitted
        # exactly as before -- the bytes match a build with the bounds stubbed out.
        calls = []
        monkeypatch.setattr(qb, "_single_name_cap_pct",
                            lambda: calls.append(1) or 0.05, raising=False)
        monkeypatch.setattr(qb, "_max_notional", lambda: 0.0)
        monkeypatch.setattr(qb, "_min_notional", lambda: 0.0)
        rr = _RR(_Snap({}, 1_500.0, float("nan")),
                 [_Rec("AAPL", "BUY", 0.9, suggested_position_pct=1e-9),
                  _Rec("MSFT", "BUY", 0.9, suggested_position_pct=0.004)])
        a = qb.build_execution_queue(rr, mode="review", now=_RTH)
        monkeypatch.setattr(qb, "_single_name_cap_pct", lambda: None, raising=False)
        b = qb.build_execution_queue(rr, mode="review", now=_RTH)
        assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
        assert calls == []
        assert "min_notional_dropped" not in a
        assert {i["symbol"] for i in a["intents"]} == {"AAPL", "MSFT"}


class TestRoundUp:
    def test_small_buy_rounded_up_with_provenance(self, monkeypatch):
        _floor(monkeypatch, min_usd=100.0, cap_usd=0.0)
        p, i = _buy(0.004)  # $40
        assert i["target_notional"] == 100.0
        assert i["min_notional_applied"] is True and i["sized_notional"] == 40.0
        assert p["min_notional_per_order"] == 100.0

    def test_buy_above_floor_unchanged(self, monkeypatch):
        _floor(monkeypatch, min_usd=100.0, cap_usd=0.0)
        _, i = _buy(0.03)  # $300
        assert i["target_notional"] == 300.0
        assert "min_notional_applied" not in i

    @pytest.mark.parametrize("pct,expected", [(0.004, 100.0), (0.03, 300.0), (0.09, 500.0)])
    def test_go_live_values_cap_500_min_100(self, monkeypatch, pct, expected):
        _floor(monkeypatch, min_usd=100.0, cap_usd=500.0)
        _, i = _buy(pct)
        assert i["target_notional"] == expected


class TestCapAlwaysWins:
    @pytest.mark.parametrize("pct", [0.03, 0.09])
    def test_todays_live_cap_50_caps_a_buy_at_or_above_the_floor(self, monkeypatch, pct):
        # The live deployment today: cap $50. A BUY already at or above the
        # floor is untouched by it, and the hard cap still applies last.
        _floor(monkeypatch, min_usd=100.0, cap_usd=50.0)
        _, i = _buy(pct)
        assert i["target_notional"] == 50.0
        assert "min_notional_applied" not in i

    def test_floor_above_cap_drops_a_below_floor_buy(self, monkeypatch):
        # Floor $100 > cap $50: rounding a $40 BUY up can never fit under the
        # cap, so the BUY is dropped (it used to be raised to $50).
        _floor(monkeypatch, min_usd=100.0, cap_usd=50.0)
        p, i = _buy(0.004)
        assert i is None
        assert p["min_notional_dropped"] == [{
            "symbol": "AAPL", "sized_notional": 40.0, "floor": 100.0,
            "binding": "max_notional_per_order",
        }]


def _buy_on(monkeypatch, *, equity, buying_power, pct, min_usd=100.0, cap_usd=0.0):
    _floor(monkeypatch, min_usd=min_usd, cap_usd=cap_usd)
    rr = _RR(_Snap({}, equity, buying_power),
             [_Rec("AAPL", "BUY", 0.9, suggested_position_pct=pct)])
    p = qb.build_execution_queue(rr, mode="review", now=_RTH)
    hits = [i for i in p["intents"] if i["symbol"] == "AAPL"]
    return p, (hits[0] if hits else None)


class TestFloorBounds:
    """O1 on PR #1390: the floor may only round a BUY up when it fits under the
    per-order cap, the advisory 5% single-name cap x equity, and buying power."""

    def test_tiny_buy_on_small_account_is_dropped_not_rounded(self, monkeypatch, caplog):
        # $1,500 account: 5% = $75 < $100 floor. The 1e-9 probe from the review
        # used to come out at $100 (6.7% of the account).
        with caplog.at_level(logging.INFO, logger=qb.logger.name):
            p, i = _buy_on(monkeypatch, equity=1_500.0, buying_power=1_500.0, pct=1e-9)
        assert i is None
        (drop,) = p["min_notional_dropped"]
        assert drop["symbol"] == "AAPL" and drop["floor"] == 100.0
        assert drop["binding"] == "max_single_position_pct"
        assert drop["sized_notional"] == 0.0  # 1.5e-6, rounded to cents
        msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
        assert any("AAPL" in m and "max_single_position_pct" in m and "100" in m for m in msgs)

    def test_floor_above_buying_power_is_dropped(self, monkeypatch):
        p, i = _buy_on(monkeypatch, equity=10_000.0, buying_power=80.0, pct=0.004)
        assert i is None
        assert p["min_notional_dropped"] == [{
            "symbol": "AAPL", "sized_notional": 40.0, "floor": 100.0, "binding": "buying_power",
        }]

    def test_floor_within_all_limits_rounds_up_as_before(self, monkeypatch):
        p, i = _buy_on(monkeypatch, equity=10_000.0, buying_power=3_000.0, pct=0.004,
                       cap_usd=500.0)
        assert i["target_notional"] == 100.0
        assert i["min_notional_applied"] is True and i["sized_notional"] == 40.0
        assert p["min_notional_per_order"] == 100.0
        assert p["min_notional_dropped"] == []

    def test_floor_exactly_at_the_limit_is_allowed(self, monkeypatch):
        # 5% of $2,000 = $100 == floor: "floor <= limit" rounds up.
        _, i = _buy_on(monkeypatch, equity=2_000.0, buying_power=100.0, pct=0.001)
        assert i["target_notional"] == 100.0 and i["min_notional_applied"] is True

    @pytest.mark.parametrize("bp", [None, float("nan"), float("inf"), float("-inf"), "junk"])
    def test_unknown_buying_power_fails_closed(self, monkeypatch, bp):
        p, i = _buy_on(monkeypatch, equity=10_000.0, buying_power=bp, pct=0.004)
        assert i is None
        (drop,) = p["min_notional_dropped"]
        assert drop["binding"] == "buying_power_unknown"

    def test_unknown_buying_power_does_not_touch_a_buy_above_the_floor(self, monkeypatch):
        _, i = _buy_on(monkeypatch, equity=10_000.0, buying_power=float("nan"), pct=0.03)
        assert i["target_notional"] == 300.0

    @pytest.mark.parametrize("pct_read", [None, float("nan"), 0.0, -0.05])
    def test_unreadable_single_name_cap_fails_closed(self, monkeypatch, pct_read):
        monkeypatch.setattr(qb, "_single_name_cap_pct", lambda: pct_read, raising=False)
        p, i = _buy_on(monkeypatch, equity=10_000.0, buying_power=3_000.0, pct=0.004)
        assert i is None
        (drop,) = p["min_notional_dropped"]
        assert drop["binding"] == "max_single_position_pct_unknown"

    def test_single_name_cap_reads_the_advisory_config(self):
        from engine.advisory import CONFIG
        assert qb._single_name_cap_pct() == CONFIG["max_single_position_pct"]

    def test_tightest_limit_is_named(self, monkeypatch):
        # cap $90, 5% x $1,600 = $80, buying power $70: buying power binds.
        p, _ = _buy_on(monkeypatch, equity=1_600.0, buying_power=70.0, pct=0.01,
                       cap_usd=90.0)
        assert p["min_notional_dropped"][0]["binding"] == "buying_power"

    def test_other_buys_and_sells_still_emitted(self, monkeypatch):
        _floor(monkeypatch, min_usd=100.0, cap_usd=0.0)
        recs = [_Rec("AAPL", "BUY", 0.9, suggested_position_pct=0.004),  # $40 -> fits -> $100
                _Rec("MSFT", "BUY", 0.9, suggested_position_pct=0.03),   # $300, untouched
                _Rec("NVDA", "SELL", 0.9)]
        rr = _rr(recs)
        rr.snapshot.buying_power = 90.0  # AAPL's $100 floor no longer fits
        p = qb.build_execution_queue(rr, mode="review", now=_RTH)
        sizes = {i["symbol"]: i["target_notional"] for i in p["intents"]}
        assert sizes == {"MSFT": 300.0, "NVDA": 1200.0}
        assert [d["symbol"] for d in p["min_notional_dropped"]] == ["AAPL"]


class TestNeverInventsATrade:
    @pytest.mark.parametrize("pct", [0.0, -0.01])
    def test_unsized_buy_still_dropped(self, monkeypatch, pct):
        # Fail-closed sizing (unmeasured regime/meta-label, empty ledger) sizes
        # a BUY at 0: the floor must not turn "do not size" into a $100 order.
        _floor(monkeypatch, min_usd=100.0, cap_usd=500.0)
        _, i = _buy(pct)
        assert i is None


class TestSellsUntouched:
    def test_full_exit_and_trim_ignore_the_floor(self, monkeypatch):
        _floor(monkeypatch, min_usd=100.0, cap_usd=0.0)
        recs = [_Rec("NVDA", "SELL", 0.9, suggested_position_pct=0.004)]  # $40 trim of a held name
        p = qb.build_execution_queue(_rr(recs), mode="review", now=_RTH)
        (i,) = [x for x in p["intents"] if x["symbol"] == "NVDA"]
        assert i["target_notional"] == 40.0
        assert "min_notional_applied" not in i


class TestSetting:
    def test_defaults_off_and_rejects_negative(self):
        from pydantic import ValidationError
        from settings import Settings, settings
        assert type(settings).model_fields["ROBINHOOD_MIN_NOTIONAL_PER_ORDER"].default == 0.0
        with pytest.raises(ValidationError):
            Settings.__pydantic_validator__.validate_assignment(
                settings.model_copy(), "ROBINHOOD_MIN_NOTIONAL_PER_ORDER", -1.0,
            )

    def test_gui_writable_and_dangerous(self):
        from settings_keysets import DANGEROUS_KEYS
        from shared.env_io import ALLOWED_KEYS
        assert "ROBINHOOD_MIN_NOTIONAL_PER_ORDER" in ALLOWED_KEYS
        assert "ROBINHOOD_MIN_NOTIONAL_PER_ORDER" in DANGEROUS_KEYS

    @pytest.mark.parametrize("raw", [float("nan"), float("inf"), "junk", -5.0])
    def test_unreadable_setting_reads_as_off(self, monkeypatch, raw):
        from settings import settings
        monkeypatch.setattr(settings, "ROBINHOOD_MIN_NOTIONAL_PER_ORDER", raw, raising=False)
        assert qb._min_notional() == 0.0
