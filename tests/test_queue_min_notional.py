"""ROBINHOOD_MIN_NOTIONAL_PER_ORDER: the real-money BUY round-up floor (2026-11-25).

The operator wants real Robinhood buys of at least $100 once they go live, while
the hard per-order cap (ROBINHOOD_MAX_NOTIONAL_PER_ORDER) stays the ceiling. The
floor ships at 0 (off), like every real-money switch.

Pinned here, through the real ``build_execution_queue``:
* floor 0 -> the queue is byte-identical to building it without the feature;
* a sized BUY under the floor is rounded UP to it, with provenance on the intent;
* the cap is applied last and always wins (today's live cap $50 < floor $100);
* a BUY sized at 0 (fail-closed sizing) still emits no intent -- never rounded up;
* SELLs are untouched;
* the setting defaults to 0, rejects negatives, is GUI-writable and a DANGEROUS key.
"""
from __future__ import annotations

import pytest

import execution.queue_builder as qb
from tests.test_queue_builder import _RTH, _Rec, _rr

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
    @pytest.mark.parametrize("pct", [0.004, 0.03, 0.09])
    def test_todays_live_cap_50_beats_floor_100(self, monkeypatch, pct):
        # The live deployment today: cap $50. A $100 floor can never lift an
        # order past the hard cap.
        _floor(monkeypatch, min_usd=100.0, cap_usd=50.0)
        _, i = _buy(pct)
        assert i["target_notional"] == 50.0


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
