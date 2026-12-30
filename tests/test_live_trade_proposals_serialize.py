"""
tests/test_live_trade_proposals_serialize.py
============================================
``pilots.live_trade_proposals._serialize`` must send proposal times with their
UTC offset. The store keeps naive UTC; sent bare, a browser read them as local
time, so a proposal that lives 5 minutes showed "expires in 5h" in New York.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from pilots.live_trade_proposals import _serialize


def _proposal(**overrides):
    proposed = datetime(2026, 12, 30, 15, 0, 0)  # naive UTC, as the store writes it
    base = dict(
        token="t", symbol="AAPL", side="buy", qty=1.0, order_type="market",
        limit_price=None, strategy_id="s", proposed_at=proposed,
        expires_at=proposed + timedelta(seconds=300), status="pending",
        approved_at=None, approved_by=None, broker_order_id=None, error_message=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_naive_store_times_are_sent_as_utc():
    out = _serialize(_proposal())
    assert out["proposed_at"] == "2026-12-30T15:00:00+00:00"
    assert out["expires_at"] == "2026-12-30T15:05:00+00:00"
    assert out["approved_at"] is None
    # Parsed back, the expiry is 5 minutes after the proposal in any time zone.
    delta = datetime.fromisoformat(out["expires_at"]) - datetime.fromisoformat(out["proposed_at"])
    assert delta == timedelta(minutes=5)


def test_aware_times_keep_their_own_offset():
    aware = datetime(2026, 12, 30, 15, 0, 0, tzinfo=timezone.utc)
    out = _serialize(_proposal(approved_at=aware))
    assert out["approved_at"] == "2026-12-30T15:00:00+00:00"
