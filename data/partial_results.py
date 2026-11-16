"""Thread-safe sink that a batch fetch fills one symbol at a time.

``main_orchestrator.fetch_all_data_async`` bounds each batch sub-fetch
(fundamentals, technical bars) with ``asyncio.wait_for``. On a timeout the
awaiting coroutine gets a ``TimeoutError`` and the batch's return value is
lost, even though the worker thread has usually finished most symbols already.
A batch fetcher that is handed a ``PartialResults`` records each symbol as it
completes, so the caller can still read what finished before the deadline
(``settings.DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT``).

The worker thread keeps running after the timeout (Python threads cannot be
cancelled), so readers take a ``snapshot()``: a copy made under the lock, which
late writes from the abandoned thread can never change.
"""
from __future__ import annotations

import threading
from typing import Any, Dict


class PartialResults:
    """Append-only ``{symbol: result}`` map shared between a worker and a reader."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._data: Dict[str, Any] = {}

    def put(self, symbol: str, value: Any) -> None:
        """Record one completed symbol. ``None`` (a failed symbol) is never stored."""
        if value is None:
            return
        with self._lock:
            self._data[symbol] = value

    def snapshot(self) -> Dict[str, Any]:
        """A point-in-time copy of every symbol recorded so far."""
        with self._lock:
            return dict(self._data)

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)
