"""Batch review 14, br006: a Yahoo miss or error in the FMP-outage quote path is
memoised like a hit, so a dead name does not burn the per-cycle fetch cap.

Doc: ``docs/known_issues/batch_review_14_fixes_2026_12.md``.
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import patch

import pytest

from execution import fmp_paper_broker as fpb
from execution.fmp_paper_broker import FMPPaperBroker
from settings import settings
from tests.test_fmp_paper_broker_fmp_outage_yahoo_fallback import (  # noqa: F401
    _LATEST_TRADE,
    _db_url,
    _env,
    _outage,
    _trade,
)


def _price(broker, sym):
    return asyncio.run(broker.get_live_quote_price(sym))


@pytest.mark.parametrize("kind", ["miss", "error"])
def test_repeated_lookups_of_a_dead_name_cost_one_fetch(kind):
    broker = FMPPaperBroker(db_url=_db_url())
    effect = {"return_value": None} if kind == "miss" else {"side_effect": RuntimeError("yahoo 500")}
    with patch("data.fmp_client.quote", side_effect=_outage()), patch(_LATEST_TRADE, **effect) as latest:
        for _ in range(4):
            assert _price(broker, "DEAD") is None  # a refusal, never a price
    assert latest.call_count == 1


def test_dead_names_do_not_starve_a_liquid_name_of_the_cycle_cap(monkeypatch):
    monkeypatch.setattr(settings, "PAPER_FILL_FMP_OUTAGE_YAHOO_MAX_FETCHES_PER_CYCLE", 2)

    class Book:
        pass

    broker = FMPPaperBroker(db_url=_db_url(), quote_book=Book())

    def latest_trade(self, sym, now=None):
        return _trade() if sym == "LIQ" else None

    with patch("data.fmp_client.quote", side_effect=_outage()), \
            patch(_LATEST_TRADE, autospec=True, side_effect=latest_trade):
        for _ in range(5):
            assert _price(broker, "DEAD") is None
        assert _price(broker, "LIQ") is not None  # cap of 2: DEAD used one, LIQ the other


def test_a_memoised_miss_expires_with_the_hit_ttl():
    broker = FMPPaperBroker(db_url=_db_url())
    with patch("data.fmp_client.quote", side_effect=_outage()), \
            patch(_LATEST_TRADE, return_value=None) as latest:
        assert _price(broker, "AAPL") is None
        assert latest.call_count == 1
        key = "AAPL"
        entry = fpb._YAHOO_OUTAGE_MEMO[key]
        fpb._YAHOO_OUTAGE_MEMO[key] = (entry[0], entry[1], time.monotonic() - 61, *entry[3:])
    with patch("data.fmp_client.quote", side_effect=_outage()), \
            patch(_LATEST_TRADE, return_value=_trade(price=88.0)) as latest:
        assert _price(broker, "AAPL") == pytest.approx(88.0)
    assert latest.call_count == 1
