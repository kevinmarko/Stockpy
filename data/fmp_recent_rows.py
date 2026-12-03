"""Order check for FMP list payloads fetched with ``limit`` (FMP PR 6).

``/earnings?limit=N`` and ``/dividends?limit=N`` keep only N rows. That is only
safe when FMP serves them newest first: an ascending list under ``limit`` would
be the OLDEST N rows and silently drop the "next scheduled date" the earnings
blackout reads as "checked, none listed". Both endpoints were probed live on
2026-12-01 (AAPL: ``earnings?limit=12`` and ``dividends?limit=8`` return exactly
that many rows, newest first), so this module is a cheap safety net, not the
primary defence: callers that see an ascending payload log a warning and refetch
once without ``limit``.

Pure functions, no I/O.
"""

from __future__ import annotations

from typing import Any, Optional, Sequence


def newest_first(rows: Sequence[Any], key: str = "date") -> Optional[bool]:
    """``True`` when ``rows`` run newest to oldest by ``key``, ``False`` when
    oldest to newest, ``None`` when that cannot be told (under two dated rows,
    equal first/last dates, or a non-ISO value).

    Compares the first and last usable ``YYYY-MM-DD`` prefixes. A payload FMP
    serves is monotonic, so two points are enough for a guard.
    """
    dates = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw = row.get(key)
        text = str(raw)[:10] if raw else ""
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            dates.append(text)
    if len(dates) < 2:
        return None
    first, last = dates[0], dates[-1]
    if first == last:
        return None
    return first > last
