"""No-lookahead test for the semantic Related Sector Selection feature's
spec-faithful Sector Heat Factor (data/sector_selection_heat.py).

The leakage-critical rule: a sentiment_ingestion_audit document whose
resolved trading_day falls AFTER the cycle's as-of trading day must never
influence "today's" computed Sector Heat Factor -- neither by widening the
trailing-window query, nor by a stray future-dated row slipping into the
sum.

Per the repo convention (one dedicated file per subsystem's no-lookahead
guarantee -- see tests/test_sector_heat_lookahead.py, tests/test_sentiment_pit_lookahead.py).
"""
from __future__ import annotations

import math
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from data.historical_store import HistoricalStore
from data.sector_selection_heat import compute_spec_sector_heat


def _doc(**overrides):
    base = dict(
        as_of=datetime(2026, 7, 21, 14, 0, tzinfo=timezone.utc),  # 10:00 ET
        symbol="AAPL",
        source_name="gdelt",
        text_content="test",
        raw_sentiment_score=0.5,
    )
    base.update(overrides)
    return base


def _technology_heat(store: HistoricalStore, as_of: datetime) -> dict:
    with patch("settings.settings.SECTOR_SELECTION_ENABLED", True):
        return compute_spec_sector_heat(
            ["Technology"], ticker_sector_map={"AAPL": "Technology"},
            as_of=as_of, historical_store=store,
        )["Technology"]


class TestNoLookahead:
    def test_future_dated_document_never_moves_todays_shf(self, tmp_path):
        """A document dated well after the as-of instant (simulating a
        clock-skew bug or a backfill run writing ahead) must not change the
        SHF computed 'as of' an earlier date."""
        db = str(tmp_path / "shf.db")
        store = HistoricalStore(db_path=db)
        # A second sector with different volume gives min-max normalisation
        # a real range, so the SHF compared below is a finite number.
        store.save_sentiment_documents([
            _doc(as_of=datetime(2026, 7, 21, 14, 0, tzinfo=timezone.utc), final_weighted_score=0.3),
        ] + [
            _doc(as_of=datetime(2026, 7, 21, 14, 0, tzinfo=timezone.utc), symbol="JNJ",
                 text_content=f"jnj {i}", final_weighted_score=0.1)
            for i in range(3)
        ])
        as_of = datetime(2026, 7, 21, 15, 0, tzinfo=timezone.utc)  # before close
        sectors = ["Technology", "Healthcare"]
        sector_map = {"AAPL": "Technology", "JNJ": "Healthcare"}

        with patch("settings.settings.SECTOR_SELECTION_ENABLED", True):
            baseline = compute_spec_sector_heat(
                sectors, ticker_sector_map=sector_map,
                as_of=as_of, historical_store=store,
            )
        assert math.isfinite(baseline["Technology"]["shf"])

        # Now inject future-dated spikes in both channels (e.g. bogus/misdated
        # rows). Distinct texts: identical documents are stored once.
        later = datetime(2026, 9, 1, 14, 0, tzinfo=timezone.utc)
        store.save_sentiment_documents([
            _doc(as_of=later, text_content=f"later news {i}", final_weighted_score=-0.9)
            for i in range(20)
        ] + [
            _doc(as_of=later, source_name="reddit", text_content="later comment", final_weighted_score=-0.9),
        ])

        with patch("settings.settings.SECTOR_SELECTION_ENABLED", True):
            after_spike = compute_spec_sector_heat(
                sectors, ticker_sector_map=sector_map,
                as_of=as_of, historical_store=store,
            )

        assert after_spike["Technology"]["news_volume"] == pytest.approx(
            baseline["Technology"]["news_volume"]
        )
        # The later comment is not counted. It does turn NaN ("no comment channel")
        # into 0.0, because that one lookup ("has the channel EVER produced a row?")
        # is not limited to as_of. SHF is the same either way, so it is not pinned here.
        assert not after_spike["Technology"]["review_volume"] > 0
        assert after_spike["Technology"]["shf"] == pytest.approx(baseline["Technology"]["shf"])

    def test_window_end_day_derived_from_as_of_not_wall_clock(self, tmp_path):
        """The trailing 22-trading-day window must end at the trading day
        resolved from the PASSED-IN as_of, never from datetime.now() --
        otherwise a backtest replay computing 'as of' a past date would
        leak in documents from between that date and today."""
        db = str(tmp_path / "shf.db")
        store = HistoricalStore(db_path=db)
        # A document dated shortly AFTER the as_of used below.
        store.save_sentiment_documents([
            _doc(as_of=datetime(2026, 7, 22, 14, 0, tzinfo=timezone.utc), final_weighted_score=0.5),
        ])
        as_of = datetime(2026, 7, 21, 15, 0, tzinfo=timezone.utc)

        # A clock set after the document, so that code reading the clock instead
        # of as_of would see it whatever today's date is.
        class _LaterClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 7, 23, 15, 0, tzinfo=timezone.utc)

        with patch("data.sector_selection_heat.datetime", _LaterClock):
            result = _technology_heat(store, as_of)
        # The only document is dated the day AFTER as_of's trading day --
        # must be entirely invisible, yielding "never observed", not a
        # fabricated zero.
        assert math.isnan(result["news_volume"])
        assert result["degraded_reason"] == "no_volume_observed"
        # The same document is readable once as_of reaches its day.
        next_day = datetime(2026, 7, 22, 15, 0, tzinfo=timezone.utc)
        assert _technology_heat(store, next_day)["news_volume"] == pytest.approx(1.0)

    def test_post_close_as_of_correctly_rolls_window_forward(self, tmp_path):
        """A cycle running post-market-close scores the NEXT trading session
        (via resolve_trading_day's own roll), so a document published after the
        close but before the cycle is in its window, and not in the window of a
        cycle that ran before the document was published."""
        db = str(tmp_path / "shf.db")
        store = HistoricalStore(db_path=db)
        store.save_sentiment_documents([
            _doc(as_of=datetime(2026, 7, 21, 20, 10, tzinfo=timezone.utc),  # 16:10 ET
                 final_weighted_score=0.3),
        ])
        post_close = datetime(2026, 7, 21, 20, 30, tzinfo=timezone.utc)  # 16:30 ET
        mid_session = datetime(2026, 7, 21, 15, 0, tzinfo=timezone.utc)  # 11:00 ET

        assert _technology_heat(store, post_close)["news_volume"] == pytest.approx(1.0)
        assert math.isnan(_technology_heat(store, mid_session)["news_volume"])
