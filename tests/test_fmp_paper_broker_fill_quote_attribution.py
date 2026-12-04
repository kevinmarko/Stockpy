"""FMP byte-ledger attribution of the paper broker's fill quotes (2026-12-04).

``asyncio.to_thread(fmp_client.quote, ...)`` ran the request on a
``concurrent.futures`` worker whose stack held only FMP plumbing, so the ledger
labelled ~17 fill quotes an hour ``concurrent.futures.thread:run``. The broker
now calls a named function of its own, which the ledger's stack walk finds.
"""
from __future__ import annotations

import asyncio
import os
import tempfile

import pytest

from data import fmp_usage
from execution.fmp_paper_broker import FMPPaperBroker


def _db_url() -> str:
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    return f"sqlite:///{path}"


def _plumbing_fake_quote(seen: list):
    """A stand-in for ``fmp_client.quote`` whose frame counts as FMP plumbing
    (module ``data.fmp_client``), recording the label the ledger would give."""
    namespace = {"__name__": "data.fmp_client", "fmp_usage": fmp_usage, "seen": seen}
    exec(
        "def quote(symbol):\n"
        "    seen.append(fmp_usage.caller_label(skip=0))\n"
        "    return [{'symbol': symbol, 'price': 150.0}]\n",
        namespace,
    )
    return namespace["quote"]


@pytest.fixture(autouse=True)
def _no_quote_age_check(monkeypatch):
    from settings import settings

    monkeypatch.setattr(settings, "PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 0)


def test_live_quote_price_request_is_labelled_with_the_paper_broker(monkeypatch):
    seen: list = []
    monkeypatch.setattr("data.fmp_client.quote", _plumbing_fake_quote(seen))
    broker = FMPPaperBroker(db_url=_db_url())
    price = asyncio.run(broker.get_live_quote_price("AAPL"))
    assert price == pytest.approx(150.0)
    assert seen == ["execution.fmp_paper_broker:_fetch_fill_quote"]


def test_the_fake_reproduces_the_old_unlabelled_request():
    """Control: the same fake called the old way (the function itself handed to
    to_thread) is labelled concurrent.futures.thread:run."""
    seen: list = []
    fake = _plumbing_fake_quote(seen)

    async def _old_way():
        return await asyncio.to_thread(fake, "AAPL")

    asyncio.run(_old_way())
    assert seen == ["concurrent.futures.thread:run"]
