"""The paper lab's fuller, dated candidate list (opt-in).

The lab's candidates are the symbols ``price_bars`` holds today, in every
year, so companies that later faded or disappeared are missing from past
universes (``docs/experiments/lab_README.md``, disclosure of 2026-12-24).
``docs/experiments/lab_dated_candidates.csv`` names the missing S&P 500 members
since 2016, when each was first listed, and how each departed one ended.

:func:`apply_dated_candidates` takes the wide bars the lab already loads and
returns bars a study's universe and books can use unchanged:

* a listed name enters the universe only from the January it was first listed;
* its bars stop at its last bar with real volume. If that bar is not within
  ``END_TOLERANCE_DAYS`` of the date the company left, the vendor is serving
  another company under a reused ticker (or an incomplete history) and the
  name is **rejected**, never trimmed into looking right;
* a company that failed loses 100% on the next session. A taken-over one keeps
  its last price until the book's next rebalance, as ``simulate_book`` does.

Pure pandas: no database, no network. No registered study uses it. A new study
opts in by saying so in its study file before any data is read; L1 to L16, F1
and F2 keep the ``price_bars`` list, and their frozen reads are never re-run.
"""
from __future__ import annotations

import csv
import hashlib
import math
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import pandas as pd

DEFAULT_PATH = Path(__file__).resolve().parent.parent / "docs" / "experiments" / "lab_dated_candidates.csv"

TRADING, TAKEN_OVER, CONVERTED, FAILED = "trading", "taken_over", "converted", "failed"
ENDINGS = (TRADING, TAKEN_OVER, CONVERTED, FAILED)

#: How far the vendor's last real bar may sit from the recorded end.
END_TOLERANCE_DAYS = 45
#: The list covers no departure before this day; earlier results stay flattered.
COVERS_FROM = "2016-01-01"

_FRAMES = ("adj_close", "raw_close", "raw_volume")


@dataclass(frozen=True)
class DatedCandidate:
    symbol: str
    company: str
    first_listed: int
    ending: str
    ended: Optional[date]


def read_dated_candidates(path: Path = DEFAULT_PATH) -> Tuple[List[DatedCandidate], str]:
    """The reviewed list and the file's SHA-256. Raises ValueError on any bad
    or duplicate row: a list that cannot be trusted is not partly used."""
    raw = Path(path).read_bytes()
    lines = [ln for ln in raw.decode("utf-8").splitlines() if ln.strip() and not ln.startswith("#")]
    out: Dict[str, DatedCandidate] = {}
    for row in csv.DictReader(lines):
        sym = (row.get("symbol") or "").strip().upper()
        ending = (row.get("ending") or "").strip()
        ended_text = (row.get("ended") or "").strip()
        if not sym or sym in out:
            raise ValueError(f"{path}: missing or duplicate symbol {sym!r}")
        if ending not in ENDINGS:
            raise ValueError(f"{path}: {sym}: unknown ending {ending!r}")
        if (ending == TRADING) == bool(ended_text):
            raise ValueError(f"{path}: {sym}: 'ended' is required for, and only for, a name that left")
        out[sym] = DatedCandidate(sym, (row.get("company") or "").strip(), int(row["first_listed"]), ending,
                                  date.fromisoformat(ended_text) if ended_text else None)
    return [out[s] for s in sorted(out)], hashlib.sha256(raw).hexdigest()


def _last_traded(close: pd.Series, volume: pd.Series) -> Optional[pd.Timestamp]:
    """The last day with a price and real volume (vendors pad dead names with
    zero-volume rows)."""
    ok = (close > 0) & (volume > 0)
    days = ok.index[ok.to_numpy()]
    return pd.Timestamp(days[-1]) if len(days) else None


def apply_dated_candidates(
    data: Mapping[str, Any],
    rows: Iterable[DatedCandidate],
    calendar: pd.DatetimeIndex,
    *,
    rule: Any = None,
    already_followed: Sequence[str] = (),
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """``(new data, report)``; ``data`` is not changed.

    ``data`` holds the wide ``adj_close`` / ``raw_close`` / ``raw_volume`` frames
    for the current candidates **and** the listed names. ``already_followed`` are
    the current candidates: they are never touched, even when listed. ``rule``
    is the ``UniverseRule`` the universe will be built with. The report counts
    every listed name as used, rejected or without bars, so nothing vanishes
    silently.
    """
    if rule is None:
        from scripts.build_lab_universe import UniverseRule

        rule = UniverseRule()
    cal = pd.DatetimeIndex(sorted(pd.DatetimeIndex(calendar).unique()))
    if cal.empty:
        raise ValueError("no sessions in the calendar")
    out = {k: data[k].copy() for k in _FRAMES}
    adj, raw, vol = (out[k] for k in _FRAMES)
    #: A name passes the universe's coverage rule once it has this many
    #: sessions, so unhiding this many ending on the first eligible session
    #: admits it on that session and not one earlier.
    needed = max(1, math.ceil(rule.min_coverage * rule.window - 1e-9))
    kept = {str(s).upper() for s in already_followed}
    used: Dict[str, Dict[str, Any]] = {}
    rejected: Dict[str, str] = {}
    no_bars: List[str] = []
    drop: List[str] = []
    for row in rows:
        s = row.symbol
        if s in kept:
            continue
        if any(s not in f.columns for f in (adj, raw, vol)):
            no_bars.append(s)
            drop.append(s)
            continue
        last = _last_traded(raw[s], vol[s])
        if last is None:
            no_bars.append(s)
            drop.append(s)
            continue
        info: Dict[str, Any] = {"ending": row.ending, "last_bar": str(last.date())}
        if row.ended is None and (cal[-1] - last).days > END_TOLERANCE_DAYS:
            rejected[s] = f"listed as still trading, but its last real bar is {last.date()}"
            drop.append(s)
            continue
        if row.ended is not None:
            if pd.Timestamp(row.ended) > cal[-1]:
                pass  # it had not left yet at the end of this window
            elif abs((last - pd.Timestamp(row.ended)).days) > END_TOLERANCE_DAYS:
                rejected[s] = f"last real bar {last.date()}, but the company left about {row.ended}"
                drop.append(s)
                continue
            else:
                for f in (adj, raw, vol):
                    f.loc[f.index > last, s] = float("nan")
                later = cal[cal > last]
                if row.ending == FAILED and len(later):
                    # A zero price is a -100% return for the holder and can
                    # never be bought (simulate_book); the raw frames stay
                    # empty, so the universe never sees it.
                    adj.loc[later[0], s] = 0.0
                    info["booked_loss_on"] = str(later[0].date())
        first_ok = cal[cal >= pd.Timestamp(row.first_listed, 1, 10)]
        if not len(first_ok):
            hide_before = cal[-1] + pd.Timedelta(days=1)
        else:
            hide_before = cal[max(0, cal.get_loc(first_ok[0]) - needed + 1)]
        for f in (raw, vol):  # the universe's inputs only: scores may use earlier returns
            f.loc[f.index < hide_before, s] = float("nan")
        info["eligible_from"] = str(first_ok[0].date()) if len(first_ok) else None
        used[s] = info
    for k in _FRAMES:
        out[k] = out[k].drop(columns=[c for c in drop if c in out[k].columns])
    merged = dict(data)
    merged.update(out)
    return merged, {"used": used, "rejected": rejected, "no_bars": sorted(no_bars),
                    "counts": {"used": len(used), "rejected": len(rejected), "no_bars": len(no_bars)},
                    "covers_from": COVERS_FROM}
