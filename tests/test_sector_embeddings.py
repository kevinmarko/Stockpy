"""Tests for data/sector_embeddings.py -- the semantic Related Sector
Selection feature's SBERT embedding + cosine similarity layer.

sentence-transformers is NOT installed in this environment (it's an
optional dependency, requirements-optional.txt) -- the absent-dependency
degradation path (SBERT_AVAILABLE is False here) is exercised directly;
the model-construction/pooling/caching logic is exercised by mocking
SBERT_AVAILABLE and _get_sbert_model, since those don't require the real
library to be importable."""
from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

import data.sector_embeddings as sector_embeddings
from data.sector_embeddings import (
    cosine_similarity,
    embed_text,
    load_sector_descriptions,
    resolve_target_description,
)


class TestCosineSimilarity:
    def test_identical_vectors(self):
        v = np.array([1.0, 2.0, 3.0])
        assert cosine_similarity(v, v) == pytest.approx(1.0)

    def test_orthogonal_vectors(self):
        assert cosine_similarity(np.array([1.0, 0.0]), np.array([0.0, 1.0])) == pytest.approx(0.0)

    def test_opposite_vectors(self):
        assert cosine_similarity(np.array([1.0, 0.0]), np.array([-1.0, 0.0])) == pytest.approx(-1.0)

    def test_none_first_argument_is_nan(self):
        assert math.isnan(cosine_similarity(None, np.array([1.0, 0.0])))

    def test_none_second_argument_is_nan(self):
        assert math.isnan(cosine_similarity(np.array([1.0, 0.0]), None))

    def test_zero_vector_is_nan_not_zero(self):
        """CONSTRAINT #4: a degenerate zero-norm vector must not silently
        produce a fabricated 0.0 similarity."""
        assert math.isnan(cosine_similarity(np.array([0.0, 0.0]), np.array([1.0, 0.0])))

    def test_scale_invariant(self):
        v1 = np.array([1.0, 2.0, 3.0])
        v2 = np.array([2.0, 4.0, 6.0])  # same direction, different magnitude
        assert cosine_similarity(v1, v2) == pytest.approx(1.0)


class TestEmbedTextAbsentDependency:
    def test_sbert_unavailable_returns_none(self):
        """Real behavior in this environment -- sentence-transformers is
        not installed, so SBERT_AVAILABLE is genuinely False here."""
        assert sector_embeddings.SBERT_AVAILABLE is False
        assert embed_text("Some sector description") is None

    def test_empty_text_returns_none(self):
        assert embed_text("") is None
        assert embed_text(None) is None


