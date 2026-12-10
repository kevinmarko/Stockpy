"""
data/rag_index.py — Embedded FAISS Vector Store (Phase 2 PR3)
================================================================
Indexes the ALREADY-INGESTED sentiment corpus
(``sentiment_ingestion_audit`` — see ``data/historical_store.py`` and
``data/sentiment_sources.py``) into a local, embedded FAISS index so
:mod:`engine.portfolio_context` can retrieve relevant documents for a
portfolio-context note. This is deliberately NOT a second ingestion
pipeline — it only reads rows another module already wrote.

Design decision: embedded FAISS, not a server-mode vector DB
--------------------------------------------------------------
This is a single-operator desktop app; a Qdrant/Docker-style server-mode
vector database is the wrong fit. ``faiss-cpu`` (an embedded, in-process
library) plus a plain SQLite side-table (``rag_indexed_docs`` in
``data/historical_store.py``) for metadata tracking mirrors this
codebase's existing opt-in-heavy-dependency precedent (see ``requirements-optional.txt``):
listed only in ``requirements-optional.txt``, lazy-imported INSIDE every
method (not at module top) so this module stays importable — and the
whole RAG feature stays a no-op — when ``faiss-cpu`` isn't installed.

Persistence
-----------
The FAISS index is persisted to ``output/rag_index/index.faiss``. A
``faiss.IndexIDMap`` wraps a cosine-similarity ``faiss.IndexFlatIP``
(vectors are L2-normalized before insertion, so inner product ==
cosine similarity); the ID assigned to each vector is the document's
own ``sentiment_ingestion_audit.ingest_id``, which lets
:meth:`DocumentVectorStore.search` map a FAISS result directly back to
its source row without an extra lookup, and lets
:meth:`DocumentVectorStore._evict_if_needed` remove specific vectors by
ID (``IndexIDMap.remove_ids``) for FIFO eviction against
``settings.RAG_INDEX_MAX_DOCUMENTS``.

Resilience (CONSTRAINT #6)
---------------------------
Every public method wraps its body in try/except. A missing ``faiss``
install, a corrupt on-disk index, an embedding-provider failure, or any
per-document error degrades to a logged WARNING and a safe empty/zero
return — never raises, never aborts an in-progress batch for one bad
document.
"""

from __future__ import annotations

import hashlib
import logging
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from settings import settings

logger = logging.getLogger(__name__)

# Resolved from settings.OUTPUT_DIR (settings.LOCAL_DATA_ROOT / "output" by
# default) rather than a CWD-relative os.path.join("output", ...) literal.
# faiss.read_index/write_index and os.path.exists/os.makedirs all want a
# plain string, hence the str() cast.
_DEFAULT_INDEX_PATH = str(settings.OUTPUT_DIR / "rag_index" / "index.faiss")

# faiss's OpenMP thread pool is capped to 1 thread the first time real faiss
# work happens in this process — see ``_cap_faiss_threads()`` below for the
# full rationale (a genuine deadlock, not a performance tuning choice).
_faiss_threads_capped = False


