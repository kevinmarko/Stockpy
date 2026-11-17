"""Thread-safe sink that a batch fetch fills one symbol at a time.

``main_orchestrator.fetch_all_data_async`` bounds each batch sub-fetch
(fundamentals, technical bars) with ``asyncio.wait_for``. On a timeout the
awaiting coroutine gets a ``TimeoutError`` and the batch's return value is
lost, even though the worker thread has usually finished most symbols already.
A batch fetcher that is handed a ``PartialResults`` records each symbol as it
completes, so the caller can still read what finished before the deadline
(``settings.DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT``).

A symbol can finish two ways: with data (``put``) or with nothing usable --
an empty frame or a per-symbol failure (``mark_no_data``). The caller needs
the difference: a held symbol that finished with no data is absent from a
normal, complete cycle too, so it must not veto a salvage the way a symbol
that never finished does.

The worker thread keeps running after the timeout (Python threads cannot be
cancelled). The caller ``close()``s the sink once it has given up on the
batch: from then on every write is ignored, so readers see a frozen state,
and fetchers check ``closed`` before starting their next symbol so the
abandoned batch stops issuing new requests.
"""
from __future__ import annotations

import threading
from typing import Any, Dict, FrozenSet


class PartialResults:
    """Append-only ``{symbol: result}`` map shared between a worker and a reader."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._data: Dict[str, Any] = {}
        self._no_data: set = set()
        self._closed = False

    def put(self, symbol: str, value: Any) -> None:
        """Record one completed symbol. ``None`` (a failed symbol) is never stored."""
        if value is None:
            return
        with self._lock:
            if self._closed:
                return
            self._data[symbol] = value
            self._no_data.discard(symbol)

    def mark_no_data(self, symbol: str) -> None:
        """Record that ``symbol`` finished with nothing usable (empty or failed).

        Ignored when the symbol already has data (a fallback path that later
        filled it wins) or after ``close()``.
        """
        with self._lock:
            if self._closed or symbol in self._data:
                return
            self._no_data.add(symbol)

    def close(self) -> None:
        """Freeze the sink: later writes are ignored and ``closed`` turns True."""
        with self._lock:
            self._closed = True

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def snapshot(self) -> Dict[str, Any]:
        """A point-in-time copy of every symbol recorded with data so far."""
        with self._lock:
            return dict(self._data)

    def no_data_snapshot(self) -> FrozenSet[str]:
        """The symbols that finished with no data (never one that has data)."""
        with self._lock:
            return frozenset(self._no_data)

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)
