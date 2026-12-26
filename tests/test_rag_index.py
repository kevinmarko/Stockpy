"""
tests/test_rag_index.py
========================
Unit tests for ``data.rag_index`` (Phase 2 PR3, 3b — Embedded FAISS Vector
Store).

Coverage
--------
* ``faiss`` import failure (forced via ``sys.modules["faiss"] = None``, which
  makes any ``import faiss`` raise ``ImportError`` regardless of whether the
  real package is actually installed in this environment): every
  ``DocumentVectorStore`` public method no-ops / returns ``None``/``[]``
  gracefully, never raises.
* When ``faiss`` IS actually installed (verified below): a real round-trip
  index → persist → reload → search over tiny synthetic embeddings, plus
  ``RAG_INDEX_MAX_DOCUMENTS`` FIFO eviction behavior.
* Per-document best-effort semantics: one bad embedding never aborts the
  rest of the batch.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys

import pytest

from data.rag_index import DocumentVectorStore, IndexedDocument, _doc_hash, _faiss_available

# Availability check via find_spec(), NOT `import faiss`, deliberately.
# pytest imports every collected test module up front during collection
# (before any test in the whole suite runs) -- an eager module-level
# `import faiss` here would load faiss's bundled libomp.dylib into the
# process at collection time, well before the per-test bodies below get a
# chance to run. That collides with lightgbm's own (Homebrew-resolved)
# libomp.dylib the first time a *real* lightgbm model is unpickled
# elsewhere in the suite (ml.meta_bootstrap.bootstrap_meta_registry(),
# exercised by tests/test_advisory_pause_gate.py's real, non-mocked
# main.run_once()) and reliably segfaults the whole pytest process.
# find_spec() locates the module without executing it, so it is safe to
# call at collection time; the real `import faiss` still happens lazily,
# at test-execution time, inside data.rag_index's own methods (its
# established lazy-import convention) when TestRealFaissRoundTrip's tests
# actually run. See
# docs/known_issues/lightgbm_faiss_libomp_collision_segfault.md.
_FAISS_INSTALLED = importlib.util.find_spec("faiss") is not None

# Real faiss must never load into a pytest worker process: once faiss's
# bundled libomp.dylib is in, a later real lightgbm train in the same process
# segfaults (Round 3 of the known-issues doc above). Root conftest.py's
# autouse _block_real_faiss_in_pytest_process makes `import faiss` fail in
# every normal test. The real-faiss test classes below
# (TestRealFaissRoundTrip, TestFaissThreadCapRegression) therefore only run
# inside one fresh child pytest process, which sets
# REAL_FAISS_SUBPROCESS_ENV=1; test_real_faiss_in_subprocess (at the bottom
# of this file) launches that child and fails unless every one of those tests
# passed there. In the parent process the classes are skipped here, so their
# bodies never run in-process.
_REAL_FAISS_SUBPROCESS_ENV = "STOCKPY_REAL_FAISS_SUBPROCESS"
_IN_REAL_FAISS_CHILD = os.environ.get(_REAL_FAISS_SUBPROCESS_ENV) == "1"
_REAL_FAISS_CHILD_ONLY = pytest.mark.skipif(
    not (_FAISS_INSTALLED and _IN_REAL_FAISS_CHILD),
    reason=(
        "faiss-cpu not installed in this environment"
        if not _FAISS_INSTALLED
        else "real-faiss test: runs only in the isolated subprocess (see test_real_faiss_in_subprocess)"
    ),
)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeRagStore:
    """In-memory stand-in for the ``HistoricalStore`` rag_indexed_docs API."""

    def __init__(self, documents):
        self._pending = {d["ingest_id"]: d for d in documents}
        self._indexed: dict = {}  # ingest_id -> (doc_hash, faiss_row) — insertion-ordered

    def get_unindexed_sentiment_documents(self, since):
        return [d for iid, d in self._pending.items() if iid not in self._indexed]

    def record_rag_indexed_doc(self, ingest_id, doc_hash, faiss_row, indexed_at=None):
        self._indexed[ingest_id] = (doc_hash, faiss_row)
        return True

    def get_rag_indexed_doc_count(self):
        return len(self._indexed)

    def get_oldest_rag_indexed_docs(self, n):
        # Insertion order == chronological order for this fake (deterministic,
        # unlike relying on real-clock ISO timestamps at test speed).
        items = list(self._indexed.items())[:n]
        return [(iid, meta[1]) for iid, meta in items]

    def delete_rag_indexed_docs(self, ingest_ids):
        for iid in ingest_ids:
            self._indexed.pop(iid, None)
        return True

    def get_sentiment_documents_by_ingest_ids(self, ingest_ids):
        return [self._pending[i] for i in ingest_ids if i in self._pending]


class FakeEmbeddingProvider:
    """Deterministic embed_texts(): looks up a fixed vector per text string."""

    def __init__(self, vector_by_text: dict, *, fail_on: set = frozenset()):
        self._vector_by_text = vector_by_text
        self._fail_on = fail_on
        self.calls: list = []

    def embed_texts(self, texts):
        self.calls.append(list(texts))
        assert len(texts) == 1, "DocumentVectorStore embeds one document at a time"
        text = texts[0]
        if text in self._fail_on:
            return None
        vec = self._vector_by_text.get(text)
        if vec is None:
            return None
        return [vec]


def _doc(ingest_id, text, symbol="AAPL", source="test_source", as_of="2026-07-01T12:00:00+00:00"):
    return {
        "ingest_id": ingest_id,
        "as_of": as_of,
        "trading_day": "2026-07-01",
        "symbol": symbol,
        "source_name": source,
        "text_content": text,
    }


# ---------------------------------------------------------------------------
# faiss unavailable -- forced import failure
# ---------------------------------------------------------------------------


@pytest.fixture
def force_faiss_unavailable(monkeypatch):
    """Force every ``import faiss`` to raise ImportError, regardless of
    whether faiss-cpu is actually installed in this venv -- a None entry in
    sys.modules makes the import statement itself fail."""
    monkeypatch.setitem(sys.modules, "faiss", None)
    yield


class TestFaissUnavailable:
    def test_faiss_available_reports_false(self, force_faiss_unavailable):
        assert _faiss_available() is False

    def test_index_new_documents_is_a_noop(self, force_faiss_unavailable, tmp_path):
        docs = [_doc(1, "doc one"), _doc(2, "doc two")]
        store = FakeRagStore(docs)
        provider = FakeEmbeddingProvider({"doc one": [1.0, 0.0], "doc two": [0.0, 1.0]})
        vs = DocumentVectorStore(
            index_path=str(tmp_path / "index.faiss"),
            store=store,
            embedding_provider=provider,
        )

        from datetime import datetime, timezone

        count = vs.index_new_documents(since=datetime(2020, 1, 1, tzinfo=timezone.utc))

        assert count == 0
        assert provider.calls == []  # never even reached the embedding call
        assert store.get_rag_indexed_doc_count() == 0

    def test_search_returns_empty_list(self, force_faiss_unavailable, tmp_path):
        store = FakeRagStore([])
        vs = DocumentVectorStore(index_path=str(tmp_path / "index.faiss"), store=store)

        results = vs.search([1.0, 0.0, 0.0], k=5)

        assert results == []

    def test_search_with_empty_query_never_raises(self, force_faiss_unavailable, tmp_path):
        vs = DocumentVectorStore(index_path=str(tmp_path / "index.faiss"))
        assert vs.search([], k=5) == []
        assert vs.search(None, k=5) == []


class TestNeverRaisesOnBadInputRegardlessOfFaiss:
    def test_search_empty_query_no_faiss_check_needed(self, tmp_path):
        vs = DocumentVectorStore(index_path=str(tmp_path / "index.faiss"))
        assert vs.search([], k=5) == []

    def test_doc_hash_is_stable_and_never_raises(self):
        h1 = _doc_hash("hello world")
        h2 = _doc_hash("hello world")
        h3 = _doc_hash("different text")
        assert h1 == h2
        assert h1 != h3
        assert _doc_hash("") is not None
        assert _doc_hash(None) is not None  # coerced via `or ""` internally


# ---------------------------------------------------------------------------
# Real faiss round-trip (only runs when faiss-cpu is actually installed)
# ---------------------------------------------------------------------------


@_REAL_FAISS_CHILD_ONLY
class TestRealFaissRoundTrip:
    def test_index_and_search_round_trip(self, tmp_path):
        docs = [
            _doc(1, "doc-a", symbol="AAPL"),
            _doc(2, "doc-b", symbol="MSFT"),
            _doc(3, "doc-c", symbol="TSLA"),
        ]
        store = FakeRagStore(docs)
        provider = FakeEmbeddingProvider(
            {
                "doc-a": [1.0, 0.0, 0.0, 0.0],
                "doc-b": [0.0, 1.0, 0.0, 0.0],
                "doc-c": [0.0, 0.0, 1.0, 0.0],
            }
        )
        vs = DocumentVectorStore(
            index_path=str(tmp_path / "index.faiss"),
            store=store,
            embedding_provider=provider,
        )

        from datetime import datetime, timezone

        count = vs.index_new_documents(since=datetime(2020, 1, 1, tzinfo=timezone.utc))

        assert count == 3
        assert store.get_rag_indexed_doc_count() == 3

        # Query near doc-a's vector -- nearest neighbor must be ingest_id=1 / AAPL.
        results = vs.search([0.9, 0.05, 0.0, 0.0], k=1)
        assert len(results) == 1
        assert isinstance(results[0], IndexedDocument)
        assert results[0].ingest_id == 1
        assert results[0].symbol == "AAPL"

        # A second call with no new pending documents indexes nothing more.
        count2 = vs.index_new_documents(since=datetime(2020, 1, 1, tzinfo=timezone.utc))
        assert count2 == 0

    def test_persistence_across_instances(self, tmp_path):
        index_path = str(tmp_path / "index.faiss")
        docs = [_doc(10, "persisted-doc", symbol="NVDA")]
        store = FakeRagStore(docs)
        provider = FakeEmbeddingProvider({"persisted-doc": [1.0, 0.0]})

        vs1 = DocumentVectorStore(index_path=index_path, store=store, embedding_provider=provider)
        from datetime import datetime, timezone

        assert vs1.index_new_documents(since=datetime(2020, 1, 1, tzinfo=timezone.utc)) == 1

        # A fresh instance pointed at the same path (and the same store, so
        # metadata hydration still works) must load the persisted index from
        # disk and be able to search it immediately.
        vs2 = DocumentVectorStore(index_path=index_path, store=store)
        results = vs2.search([1.0, 0.0], k=1)
        assert len(results) == 1
        assert results[0].ingest_id == 10
        assert results[0].symbol == "NVDA"

    def test_best_effort_skips_bad_document_continues_batch(self, tmp_path):
        docs = [_doc(1, "good-doc"), _doc(2, "bad-doc"), _doc(3, "another-good-doc")]
        store = FakeRagStore(docs)
        provider = FakeEmbeddingProvider(
            {"good-doc": [1.0, 0.0], "another-good-doc": [0.0, 1.0]},
            fail_on={"bad-doc"},
        )
        vs = DocumentVectorStore(
            index_path=str(tmp_path / "index.faiss"), store=store, embedding_provider=provider
        )

        from datetime import datetime, timezone

        count = vs.index_new_documents(since=datetime(2020, 1, 1, tzinfo=timezone.utc))

        # Only the 2 embeddable documents were indexed; the batch was not aborted.
        assert count == 2
        assert store.get_rag_indexed_doc_count() == 2
        assert 2 not in store._indexed  # the failed doc was never recorded

    def test_no_embedding_provider_is_a_noop(self, tmp_path):
        docs = [_doc(1, "doc-a")]
        store = FakeRagStore(docs)
        vs = DocumentVectorStore(
            index_path=str(tmp_path / "index.faiss"), store=store, embedding_provider=None
        )
        # Force resolution to fail (no real provider configured in test env).
        vs._embedding_provider = None

        from datetime import datetime, timezone
        from unittest.mock import patch

        with patch("llm.router.get_embedding_provider", return_value=None):
            count = vs.index_new_documents(since=datetime(2020, 1, 1, tzinfo=timezone.utc))

        assert count == 0
        assert store.get_rag_indexed_doc_count() == 0

    def test_eviction_respects_max_documents(self, tmp_path, monkeypatch):
        from settings import settings

        monkeypatch.setattr(settings, "RAG_INDEX_MAX_DOCUMENTS", 2)

        docs = [_doc(i, f"doc-{i}") for i in range(1, 5)]  # 4 documents, cap of 2
        store = FakeRagStore(docs)
        vector_map = {f"doc-{i}": [float(i), 0.0, 0.0] for i in range(1, 5)}
        provider = FakeEmbeddingProvider(vector_map)
        vs = DocumentVectorStore(
            index_path=str(tmp_path / "index.faiss"), store=store, embedding_provider=provider
        )

        from datetime import datetime, timezone

        count = vs.index_new_documents(since=datetime(2020, 1, 1, tzinfo=timezone.utc))

        assert count == 4
        # Eviction must bring the tracked count back down to the cap.
        assert store.get_rag_indexed_doc_count() == 2
        # FIFO: the oldest ingest_ids (1, 2) were evicted; 3 and 4 remain.
        remaining_ids = set(store._indexed.keys())
        assert remaining_ids == {3, 4}
        # The FAISS index itself must also have shrunk to match.
        assert vs._index.ntotal == 2

    def test_search_dimension_mismatch_returns_empty(self, tmp_path):
        docs = [_doc(1, "doc-a")]
        store = FakeRagStore(docs)
        provider = FakeEmbeddingProvider({"doc-a": [1.0, 0.0, 0.0]})  # 3-dim
        vs = DocumentVectorStore(
            index_path=str(tmp_path / "index.faiss"), store=store, embedding_provider=provider
        )
        from datetime import datetime, timezone

        vs.index_new_documents(since=datetime(2020, 1, 1, tzinfo=timezone.utc))

        # Query with a mismatched dimensionality (2-dim vs. the 3-dim index).
        results = vs.search([1.0, 0.0], k=1)
        assert results == []


@_REAL_FAISS_CHILD_ONLY
class TestFaissThreadCapRegression:
    """Direct, mock-based guard for the Round 2 deadlock fix in
    ``docs/known_issues/lightgbm_faiss_libomp_collision_segfault.md``.

    ``TestRealFaissRoundTrip`` above exercises real faiss end-to-end and
    would in principle catch a regression here too -- but only when this
    FILE runs downstream of a real (non-mocked) lightgbm unpickle in the
    SAME process (as it does in the full suite, via
    ``test_advisory_pause_gate.py``'s exercise of
    ``ml.meta_bootstrap.bootstrap_meta_registry()``). Run this file alone,
    as a developer iterating on ``data/rag_index.py`` normally would, and
    that process history doesn't exist -- a regression that reintroduced
    the deadlock would pass ``pytest tests/test_rag_index.py`` cleanly and
    only hang hours later in a full CI run. These tests assert the actual
    mechanism directly (``faiss.omp_set_num_threads`` gets called, exactly
    once per process) so a regression is caught locally and immediately,
    independent of what else has run in the process.
    """

    def setup_method(self):
        # The guard flag is module-level and shared across the whole test
        # session; reset it so each test observes a fresh "never capped yet"
        # process, rather than inheriting state from whichever test using
        # DocumentVectorStore ran first (import order in a full run is not
        # guaranteed, and _faiss_threads_capped is deliberately sticky in
        # production for the reason described in _cap_faiss_threads' own
        # docstring).
        import data.rag_index as rag_index_module

        rag_index_module._faiss_threads_capped = False

    def teardown_method(self):
        import data.rag_index as rag_index_module

        rag_index_module._faiss_threads_capped = False

    def test_get_or_create_index_caps_faiss_threads(self, tmp_path):
        from unittest.mock import patch

        docs = [_doc(1, "doc-a")]
        store = FakeRagStore(docs)
        provider = FakeEmbeddingProvider({"doc-a": [1.0, 0.0, 0.0]})
        vs = DocumentVectorStore(
            index_path=str(tmp_path / "index.faiss"), store=store, embedding_provider=provider
        )

        import faiss

        from datetime import datetime, timezone

        with patch.object(faiss, "omp_set_num_threads") as mock_cap:
            vs.index_new_documents(since=datetime(2020, 1, 1, tzinfo=timezone.utc))

        mock_cap.assert_called_once_with(1)

    def test_thread_cap_is_idempotent_across_calls(self, tmp_path):
        """A second DocumentVectorStore in the same process must not
        re-invoke omp_set_num_threads -- the guard flag is process-lifetime,
        not per-instance (mirrors production: one process runs many cycles)."""
        from unittest.mock import patch

        import faiss

        from datetime import datetime, timezone

        docs = [_doc(1, "doc-a")]

        with patch.object(faiss, "omp_set_num_threads") as mock_cap:
            store1 = FakeRagStore(docs)
            provider1 = FakeEmbeddingProvider({"doc-a": [1.0, 0.0, 0.0]})
            vs1 = DocumentVectorStore(
                index_path=str(tmp_path / "index1.faiss"), store=store1, embedding_provider=provider1
            )
            vs1.index_new_documents(since=datetime(2020, 1, 1, tzinfo=timezone.utc))

            store2 = FakeRagStore(docs)
            provider2 = FakeEmbeddingProvider({"doc-a": [1.0, 0.0, 0.0]})
            vs2 = DocumentVectorStore(
                index_path=str(tmp_path / "index2.faiss"), store=store2, embedding_provider=provider2
            )
            vs2.index_new_documents(since=datetime(2020, 1, 1, tzinfo=timezone.utc))

        mock_cap.assert_called_once_with(1)

    def test_thread_cap_failure_does_not_abort_indexing(self, tmp_path):
        """CONSTRAINT #6: a capping failure must never be the reason RAG
        indexing itself fails."""
        from unittest.mock import patch

        import faiss

        from datetime import datetime, timezone

        docs = [_doc(1, "doc-a")]
        store = FakeRagStore(docs)
        provider = FakeEmbeddingProvider({"doc-a": [1.0, 0.0, 0.0]})
        vs = DocumentVectorStore(
            index_path=str(tmp_path / "index.faiss"), store=store, embedding_provider=provider
        )

        with patch.object(faiss, "omp_set_num_threads", side_effect=RuntimeError("boom")):
            count = vs.index_new_documents(since=datetime(2020, 1, 1, tzinfo=timezone.utc))

        assert count == 1
        assert store.get_rag_indexed_doc_count() == 1


# ---------------------------------------------------------------------------
# Subprocess runner for the real-faiss classes above
# ---------------------------------------------------------------------------

_REAL_FAISS_CLASSES = (TestRealFaissRoundTrip, TestFaissThreadCapRegression)
_REAL_FAISS_NODE_IDS = sorted(
    f"{cls.__name__}::{name}"
    for cls in _REAL_FAISS_CLASSES
    for name in vars(cls)
    if name.startswith("test_") and callable(getattr(cls, name))
)
_REAL_FAISS_CHILD_TIMEOUT_SECONDS = 600


@pytest.fixture(scope="module")
def real_faiss_child_results(tmp_path_factory):
    """Run every real-faiss test once, in one fresh child pytest process.

    Returns ``{"Class::test_name": outcome}`` parsed from the child's JUnit
    XML report, plus the child's exit code and output for failure messages.
    """
    import xml.etree.ElementTree as ET
    from pathlib import Path

    this_file = Path(__file__).resolve()
    repo_root = this_file.parent.parent
    junit = tmp_path_factory.mktemp("real_faiss_child") / "junit.xml"
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        *[f"{this_file}::{cls.__name__}" for cls in _REAL_FAISS_CLASSES],
        "-q",
        "-p",
        "no:xdist",
        "-p",
        "no:randomly",
        "-p",
        "no:cacheprovider",
        f"--junitxml={junit}",
    ]
    env = dict(os.environ)
    env[_REAL_FAISS_SUBPROCESS_ENV] = "1"
    env["NO_VENV_REEXEC"] = "1"
    # Don't let the child think it is an xdist worker of the parent run.
    for key in (
        "PYTEST_XDIST_WORKER",
        "PYTEST_XDIST_WORKER_COUNT",
        "PYTEST_XDIST_TESTRUNUID",
        "PYTEST_CURRENT_TEST",
        "PYTEST_ADDOPTS",
    ):
        env.pop(key, None)
    proc = subprocess.run(
        cmd,
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
        timeout=_REAL_FAISS_CHILD_TIMEOUT_SECONDS,
    )
    output = (
        f"child exit code {proc.returncode}\n--- stdout ---\n{proc.stdout[-8000:]}"
        f"\n--- stderr ---\n{proc.stderr[-4000:]}"
    )

    results: dict = {}
    if junit.exists():
        for case in ET.parse(junit).getroot().iter("testcase"):
            key = f"{case.get('classname', '').rsplit('.', 1)[-1]}::{case.get('name')}"
            if case.find("failure") is not None or case.find("error") is not None:
                results[key] = "failed"
            elif case.find("skipped") is not None:
                results[key] = "skipped"
            else:
                results[key] = "passed"
    return {"results": results, "returncode": proc.returncode, "output": output}


@pytest.mark.skipif(not _FAISS_INSTALLED, reason="faiss-cpu not installed in this environment")
@pytest.mark.skipif(_IN_REAL_FAISS_CHILD, reason="runner only; the child runs the real tests directly")
@pytest.mark.xdist_group("real_faiss_subprocess")
@pytest.mark.parametrize("node_id", _REAL_FAISS_NODE_IDS)
def test_real_faiss_in_subprocess(node_id, real_faiss_child_results):
    """Each real-faiss test must have PASSED (not skipped, not failed) in the
    isolated child process. Same test bodies and assertions as before; they
    just run in a process where lightgbm never loads."""
    outcome = real_faiss_child_results["results"].get(node_id)
    assert outcome == "passed", (
        f"{node_id} outcome in the real-faiss subprocess: {outcome!r}\n"
        f"{real_faiss_child_results['output']}"
    )


@pytest.mark.skipif(not _FAISS_INSTALLED, reason="faiss-cpu not installed in this environment")
@pytest.mark.skipif(_IN_REAL_FAISS_CHILD, reason="runner only")
@pytest.mark.xdist_group("real_faiss_subprocess")
def test_real_faiss_subprocess_ran_exactly_the_expected_tests(real_faiss_child_results):
    """The child ran exactly the real-faiss tests (none missing, none extra)
    and exited 0 -- so a test that silently failed to collect can't pass as
    merely absent."""
    got = sorted(real_faiss_child_results["results"])
    assert got == _REAL_FAISS_NODE_IDS, real_faiss_child_results["output"]
    assert real_faiss_child_results["returncode"] == 0, real_faiss_child_results["output"]


def test_real_faiss_is_blocked_in_this_process():
    """conftest's autouse guard is active: ``import faiss`` fails in a normal
    pytest process, so no test can load faiss's libomp next to lightgbm's."""
    if _IN_REAL_FAISS_CHILD:
        pytest.skip("the isolated child is the one place real faiss may load")
    assert sys.modules.get("faiss", "absent") is None
    with pytest.raises(ImportError):
        import faiss  # noqa: F401
    assert _faiss_available() is False


@pytest.mark.repo_guard
def test_no_test_module_imports_faiss_outside_the_subprocess_classes():
    """AST guard: the only faiss imports under tests/ are inside this file's
    real-faiss classes (which run in the child) and the blocked-import check
    above. A new real-faiss test elsewhere would otherwise hit the conftest
    block and silently test the no-faiss path instead."""
    import ast
    from pathlib import Path

    tests_dir = Path(__file__).resolve().parent
    this_file = Path(__file__).resolve()
    allowed_owners = {cls.__name__ for cls in _REAL_FAISS_CLASSES} | {
        "test_real_faiss_is_blocked_in_this_process"
    }
    offenders = []
    for path in sorted(tests_dir.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        parents: dict = {}
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                parents[child] = node
        for node in ast.walk(tree):
            names: list = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            elif (
                isinstance(node, ast.Call)
                and getattr(node.func, "attr", getattr(node.func, "id", None))
                in {"import_module", "__import__"}
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                names = [node.args[0].value]
            if not any(n == "faiss" or n.startswith("faiss.") for n in names):
                continue
            owners = set()
            parent = parents.get(node)
            while parent is not None:
                if isinstance(parent, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    owners.add(parent.name)
                parent = parents.get(parent)
            if path.resolve() == this_file and owners & allowed_owners:
                continue
            offenders.append(f"{path.relative_to(tests_dir)}:{node.lineno}")
    assert offenders == [], (
        "faiss imported outside the subprocess-only real-faiss classes: "
        f"{offenders}. Put real-faiss tests in those classes so they run in "
        "the isolated child (see _REAL_FAISS_CHILD_ONLY)."
    )


# ---------------------------------------------------------------------------
# Bug sweep 2026-11 (data layer, P7): DB "indexed" markers vs the on-disk index.
# A fake in-memory ``faiss`` module (installed into sys.modules for one test
# only) stands in for faiss-cpu, which is not installed / not loadable here.
# docs/known_issues/data_sweep_paper_rag_jules_2026_11.md
# ---------------------------------------------------------------------------


class _FakeIDMapIndex:
    def __init__(self, d):
        self.d = d
        self._vecs: dict = {}

    @property
    def ntotal(self):
        return len(self._vecs)

    def add_with_ids(self, x, ids):
        for row, iid in zip(x, ids):
            self._vecs[int(iid)] = [float(v) for v in row]

    def remove_ids(self, ids):
        n = 0
        for iid in ids:
            n += self._vecs.pop(int(iid), None) is not None
        return n

    def search(self, x, k):
        q = [float(v) for v in x[0]]
        scored = sorted(
            ((sum(a * b for a, b in zip(q, v)), iid) for iid, v in self._vecs.items()),
            reverse=True,
        )[:k]
        return [[s for s, _ in scored]], [[iid for _, iid in scored]]


def _make_fake_faiss(write_hook=None):
    import json
    import types

    mod = types.ModuleType("faiss")
    mod.writes = []

    def IndexFlatIP(d):
        return d

    def IndexIDMap(base):
        return _FakeIDMapIndex(base)

    def write_index(index, path):
        mod.writes.append(path)
        payload = json.dumps({"d": index.d, "vecs": {str(k): v for k, v in index._vecs.items()}})
        if write_hook is not None:
            write_hook(path, payload)
            return
        with open(path, "w") as fh:
            fh.write(payload)

    def read_index(path):
        with open(path) as fh:
            data = json.loads(fh.read())  # raises on a corrupt file
        idx = _FakeIDMapIndex(int(data["d"]))
        idx._vecs = {int(k): v for k, v in data["vecs"].items()}
        return idx

    mod.IndexFlatIP = IndexFlatIP
    mod.IndexIDMap = IndexIDMap
    mod.write_index = write_index
    mod.read_index = read_index
    mod.omp_set_num_threads = lambda n: None
    return mod


@pytest.fixture
def fake_faiss(monkeypatch):
    mod = _make_fake_faiss()
    monkeypatch.setitem(sys.modules, "faiss", mod)
    return mod



def _since():
    from datetime import datetime, timezone
    return datetime(2020, 1, 1, tzinfo=timezone.utc)


_VECS = {"doc-a": [1.0, 0.0, 0.0], "doc-b": [0.0, 1.0, 0.0]}


class TestIndexMarkersMatchTheOnDiskIndex:
    def test_failed_index_write_records_no_indexed_rows(self, monkeypatch, tmp_path):
        """A failed index write used to leave every document of the batch
        marked indexed in the DB while missing from the index file."""
        def boom(path, payload):
            raise OSError("disk full")

        monkeypatch.setitem(sys.modules, "faiss", _make_fake_faiss(write_hook=boom))
        store = FakeRagStore([_doc(1, "doc-a"), _doc(2, "doc-b")])
        vs = DocumentVectorStore(
            index_path=str(tmp_path / "index.faiss"), store=store,
            embedding_provider=FakeEmbeddingProvider(_VECS),
        )
        assert vs.index_new_documents(since=_since()) == 0
        assert store.get_rag_indexed_doc_count() == 0

        # Once the write works, the same documents are indexed and searchable.
        monkeypatch.setitem(sys.modules, "faiss", _make_fake_faiss())
        vs2 = DocumentVectorStore(
            index_path=str(tmp_path / "index.faiss"), store=store,
            embedding_provider=FakeEmbeddingProvider(_VECS),
        )
        assert vs2.index_new_documents(since=_since()) == 2
        assert store.get_rag_indexed_doc_count() == 2
        fresh = DocumentVectorStore(index_path=str(tmp_path / "index.faiss"), store=store)
        assert [d.ingest_id for d in fresh.search([1.0, 0.0, 0.0], k=1)] == [1]

    def test_index_write_is_atomic(self, monkeypatch, tmp_path):
        """The index is written to a temp file in the same directory and
        os.replace'd in, so a write that dies half-way never truncates the
        existing good index."""
        index_path = tmp_path / "index.faiss"
        mod = _make_fake_faiss()
        monkeypatch.setitem(sys.modules, "faiss", mod)
        store = FakeRagStore([_doc(1, "doc-a")])
        vs = DocumentVectorStore(
            index_path=str(index_path), store=store,
            embedding_provider=FakeEmbeddingProvider(_VECS),
        )
        assert vs.index_new_documents(since=_since()) == 1
        assert mod.writes and all(w != str(index_path) for w in mod.writes)
        assert all(os.path.dirname(w) == str(tmp_path) for w in mod.writes)
        good = index_path.read_text()

        def half_write(path, payload):
            with open(path, "w") as fh:
                fh.write(payload[:5])
            raise OSError("killed mid-write")

        monkeypatch.setitem(sys.modules, "faiss", _make_fake_faiss(write_hook=half_write))
        store._pending[2] = _doc(2, "doc-b")
        vs2 = DocumentVectorStore(
            index_path=str(index_path), store=store,
            embedding_provider=FakeEmbeddingProvider(_VECS),
        )
        assert vs2.index_new_documents(since=_since()) == 0
        assert index_path.read_text() == good
        assert sorted(store._indexed) == [1]
        assert [p.name for p in tmp_path.iterdir()] == ["index.faiss"]  # no temp left

    def test_unreadable_index_clears_markers_so_documents_are_reindexed(self, fake_faiss, tmp_path):
        """A corrupt index file used to make the next load start an empty
        index while every DB row stayed "indexed", so those documents were
        never searchable again."""
        index_path = tmp_path / "index.faiss"
        store = FakeRagStore([_doc(1, "doc-a"), _doc(2, "doc-b")])
        vs = DocumentVectorStore(
            index_path=str(index_path), store=store,
            embedding_provider=FakeEmbeddingProvider(_VECS),
        )
        assert vs.index_new_documents(since=_since()) == 2
        index_path.write_text("not an index")  # corrupted on disk

        vs2 = DocumentVectorStore(
            index_path=str(index_path), store=store,
            embedding_provider=FakeEmbeddingProvider(_VECS),
        )
        assert vs2.index_new_documents(since=_since()) == 2
        assert store.get_rag_indexed_doc_count() == 2
        fresh = DocumentVectorStore(index_path=str(index_path), store=store)
        assert [d.ingest_id for d in fresh.search([0.0, 1.0, 0.0], k=1)] == [2]

    def test_missing_index_file_with_marked_rows_reindexes(self, fake_faiss, tmp_path):
        index_path = tmp_path / "index.faiss"
        store = FakeRagStore([_doc(1, "doc-a")])
        vs = DocumentVectorStore(
            index_path=str(index_path), store=store,
            embedding_provider=FakeEmbeddingProvider(_VECS),
        )
        assert vs.index_new_documents(since=_since()) == 1
        index_path.unlink()

        vs2 = DocumentVectorStore(
            index_path=str(index_path), store=store,
            embedding_provider=FakeEmbeddingProvider(_VECS),
        )
        assert vs2.index_new_documents(since=_since()) == 1
        assert index_path.exists()
