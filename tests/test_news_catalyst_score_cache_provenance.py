"""Audit f0209: the FinBERT score cache must only ever hold FinBERT scores.

Lexicon fallback scores (no pipeline, a failed batch, a parse error) were
persisted under the same text-only key and later served as FinBERT scores
(and a FinBERT row hid a later lexicon decision). The key now names its
scorer, and fallbacks are never persisted.
"""
import hashlib

import pytest

from signals import news_catalyst as nc


def _store(tmp_path, monkeypatch, name="prov.db"):
    from data.historical_store import HistoricalStore
    from settings import settings

    store = HistoricalStore(db_path=str(tmp_path / name))
    monkeypatch.setattr("data.historical_store.HistoricalStore", lambda *a, **kw: store)
    monkeypatch.setattr(settings, "HISTORICAL_STORE_ENABLED", True)
    monkeypatch.setattr(settings, "FINBERT_SCORE_CACHE_ENABLED", True)
    return store


def _pipeline(pos, calls):
    def fake(batch, **kwargs):
        calls.append(list(batch))
        return [[{"label": "positive", "score": pos}, {"label": "neutral", "score": 1 - pos},
                 {"label": "negative", "score": 0.0}] for _ in batch]
    return fake


HEADLINE = "Company beats and raises full-year guidance"


def test_lexicon_fallback_is_never_persisted(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    nc.score_headlines([HEADLINE], pipeline=None)
    assert store.get_finbert_scores([nc._content_hash(HEADLINE)]) == {}


def test_lexicon_score_is_not_served_as_finbert_once_a_pipeline_exists(tmp_path, monkeypatch):
    _store(tmp_path, monkeypatch)
    nc.score_headlines([HEADLINE], pipeline=None)        # lexicon-only run first
    calls = []
    out = nc.score_headlines([HEADLINE], pipeline=_pipeline(0.7, calls))
    assert calls, "the FinBERT pipeline must score it, not a cached lexicon value"
    assert out[0]["positive"] == pytest.approx(0.7)


def test_failed_finbert_batch_fallback_is_not_persisted(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)

    def boom(batch, **kwargs):
        raise RuntimeError("model down")

    nc.score_headlines([HEADLINE], pipeline=boom)
    assert store.get_finbert_scores([nc._content_hash(HEADLINE)]) == {}


def test_a_legacy_plain_text_key_row_is_not_served(tmp_path, monkeypatch):
    """Rows written before the fix sit under sha256(text) and may be lexicon
    scores: they must not be read back as FinBERT."""
    store = _store(tmp_path, monkeypatch)
    legacy = hashlib.sha256(HEADLINE.encode("utf-8")).hexdigest()
    store.save_finbert_scores({legacy: {"positive": 0.5, "neutral": 0.5, "negative": 0.0}})
    calls = []
    out = nc.score_headlines([HEADLINE], pipeline=_pipeline(0.9, calls))
    assert calls and out[0]["positive"] == pytest.approx(0.9)


def test_finbert_scores_are_still_cached(tmp_path, monkeypatch):
    _store(tmp_path, monkeypatch)
    calls = []
    p = _pipeline(0.8, calls)
    nc.score_headlines([HEADLINE], pipeline=p)
    nc.score_headlines([HEADLINE], pipeline=p)
    assert len(calls) == 1


def test_lexicon_pass_never_reads_a_cached_finbert_row(tmp_path, monkeypatch):
    """Batch review 13 (br004): after a FinBERT run cached a headline, a
    lexicon pass (pipeline=None: FINBERT_ENABLED off or transformers not
    loading) must score it with the lexicon, not serve the FinBERT row."""
    _store(tmp_path, monkeypatch)
    calls = []
    finbert = nc.score_headlines([HEADLINE], pipeline=_pipeline(0.99, calls))
    assert calls and finbert[0]["positive"] == pytest.approx(0.99)
    lexicon_only = nc.score_headlines([HEADLINE], pipeline=None, use_cache=False)
    out = nc.score_headlines([HEADLINE], pipeline=None)
    assert out == lexicon_only
    assert out[0]["positive"] != pytest.approx(0.99)