class TestEmbedTextMockedAvailability:
    """Exercises the caching/pooling logic without requiring the real
    sentence-transformers library to be importable."""

    def test_calls_model_and_returns_vector(self, tmp_path):
        fake_model = MagicMock()
        fake_model.encode.return_value = [0.1, 0.2, 0.3]
        cache_path = tmp_path / "cache.json"

        with patch.object(sector_embeddings, "SBERT_AVAILABLE", True), \
             patch.object(sector_embeddings, "_EMBEDDING_CACHE_PATH", cache_path), \
             patch.object(sector_embeddings, "_get_sbert_model", return_value=fake_model):
            vector = embed_text("Technology sector", model_name="fake-model", pooling="max")

        assert vector is not None
        np.testing.assert_allclose(vector, [0.1, 0.2, 0.3])
        fake_model.encode.assert_called_once()

    def test_cache_hit_avoids_second_model_call(self, tmp_path):
        fake_model = MagicMock()
        fake_model.encode.return_value = [0.5, 0.5]
        cache_path = tmp_path / "cache.json"

        with patch.object(sector_embeddings, "SBERT_AVAILABLE", True), \
             patch.object(sector_embeddings, "_EMBEDDING_CACHE_PATH", cache_path), \
             patch.object(sector_embeddings, "_get_sbert_model", return_value=fake_model) as get_model:
            first = embed_text("Technology sector", model_name="fake-model", pooling="max")
            second = embed_text("Technology sector", model_name="fake-model", pooling="max")

        np.testing.assert_allclose(first, second)
        get_model.assert_called_once()  # second call served from the content-hash cache

    def test_different_text_is_a_cache_miss(self, tmp_path):
        fake_model = MagicMock()
        fake_model.encode.side_effect = [[1.0, 0.0], [0.0, 1.0]]
        cache_path = tmp_path / "cache.json"

        with patch.object(sector_embeddings, "SBERT_AVAILABLE", True), \
             patch.object(sector_embeddings, "_EMBEDDING_CACHE_PATH", cache_path), \
             patch.object(sector_embeddings, "_get_sbert_model", return_value=fake_model):
            v1 = embed_text("Technology sector", model_name="fake-model", pooling="max")
            v2 = embed_text("Healthcare sector", model_name="fake-model", pooling="max")

        assert not np.allclose(v1, v2)
        assert fake_model.encode.call_count == 2

    def test_different_pooling_is_a_cache_miss(self, tmp_path):
        """Same text, different pooling mode, must not share a cache entry
        -- otherwise the max-vs-mean pooling caveat would be silently
        masked by a stale cached vector."""
        fake_model = MagicMock()
        fake_model.encode.side_effect = [[1.0, 0.0], [0.0, 1.0]]
        cache_path = tmp_path / "cache.json"

        with patch.object(sector_embeddings, "SBERT_AVAILABLE", True), \
             patch.object(sector_embeddings, "_EMBEDDING_CACHE_PATH", cache_path), \
             patch.object(sector_embeddings, "_get_sbert_model", return_value=fake_model):
            embed_text("Technology sector", model_name="fake-model", pooling="max")
            embed_text("Technology sector", model_name="fake-model", pooling="mean")

        assert fake_model.encode.call_count == 2

    def test_model_exception_degrades_to_none(self, tmp_path):
        """CONSTRAINT #6: an embedding failure must never raise."""
        cache_path = tmp_path / "cache.json"
        with patch.object(sector_embeddings, "SBERT_AVAILABLE", True), \
             patch.object(sector_embeddings, "_EMBEDDING_CACHE_PATH", cache_path), \
             patch.object(sector_embeddings, "_get_sbert_model", side_effect=RuntimeError("boom")):
            assert embed_text("Technology sector") is None

    def test_cache_persisted_to_disk(self, tmp_path):
        fake_model = MagicMock()
        fake_model.encode.return_value = [0.7, 0.1]
        cache_path = tmp_path / "cache.json"

        with patch.object(sector_embeddings, "SBERT_AVAILABLE", True), \
             patch.object(sector_embeddings, "_EMBEDDING_CACHE_PATH", cache_path), \
             patch.object(sector_embeddings, "_get_sbert_model", return_value=fake_model):
            embed_text("Technology sector", model_name="fake-model", pooling="max")

        assert cache_path.exists()
        with open(cache_path) as f:
            cache = json.load(f)
        assert len(cache) == 1


class TestLoadSectorDescriptions:
    def test_loads_real_committed_yaml(self):
        descriptions = load_sector_descriptions()
        assert "Technology" in descriptions
        assert isinstance(descriptions["Technology"], str)


