"""br-22 B1: a newest analyst row stamped in the future is due, not fresh forever."""
from __future__ import annotations

from datetime import timedelta

from tests.test_fmp_analyst_refresh_spread_2026_12 import (  # noqa: F401
    _iso,
    _yesterday,
    env,
)


def test_row_fetched_at_far_future_is_refetched(env):
    env.seed("AAPL", _yesterday(), _iso(timedelta(hours=-30)), tc=111.0)
    out = env.run(["AAPL"])
    assert env.calls == ["AAPL"]
    assert out.loc["AAPL", "Analyst_Target_Consensus"] == 200.0


def test_row_fetched_at_slightly_future_clock_jitter_stays_fresh(env):
    env.seed("AAPL", _yesterday(), _iso(timedelta(minutes=-5)), tc=111.0)
    env.run(["AAPL"])
    assert env.calls == []