def _cap_faiss_threads(faiss_module: Any) -> None:
    """Force ``faiss``'s internal OpenMP thread pool to exactly one thread.

    Fixes a real deadlock (docs/known_issues/lightgbm_faiss_libomp_collision_segfault.md's
    "Round 2" deadlock addendum), not a performance tuning choice.

    Root cause: this venv carries THREE independently-compiled copies of
    ``libomp.dylib`` -- Homebrew's (what ``lightgbm``'s native extension
    resolves via ``@rpath``), and faiss's and scikit-learn's own bundled
    copies -- none sharing an install name, so dyld treats them as distinct
    images once more than one is loaded into the same process (see that
    doc's `otool -L` evidence). The doc's existing fix addressed one
    manifestation of this (a SEGFAULT, from `tests/test_rag_index.py`
    eagerly `import faiss`-ing at module scope during pytest collection,
    before any test ran). This addresses a SECOND, distinct manifestation:
    a DEADLOCK, confirmed via a step-by-step isolated repro
    (``bootstrap_meta_registry()`` -- a real, non-mocked ``lightgbm.Booster``
    unpickle, exactly this codebase's own documented trigger -- followed by
    real (lazy, exactly as this module already does it) faiss usage) that
    the plain "import order" theory the existing doc's fix relies on does
    NOT fully explain: `import faiss`, `IndexFlatIP` construction, and three
    `add_with_ids` calls all completed instantly regardless of what ran
    before them, but the FIRST real `Index.search()` call -- which is where
    faiss actually enters its parallel, OpenMP-threaded distance-computation
    code path, unlike construction/insertion of a handful of vectors --
    deadlocks with 0% CPU (a genuine blocked wait, not a spin), reproduced
    2/2 unfixed and 0/2 with this fix across repeated runs. Import order
    alone therefore is not a sufficient guarantee: which OpenMP thread pool
    actually gets *initialized* (lazily, on first real parallel region
    entry) matters, not merely which `.dylib` got mapped into memory first
    -- so this codebase's "production was never actually exposed" reasoning
    (import order alone) is not by itself sufficient; capping the thread
    pool removes faiss's side of the collision unconditionally, regardless
    of what else has run in the process, which import-order reasoning
    alone cannot guarantee.

    ``faiss.omp_set_num_threads(1)`` (FAISS's own public API) rather than
    the standard ``OMP_NUM_THREADS``/``KMP_DUPLICATE_LIB_OK`` environment
    variables verified during this investigation: an env var is a blanket,
    process-wide hammer that would also cap lightgbm's/numpy's/scikit-learn's
    own OpenMP parallelism for the ENTIRE process, whereas this call scopes
    the change to faiss's own thread pool alone. Zero real cost here: this
    module's corpus is a single operator's sentiment-document archive (low
    hundreds to low thousands of vectors, see ``settings.RAG_INDEX_MAX_DOCUMENTS``),
    nowhere near the scale where FAISS's OpenMP parallelism would matter
    even if it worked.

    Applied in ``_get_or_create_index()`` -- the single choke point every
    real search/add code path in this class reaches before touching faiss
    (confirmed: neither ``search()`` nor ``index_new_documents()`` calls a
    faiss operation without first obtaining ``idx`` from this method).
    Guarded by a module-level flag so repeat calls (a fresh
    ``DocumentVectorStore`` instance, a later cycle) are a cheap no-op
    rather than a redundant real call; ``except Exception`` because a
    thread-count-capping failure must never be the reason RAG indexing
    itself fails (CONSTRAINT #6) -- worst case, the pre-existing deadlock
    risk simply isn't mitigated for that one call.
    """
    global _faiss_threads_capped
    if _faiss_threads_capped:
        return
    try:
        faiss_module.omp_set_num_threads(1)
    except Exception as exc:
        logger.debug("DocumentVectorStore: faiss.omp_set_num_threads(1) failed: %s", exc)
    _faiss_threads_capped = True


@dataclass(frozen=True)
class IndexedDocument:
    """One retrieved document, hydrated from ``sentiment_ingestion_audit``."""

    ingest_id: int
    symbol: str
    source: str
    text: str
    as_of: str
    score: float