class TestResolveTargetDescription:
    def _yaml(self, tmp_path, targets=None):
        path = tmp_path / "descriptions.yaml"
        content = {"sectors": {"Technology": "desc"}, "targets": targets or {}}
        import yaml
        path.write_text(yaml.safe_dump(content))
        return path

    def test_override_takes_priority(self, tmp_path):
        path = self._yaml(tmp_path, targets={"NIO": "Chinese EV manufacturer."})
        store = MagicMock()
        result = resolve_target_description("NIO", historical_store=store, descriptions_path=path)
        assert result == "Chinese EV manufacturer."
        store.get_fundamentals_history.assert_not_called()

    def test_falls_back_to_fundamentals_raw_json(self, tmp_path):
        path = self._yaml(tmp_path, targets={})
        store = MagicMock()
        import pandas as pd
        store.get_fundamentals_history.return_value = pd.DataFrame([
            {"raw_json": json.dumps({"longBusinessSummary": "Makes electric vehicles."})}
        ])
        result = resolve_target_description("NIO", historical_store=store, descriptions_path=path)
        assert result == "Makes electric vehicles."

    def test_no_override_and_empty_fundamentals_returns_none(self, tmp_path):
        path = self._yaml(tmp_path, targets={})
        store = MagicMock()
        import pandas as pd
        store.get_fundamentals_history.return_value = pd.DataFrame()
        result = resolve_target_description("NIO", historical_store=store, descriptions_path=path)
        assert result is None

    def test_never_synthesizes_from_ticker_and_sector(self, tmp_path):
        """CONSTRAINT #4: no fabricated description from ticker+sector name."""
        path = self._yaml(tmp_path, targets={})
        store = MagicMock()
        import pandas as pd
        store.get_fundamentals_history.return_value = pd.DataFrame([{"raw_json": None}])
        result = resolve_target_description("NIO", historical_store=store, descriptions_path=path)
        assert result is None

    def test_malformed_raw_json_returns_none_not_raise(self, tmp_path):
        path = self._yaml(tmp_path, targets={})
        store = MagicMock()
        import pandas as pd
        store.get_fundamentals_history.return_value = pd.DataFrame([{"raw_json": "{not valid json"}])
        result = resolve_target_description("NIO", historical_store=store, descriptions_path=path)
        assert result is None

    def test_store_exception_returns_none_not_raise(self, tmp_path):
        path = self._yaml(tmp_path, targets={})
        store = MagicMock()
        store.get_fundamentals_history.side_effect = RuntimeError("db down")
        result = resolve_target_description("NIO", historical_store=store, descriptions_path=path)
        assert result is None

    def test_as_of_omitted_uses_get_fundamentals_history_unchanged(self, tmp_path):
        """Regression: today's default (as_of=None, every existing caller)
        must stay byte-identical -- most-recent-row lookup via
        get_fundamentals_history, never the point-in-time path."""
        path = self._yaml(tmp_path, targets={})
        store = MagicMock()
        import pandas as pd
        store.get_fundamentals_history.return_value = pd.DataFrame([
            {"raw_json": json.dumps({"longBusinessSummary": "Makes electric vehicles."})}
        ])
        result = resolve_target_description("NIO", historical_store=store, descriptions_path=path)
        assert result == "Makes electric vehicles."
        store.get_fundamentals_raw_json_asof.assert_not_called()

    def test_as_of_given_uses_point_in_time_lookup_not_most_recent(self, tmp_path):
        """Regression (secondary audit, 2026-08-24 -- see
        docs/known_issues/sector_selection_similarity_lookahead.md): passing
        as_of must route through the point-in-time
        get_fundamentals_raw_json_asof(symbol, as_of) lookup, never the
        unconditional-most-recent get_fundamentals_history path (which would
        leak a FUTURE business description into a past-dated backtest
        replay)."""
        from datetime import datetime, timezone
        path = self._yaml(tmp_path, targets={})
        store = MagicMock()
        store.get_fundamentals_raw_json_asof.return_value = json.dumps(
            {"longBusinessSummary": "2015-era description."}
        )
        as_of = datetime(2015, 6, 1, tzinfo=timezone.utc)

        result = resolve_target_description(
            "NIO", historical_store=store, descriptions_path=path, as_of=as_of,
        )

        assert result == "2015-era description."
        store.get_fundamentals_raw_json_asof.assert_called_once_with("NIO", as_of)
        store.get_fundamentals_history.assert_not_called()

    def test_as_of_given_no_pit_row_returns_none_not_a_future_description(self, tmp_path):
        """A symbol with no fundamentals row whose report_date <= as_of
        (e.g. it only has data from AFTER the scored date) must resolve to
        None, never silently fall back to whatever's most recently cached --
        that fallback is exactly the lookahead leak this fix closes."""
        from datetime import datetime, timezone
        path = self._yaml(tmp_path, targets={})
        store = MagicMock()
        store.get_fundamentals_raw_json_asof.return_value = None
        as_of = datetime(2015, 6, 1, tzinfo=timezone.utc)

        result = resolve_target_description(
            "NIO", historical_store=store, descriptions_path=path, as_of=as_of,
        )

        assert result is None
        store.get_fundamentals_history.assert_not_called()


class TestSbertAvailabilityProbe:
    """The import-time probe must degrade, never crash, on a spec-less stub.

    Some tests install bare ``types.ModuleType`` stubs in ``sys.modules``.
    ``importlib.util.find_spec`` raises ``ValueError`` (not ``ImportError``)
    for those, so an unguarded probe would make ``data.sector_embeddings``
    itself fail to import. Each case loads a FRESH copy of the module under a
    private name so the real ``data.sector_embeddings`` (and the objects other
    tests imported from it) are left untouched.
    """

    @staticmethod
    def _load_fresh_copy(name: str):
        import importlib.util as ilu
        import sys

        spec = ilu.spec_from_file_location(name, sector_embeddings.__file__)
        module = ilu.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        finally:
            sys.modules.pop(name, None)
        return module

    def test_spec_less_stub_degrades_to_unavailable(self, monkeypatch):
        import sys
        import types

        stub = types.ModuleType("sentence_transformers")
        assert stub.__spec__ is None
        monkeypatch.setitem(sys.modules, "sentence_transformers", stub)

        fresh = self._load_fresh_copy("_sector_embeddings_stub_probe")

        assert fresh.SBERT_AVAILABLE is False
        assert fresh._sbert_installed() is False

    def test_probe_value_error_is_treated_as_not_installed(self, monkeypatch):
        def _raise_value_error(name, *args, **kwargs):
            raise ValueError(f"{name}.__spec__ is None")

        monkeypatch.setattr(sector_embeddings.importlib.util, "find_spec", _raise_value_error)
        assert sector_embeddings._sbert_installed() is False