def _doc_hash(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _faiss_available() -> bool:
    """True iff ``faiss`` can be imported. Never raises."""
    try:
        import faiss  # noqa: F401,PLC0415
        return True
    except Exception:
        return False


class DocumentVectorStore:
    """Embedded FAISS-backed vector store over the sentiment ingestion corpus.

    Every method lazy-imports ``faiss`` internally and degrades gracefully
    (no-op / ``0`` / ``[]`` / ``None``) when the package is unavailable —
    this class is always constructible and always importable regardless of
    whether ``faiss-cpu`` is installed.
    """

    def __init__(
        self,
        *,
        index_path: str = _DEFAULT_INDEX_PATH,
        store: Optional[Any] = None,
        embedding_provider: Optional[Any] = None,
    ) -> None:
        self._index_path = index_path
        self._store = store
        self._embedding_provider = embedding_provider
        self._index: Optional[Any] = None  # faiss.IndexIDMap, lazily created/loaded
        # True once the on-disk index was looked for and found missing or
        # unreadable (markers already cleared): don't re-read it per document.
        self._disk_index_unusable = False

    # ─────────────────────────────────────────────────────────────────────
    # Dependency resolution
    # ─────────────────────────────────────────────────────────────────────

    def _resolve_store(self) -> Any:
        if self._store is not None:
            return self._store
        from data.historical_store import HistoricalStore  # noqa: PLC0415
        self._store = HistoricalStore()
        return self._store

    def _resolve_embedding_provider(self) -> Optional[Any]:
        if self._embedding_provider is not None:
            return self._embedding_provider
        try:
            from llm.router import get_embedding_provider  # noqa: PLC0415
            return get_embedding_provider()
        except Exception as exc:
            logger.debug("DocumentVectorStore: could not resolve embedding provider: %s", exc)
            return None

    # ─────────────────────────────────────────────────────────────────────
    # Index load/save/create
    # ─────────────────────────────────────────────────────────────────────

    def _load_existing_index(self, store: Optional[Any] = None) -> Optional[Any]:
        """Load the on-disk index into ``self._index`` if it is not loaded yet.

        The DB's ``rag_indexed_docs`` rows are only true while the index file
        holds those vectors. When the file is missing or unreadable, the rows
        are cleared (bug sweep 2026-11, P7) so the documents are re-indexed
        on the next :meth:`index_new_documents` -- otherwise a corrupt file
        made every later load start an empty index while every row stayed
        "indexed", and those documents were never searchable again.
        """
        import faiss  # noqa: PLC0415

        _cap_faiss_threads(faiss)

        if self._index is not None:
            return self._index
        if self._disk_index_unusable:
            return None

        if os.path.exists(self._index_path):
            try:
                self._index = faiss.read_index(self._index_path)
                logger.debug(
                    "DocumentVectorStore: loaded existing index from %s (%d vectors).",
                    self._index_path, self._index.ntotal,
                )
                return self._index
            except Exception as exc:
                logger.warning(
                    "DocumentVectorStore: failed to read existing index at %s (%s); "
                    "clearing its indexed-document markers so they are re-indexed.",
                    self._index_path, exc,
                )
        self._clear_indexed_markers(store)
        self._disk_index_unusable = True
        return None

    def _clear_indexed_markers(self, store: Optional[Any]) -> None:
        """Delete every ``rag_indexed_docs`` row (there is no index holding
        them). Never raises."""
        try:
            store = store if store is not None else self._resolve_store()
            count = int(store.get_rag_indexed_doc_count() or 0)
            if count <= 0:
                return
            rows = store.get_oldest_rag_indexed_docs(count)
            ids = [int(r[0]) for r in rows]
            if ids and store.delete_rag_indexed_docs(ids):
                logger.warning(
                    "DocumentVectorStore: no usable index at %s; cleared %d "
                    "indexed-document markers so they are re-indexed.",
                    self._index_path, len(ids),
                )
        except Exception as exc:
            logger.warning("DocumentVectorStore: could not clear indexed markers: %s", exc)

    def _get_or_create_index(self, dim: int, store: Optional[Any] = None) -> Optional[Any]:
        """Return the live ``faiss.IndexIDMap``, loading from disk or creating fresh.

        Returns ``None`` when ``faiss`` is unavailable (checked by the
        caller first in every public method, but re-checked here too since
        this is also reachable from :meth:`search`).
        """
        import faiss  # noqa: PLC0415

        if self._load_existing_index(store) is not None:
            return self._index

        base = faiss.IndexFlatIP(dim)
        self._index = faiss.IndexIDMap(base)
        return self._index

    def _save_index(self) -> bool:
        """Persist the index atomically (temp file in the same directory, then
        ``os.replace``), so a crash or failed write never leaves a truncated
        index at the final path. Returns ``True`` only once the file is in
        place. Never raises."""
        import faiss  # noqa: PLC0415

        if self._index is None:
            return False
        directory = os.path.dirname(self._index_path) or "."
        tmp_path = None
        try:
            os.makedirs(directory, exist_ok=True)
            tmp_path = os.path.join(
                directory,
                f".{os.path.basename(self._index_path)}.{os.getpid()}.{uuid.uuid4().hex}.tmp",
            )
            faiss.write_index(self._index, tmp_path)
            os.replace(tmp_path, self._index_path)
            tmp_path = None
            self._disk_index_unusable = False
            return True
        except Exception as exc:
            logger.warning("DocumentVectorStore: failed to persist index: %s", exc)
            return False
        finally:
            if tmp_path is not None:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    @staticmethod
    def _normalize(vec: List[float]):
        import numpy as np  # noqa: PLC0415

        arr = np.asarray(vec, dtype="float32")
        norm = float(np.linalg.norm(arr))
        if norm > 0:
            arr = arr / norm
        return arr

    # ─────────────────────────────────────────────────────────────────────
    # Public API
    # ─────────────────────────────────────────────────────────────────────

    def index_new_documents(self, since: datetime) -> int:
        """Embed and index every unindexed ``sentiment_ingestion_audit`` row
        published at/after ``since``.

        Best-effort PER DOCUMENT: any single embedding or index-insertion
        failure is logged and that document is skipped — it never aborts
        the rest of the batch. Applies FIFO eviction against
        ``settings.RAG_INDEX_MAX_DOCUMENTS`` after indexing. Returns the
        count of NEWLY indexed documents (``0`` on total failure or when
        ``faiss``/an embedding provider is unavailable — CONSTRAINT #6).
        """
        if not _faiss_available():
            logger.info(
                "DocumentVectorStore.index_new_documents: faiss not installed; no-op."
            )
            return 0
        try:
            store = self._resolve_store()
            # Load (or detect a missing/corrupt) index BEFORE asking which
            # documents are pending: on a load failure the stale markers are
            # cleared first, so the affected documents come back as pending
            # in this same run.
            if self._index is None:
                self._load_existing_index(store)
            rows = store.get_unindexed_sentiment_documents(since)
            if not rows:
                return 0

            provider = self._resolve_embedding_provider()
            if provider is None:
                logger.info(
                    "DocumentVectorStore.index_new_documents: no embedding provider "
                    "configured/available; no-op (%d pending documents).", len(rows),
                )
                return 0

            # DB markers are recorded only AFTER the index file is written
            # (bug sweep 2026-11, P7): a crash or a failed write must never
            # leave rows saying "indexed" for vectors that are not on disk.
            pending: List[Dict[str, Any]] = []
            index_dim: Optional[int] = None
            for row in rows:
                try:
                    text = row.get("text_content") or ""
                    if not text.strip():
                        continue
                    embedding_batch = provider.embed_texts([text])
                    if not embedding_batch:
                        continue
                    vec = self._normalize(embedding_batch[0])

                    if self._index is None:
                        index_dim = index_dim or len(vec)
                        idx = self._get_or_create_index(index_dim, store)
                        if idx is None:
                            return 0  # nothing saved or marked yet
                    idx = self._index
                    if idx.d != len(vec):
                        logger.warning(
                            "DocumentVectorStore: embedding dim %d does not match "
                            "index dim %d; skipping ingest_id=%s.",
                            len(vec), idx.d, row.get("ingest_id"),
                        )
                        continue

                    import numpy as np  # noqa: PLC0415
                    ingest_id = int(row["ingest_id"])
                    ids_arr = np.array([ingest_id], dtype="int64")
                    # Re-adding an id (a marker write that failed last run)
                    # replaces its vector instead of duplicating it.
                    idx.remove_ids(ids_arr)
                    idx.add_with_ids(vec.reshape(1, -1), ids_arr)
                    pending.append({
                        "ingest_id": ingest_id,
                        "doc_hash": _doc_hash(text),
                        "faiss_row": ingest_id,
                        "indexed_at": datetime.now(timezone.utc).isoformat(),
                    })
                except Exception as exc:
                    logger.warning(
                        "DocumentVectorStore.index_new_documents: skipping "
                        "ingest_id=%s due to error: %s", row.get("ingest_id"), exc,
                    )
                    continue

            if not pending:
                return 0

            evicted = self._evict_if_needed(store, pending_ids=[p["ingest_id"] for p in pending])
            if not self._save_index():
                # The in-memory index is now ahead of the file; drop it so
                # the next use reloads what is really on disk. No markers
                # were written, so these documents stay pending.
                self._index = None
                self._disk_index_unusable = False
                return 0

            evicted_set = set(evicted)
            indexed_count = 0
            for rec in pending:
                if rec["ingest_id"] in evicted_set:
                    # Embedded and indexed this run, then FIFO-evicted in the
                    # same run: still a newly indexed document (the return
                    # contract), just never marked since it is already gone.
                    indexed_count += 1
                    continue
                if store.record_rag_indexed_doc(**rec) is not False:
                    indexed_count += 1
            pending_set = {p["ingest_id"] for p in pending}
            stored_evicted = [i for i in evicted if i not in pending_set]
            if stored_evicted:
                store.delete_rag_indexed_docs(stored_evicted)
            return indexed_count
        except Exception as exc:
            logger.warning("DocumentVectorStore.index_new_documents failed: %s", exc)
            return 0

    def search(self, query_embedding: List[float], k: int = 5) -> List[IndexedDocument]:
        """Return the ``k`` nearest indexed documents to ``query_embedding``.

        Returns ``[]`` on any failure — including ``faiss`` unavailable, no
        index built yet, or an empty/None query embedding (CONSTRAINT #6).
        """
        if not _faiss_available():
            return []
        if not query_embedding:
            return []
        try:
            import numpy as np  # noqa: PLC0415

            idx = self._get_or_create_index(len(query_embedding))
            if idx is None or idx.ntotal == 0:
                return []
            if idx.d != len(query_embedding):
                logger.warning(
                    "DocumentVectorStore.search: query embedding dim %d does not "
                    "match index dim %d.", len(query_embedding), idx.d,
                )
                return []

            vec = self._normalize(query_embedding).reshape(1, -1)
            k = max(1, int(k))
            scores, ids = idx.search(vec, min(k, idx.ntotal))

            id_score: Dict[int, float] = {
                int(i): float(s) for i, s in zip(ids[0], scores[0]) if int(i) != -1
            }
            if not id_score:
                return []

            store = self._resolve_store()
            rows = store.get_sentiment_documents_by_ingest_ids(list(id_score.keys()))

            results = [
                IndexedDocument(
                    ingest_id=int(row["ingest_id"]),
                    symbol=str(row.get("symbol") or ""),
                    source=str(row.get("source_name") or ""),
                    text=str(row.get("text_content") or ""),
                    as_of=str(row.get("as_of") or ""),
                    score=id_score.get(int(row["ingest_id"]), 0.0),
                )
                for row in rows
            ]
            results.sort(key=lambda d: d.score, reverse=True)
            return results
        except Exception as exc:
            logger.warning("DocumentVectorStore.search failed: %s", exc)
            return []

    # ─────────────────────────────────────────────────────────────────────
    # Eviction
    # ─────────────────────────────────────────────────────────────────────

    def _evict_if_needed(self, store: Any, pending_ids: Optional[List[int]] = None) -> List[int]:
        """FIFO-evict oldest indexed documents past ``RAG_INDEX_MAX_DOCUMENTS``.

        ``pending_ids`` are documents added to the in-memory index this run
        whose DB markers are not written yet (they are written only after
        the index file is saved). Removes the evicted vectors from the
        in-memory index and returns their ingest_ids; the caller deletes
        their DB markers only once the index file is saved, so markers and
        file stay consistent.

        Never raises (CONSTRAINT #6) — an eviction failure just means the
        index grows past the configured cap until the next successful run.
        """
        try:
            from settings import settings  # noqa: PLC0415

            pending_ids = list(pending_ids or [])
            max_docs = int(getattr(settings, "RAG_INDEX_MAX_DOCUMENTS", 5000) or 5000)
            stored_count = int(store.get_rag_indexed_doc_count() or 0)
            count = stored_count + len(pending_ids)
            if count <= max_docs:
                return []
            n_evict = count - max_docs
            oldest = store.get_oldest_rag_indexed_docs(n_evict)
            evict_ids = [int(row[0]) for row in oldest]
            faiss_rows = [int(row[1]) for row in oldest]
            if len(evict_ids) < n_evict:
                # Fewer stored rows than needed: the oldest of this run's own
                # documents go next (ingest_id order == FIFO order; a
                # pending document's faiss row is its ingest_id).
                extra = pending_ids[: n_evict - len(evict_ids)]
                evict_ids += extra
                faiss_rows += extra
            if not evict_ids:
                return []

            import numpy as np  # noqa: PLC0415

            if self._index is not None:
                self._index.remove_ids(np.array(faiss_rows, dtype="int64"))
            logger.info(
                "DocumentVectorStore: evicted %d oldest documents (cap=%d).",
                len(evict_ids), max_docs,
            )
            return evict_ids
        except Exception as exc:
            logger.warning("DocumentVectorStore._evict_if_needed failed: %s", exc)
            return []