# ---------------------------------------------------------------------------
# Bug sweep 2026-11 (data layer), group C: P9
# ---------------------------------------------------------------------------


class TestEmbeddingCacheFileHandling:
    """Regression (P9): the cache JSON was re-read and parsed on every
    embed_text, rewritten non-atomically with no lock, a corrupt file disabled
    the cache silently (and was never repaired), and _MODEL_CACHE's lazy init
    was unlocked."""

    @staticmethod
    def _patches(cache_path, fake_model):
        from contextlib import ExitStack
        stack = ExitStack()
        stack.enter_context(patch.object(sector_embeddings, "SBERT_AVAILABLE", True))
        stack.enter_context(patch.object(sector_embeddings, "_EMBEDDING_CACHE_PATH", cache_path))
        stack.enter_context(patch.object(sector_embeddings, "_get_sbert_model", return_value=fake_model))
        return stack

    def test_cache_file_is_parsed_once_not_per_call(self, tmp_path):
        fake_model = MagicMock()
        fake_model.encode.return_value = [0.5, 0.5]
        cache_path = tmp_path / "cache.json"
        with self._patches(cache_path, fake_model), \
             patch.object(sector_embeddings.json, "load", wraps=json.load) as spy_load:
            embed_text("Technology sector", model_name="m", pooling="max")
            for _ in range(5):
                embed_text("Technology sector", model_name="m", pooling="max")
            embed_text("Healthcare sector", model_name="m", pooling="max")
        assert spy_load.call_count <= 1, f"cache file parsed {spy_load.call_count} times"

    def test_corrupt_cache_file_warns_and_is_repaired(self, tmp_path, caplog):
        import logging
        fake_model = MagicMock()
        fake_model.encode.return_value = [0.25, 0.75]
        cache_path = tmp_path / "cache.json"
        cache_path.write_text("{not valid json")
        caplog.set_level(logging.WARNING, logger="data.sector_embeddings")
        with self._patches(cache_path, fake_model):
            vec = embed_text("Technology sector", model_name="m", pooling="max")
        np.testing.assert_allclose(vec, [0.25, 0.75])
        assert any("corrupt" in r.getMessage().lower() for r in caplog.records)
        repaired = json.loads(cache_path.read_text())
        assert len(repaired) == 1

    def test_failed_write_leaves_the_previous_file_intact(self, tmp_path):
        fake_model = MagicMock()
        fake_model.encode.side_effect = [[1.0, 0.0], [0.0, 1.0]]
        cache_path = tmp_path / "cache.json"
        with self._patches(cache_path, fake_model):
            embed_text("Technology sector", model_name="m", pooling="max")
        before = json.loads(cache_path.read_text())
        assert len(before) == 1

        def _partial_dump(obj, f, *a, **k):
            f.write("{")  # half-written file, then the process "crashes"
            raise OSError("disk full")

        with self._patches(cache_path, fake_model), \
             patch.object(sector_embeddings.json, "dump", side_effect=_partial_dump):
            embed_text("Healthcare sector", model_name="m", pooling="max")
        assert json.loads(cache_path.read_text()) == before
        assert not list(tmp_path.glob("*.tmp*")), "temp file left behind"

    def test_model_built_once_under_concurrent_first_access(self, monkeypatch):
        import threading
        import time

        built = []

        class _SlowModel:
            def __init__(self, *a, **k):
                built.append(self)
                time.sleep(0.05)

        monkeypatch.setattr(sector_embeddings, "SentenceTransformer", _SlowModel, raising=False)
        monkeypatch.setattr(sector_embeddings, "_MODEL_CACHE", {})
        n = 8
        barrier = threading.Barrier(n)
        got = []

        def _worker():
            barrier.wait()
            got.append(sector_embeddings._get_sbert_model("fake-model", "mean"))

        threads = [threading.Thread(target=_worker) for _ in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        assert len(got) == n
        assert len(built) == 1, f"{len(built)} models built for {n} concurrent first calls"
        assert all(m is got[0] for m in got)
