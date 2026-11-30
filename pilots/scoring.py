"""Pure, snapshot-driven scoring for Stockpy "Pilots".

Every function here is a **read helper**: it derives a Pilot's live holdings,
sector allocation, and recent signal-change trades from already-persisted state
(``output/state_snapshot.json`` and the rotated history under
``output/history/``). It NEVER imports a heavy calculation engine
(``strategy_engine`` / ``processing_engine`` / ``forecasting_engine`` / …), so it
is cheap and safe to import on the API read path. The only project imports are
``pilots.catalog`` (the ``Pilot`` type), ``settings`` (``SIGNAL_WEIGHTS`` /
``PILOTS_TOP_N``), and the rotation-filename convention from
``scripts.snapshot_diff`` (a pure-stdlib module).

The core arithmetic (Wave 1 handoff)
------------------------------------
Each snapshot ``signals[]`` entry carries
``score_components: dict[module -> weighted_contribution]`` where::

    weighted_contribution = raw_score[-1, 1] * effective_weight[module]

``effective_weight`` is NOT always the flat ``settings.SIGNAL_WEIGHTS[module]``
— ``strategy_engine.evaluate_security()`` resolves it per-cycle via
``signals.aggregator.resolve_regime_weights(market_regime,
settings.REGIME_SIGNAL_WEIGHTS, settings.SIGNAL_WEIGHTS)`` before computing
``score_components`` (see ``strategy_engine.py`` around the
``Score_Components`` build). When ``settings.REGIME_SIGNAL_WEIGHTS`` is empty
(the project default), ``effective_weight == SIGNAL_WEIGHTS`` for every
regime and the distinction is moot. This module reproduces that same
resolution (:func:`_effective_signal_weights`) from the snapshot's own
top-level ``market_regime`` field — WITHOUT importing the ``signals``
package (this module stays import-light; see the parity test in
``tests/test_pilots_scoring.py`` that pins it against the canonical
``resolve_regime_weights`` implementation) — so a module's raw score is
backed out by dividing::

    raw_score[module] = score_components[module] / effective_weight[module]

Since the dynamic-signal-weights change the snapshot also records the weights
the aggregator actually applied (top-level ``signal_weights_used``, which
includes any dynamic multiplier in ``DYNAMIC_SIGNAL_WEIGHTS_MODE=on``);
:func:`_snapshot_signal_weights` divides by those when present and falls back
to the re-resolution above only for older snapshots.

**Divide-by-zero guard** — ``regime_multiplier`` (and any future module) can carry
an effective weight of ``0.0``; those are skipped entirely (their raw
score is undefined, never fabricated). A module absent from a symbol's
``score_components`` contributes exactly ``0`` (never fabricated).

A Pilot re-blends those raw scores under its own weight vector::

    blended[symbol] = sum( raw_score[m] * pilot.weights[m]  for m in pilot.weights )

Dead-letter resilience (CONSTRAINT #6): every public function degrades to an
empty result / ``None`` on missing or malformed input and never raises.
No fabricated metrics (CONSTRAINT #4): a missing price/sector/score stays absent
rather than being invented.
"""
from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from pilots.catalog import Pilot
from settings import settings

# Reuse the exact rotation-filename convention the pipeline writes under
# ``output/history/`` (see ``scripts/snapshot_diff.py``) so this module stays in
# lockstep with the writer without re-typing the format string.
from scripts.snapshot_diff import (
    SNAPSHOT_FILENAME_PREFIX,
    SNAPSHOT_FILENAME_SUFFIX,
)

logger = logging.getLogger(__name__)

__all__ = [
    "load_snapshot",
    "pilot_holdings",
    "sector_allocation",
    "pilot_trades",
]

# Default on-disk locations, resolved from live ``settings.OUTPUT_DIR`` at call
# time (sw205, 2026-11). They used to be CWD-relative ``output/...`` literals,
# so a caller that passed no path (``pilots/simulation.py``, ``api/data_api.py``,
# ``api/metrics_api.py``) read a different file, or none, depending on where
# the process was started.
def _default_snapshot_path() -> Path:
    return Path(settings.OUTPUT_DIR) / "state_snapshot.json"


def _default_history_dir() -> Path:
    return Path(settings.OUTPUT_DIR) / "history"


# Below this absolute weight change a same-symbol day-over-day move is treated as
# noise rather than a REWEIGHT event.
_REWEIGHT_EPSILON = 1e-4

_UNKNOWN_SECTOR = "Unknown"


# ---------------------------------------------------------------------------
# Snapshot I/O
# ---------------------------------------------------------------------------

def load_snapshot(path: Optional[str] = None) -> Optional[dict]:
    """Load ``output/state_snapshot.json`` (or ``path``) as a dict.

    Returns ``None`` when the file is missing, empty, unreadable, or does not
    parse to a JSON object — never raises (CONSTRAINT #6).

    The parsed object is cached per resolved path and reused while the file's
    ``(mtime_ns, size, inode)`` is unchanged (the writers replace it
    atomically, so a new snapshot always changes the signature). Every call
    returns its own structural copy, so a caller that edits the dict never
    touches the cache. A missing/unreadable/invalid file is never cached.
    """
    target = Path(path) if path else _default_snapshot_path()
    try:
        resolved = target.resolve()
        st = resolved.stat()
    except OSError:
        return _read_json_object(target)
    sig = (st.st_mtime_ns, st.st_size, st.st_ino)
    key = str(resolved)
    with _snapshot_cache_lock:
        hit = _snapshot_cache.get(key)
        if hit is not None and hit[0] == sig:
            return _copy_json(hit[1])
    data = _read_json_object(resolved)
    if data is None:
        with _snapshot_cache_lock:
            _snapshot_cache.pop(key, None)
        return None
    with _snapshot_cache_lock:
        _snapshot_cache[key] = (sig, data)
        while len(_snapshot_cache) > _SNAPSHOT_CACHE_MAX_PATHS:
            _snapshot_cache.pop(next(iter(_snapshot_cache)), None)
    return _copy_json(data)


# load_snapshot's parsed-snapshot cache: {resolved path: ((mtime_ns, size,
# inode), parsed dict)}. Lock-guarded; reset with reset_snapshot_cache().
_SNAPSHOT_CACHE_MAX_PATHS = 16
_snapshot_cache: Dict[str, Any] = {}
_snapshot_cache_lock = threading.Lock()


def _copy_json(obj: Any) -> Any:
    """Copy of a parsed-JSON value: new dicts and lists, shared immutable
    leaves (str/int/float/bool/None). ~3x cheaper than re-parsing the file
    and than ``copy.deepcopy``."""
    if isinstance(obj, dict):
        return {k: _copy_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_copy_json(v) for v in obj]
    return obj


def reset_snapshot_cache() -> None:
    """Drop load_snapshot's cached snapshots (tests)."""
    with _snapshot_cache_lock:
        _snapshot_cache.clear()


def _read_json_object(target: Path) -> Optional[dict]:
    """Read ``target`` and return a dict, or ``None`` on any failure."""
    try:
        if not target.exists() or not target.is_file():
            return None
        raw = target.read_text(encoding="utf-8")
        if not raw.strip():
            return None
        data = json.loads(raw)
    except (OSError, ValueError) as exc:  # ValueError covers JSONDecodeError
        logger.debug("Snapshot %s unreadable: %s", target, exc)
        return None
    if not isinstance(data, dict):
        logger.debug("Snapshot %s is not a JSON object — ignoring.", target)
        return None
    return data


# ---------------------------------------------------------------------------
# Raw-score back-out + Pilot blend
# ---------------------------------------------------------------------------

def _coerce_float(value: Any) -> Optional[float]:
    """Coerce ``value`` to a finite float, or ``None`` when not possible."""
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):  # NaN / inf guard
        return None
    return f


#: Reserved catch-all key, mirroring ``signals.aggregator._REGIME_DEFAULT_KEY``.
_REGIME_DEFAULT_KEY = "_default"


def _effective_signal_weights(market_regime: str) -> Dict[str, float]:
    """Resolve the regime-conditional signal weights active for ``market_regime``.

    Reproduces ``signals.aggregator.resolve_regime_weights()``'s merge
    semantics (exact regime match -> ``"_default"`` catch-all -> unmodified
    flat weights) WITHOUT importing the ``signals`` package — every other
    ``pilots/`` module deliberately avoids that import so the Pilots API's
    hot read path stays cheap (no other ``pilots/*.py`` file imports
    ``signals``). Kept in lockstep with the canonical implementation by
    ``tests/test_pilots_scoring.py``'s parity test, which asserts identical
    output across representative regime configs.

    When ``settings.REGIME_SIGNAL_WEIGHTS`` is empty (the project default),
    returns ``settings.SIGNAL_WEIGHTS`` unchanged — byte-identical to every
    Pilot's raw-score back-out before regime-conditional weights existed.
    """
    regime_weights = settings.REGIME_SIGNAL_WEIGHTS
    default_weights = settings.SIGNAL_WEIGHTS
    if not regime_weights:
        return default_weights
    regime_override = regime_weights.get(market_regime) or regime_weights.get(_REGIME_DEFAULT_KEY)
    if not regime_override:
        return default_weights
    return {**default_weights, **regime_override}


def _snapshot_signal_weights(snapshot: Dict[str, Any]) -> Dict[str, float]:
    """The weights ``snapshot``'s ``score_components`` were built with.

    Prefers the snapshot's own top-level ``signal_weights_used`` (written by
    the orchestrator since the dynamic-signal-weights change: the weights the
    aggregator actually applied, dynamic multipliers included in mode ``on``).
    An older snapshot without it (or with an unusable value) falls back to
    re-resolving today's settings for its ``market_regime`` -- exactly the
    previous behaviour. Non-numeric entries are dropped (that module's raw
    score is then not backed out, never fabricated).
    """
    used = snapshot.get("signal_weights_used") if isinstance(snapshot, dict) else None
    if isinstance(used, dict) and used:
        clean: Dict[str, float] = {}
        for k, v in used.items():
            f = _coerce_float(v)
            if f is not None:
                clean[str(k)] = f
        if clean:
            return clean
    market_regime = str((snapshot or {}).get("market_regime") or "")
    return _effective_signal_weights(market_regime)


def _raw_score(components: Dict[str, Any], module: str, effective_weights: Dict[str, float]) -> float:
    """Back out a module's raw ``[-1, 1]`` score from its weighted contribution.

    ``raw = score_components[module] / effective_weights[module]``, with two
    guards:

    * a module whose effective weight is ``0.0`` (or is absent from
      ``effective_weights`` entirely) is un-backoutable → contributes ``0``;
    * a module absent from this symbol's ``score_components`` contributes ``0``
      (never fabricated).
    """
    weight = effective_weights.get(module)
    if not weight:  # None or 0.0 → skip (divide-by-zero / not a real module)
        return 0.0
    contrib = _coerce_float(components.get(module))
    if contrib is None:
        return 0.0
    try:
        return contrib / float(weight)
    except (TypeError, ValueError, ZeroDivisionError):
        return 0.0


def _blended_score(sig: Dict[str, Any], pilot: Pilot, effective_weights: Dict[str, float]) -> float:
    """Compute a Pilot's blended score for one ``signals[]`` entry."""
    components = sig.get("score_components")
    if not isinstance(components, dict):
        return 0.0
    total = 0.0
    for module, pilot_weight in pilot.weights.items():
        pw = _coerce_float(pilot_weight)
        if not pw:  # None or 0.0 pilot weight contributes nothing
            continue
        total += _raw_score(components, module, effective_weights) * pw
    return total


# ---------------------------------------------------------------------------
# Holdings
# ---------------------------------------------------------------------------

def pilot_holdings(
    pilot: Pilot,
    snapshot: dict,
    top_n: Optional[int] = None,
) -> List[dict]:
    """Compute a Pilot's target holdings from a single snapshot.

    For every ``signals[]`` entry the Pilot's blended score is computed; only
    symbols with a **strictly positive** blend are kept (a Pilot never
    "recommends" a name its blend scores at or below zero). The kept names are
    sorted by score descending, truncated to ``top_n`` (default
    ``settings.PILOTS_TOP_N``), and the survivors' scores are normalized into a
    target ``weight`` that sums to ``1.0`` — so the advertised weights always
    describe exactly the holdings shown.

    Returns a list of ``{"symbol", "weight", "score", "price", "sector", "action",
    "buy_range", "sell_range", "conviction", "meta_label_composite"}`` dicts
    (empty when the snapshot has no usable signals). Never raises.
    """
    if top_n is None:
        top_n = settings.PILOTS_TOP_N
    if not isinstance(snapshot, dict):
        return []
    signals = snapshot.get("signals") or []
    if not isinstance(signals, list):
        return []

    # Resolved ONCE per snapshot (not per signal) — the macro regime is a
    # cycle-wide value, identical for every symbol computed in this snapshot,
    # so this exactly reproduces the effective weight strategy_engine.py used
    # to build every entry's score_components this cycle.
    effective_weights = _snapshot_signal_weights(snapshot)

    scored: List[dict] = []
    for sig in signals:
        if not isinstance(sig, dict):
            continue
        symbol = str(sig.get("symbol") or "").upper().strip()
        if not symbol:
            continue
        score = _blended_score(sig, pilot, effective_weights)
        if score <= 0.0:
            continue
        sector = str(sig.get("sector") or "").strip()
        scored.append({
            "symbol": symbol,
            "score": score,
            "price": _coerce_float(sig.get("price")),
            "sector": sector,
            "action": sig.get("advisory_action") or sig.get("action"),
            "buy_range": sig.get("buy_range"),
            "sell_range": sig.get("sell_range"),
            "conviction": _coerce_float(sig.get("advisory_conviction")),
            # ML meta-labeler gate output — read straight off the persisted
            # snapshot (both writers already compute it; see
            # pilots/symbols.py for the identical pattern). None (never
            # fabricated) when not computed this cycle; a genuine 0.0 hard
            # gate survives untouched via _coerce_float.
            "meta_label_composite": _coerce_float(sig.get("meta_label_composite")),
        })

    if not scored:
        return []

    # Sort by score desc, tie-break by symbol asc for determinism.
    scored.sort(key=lambda d: (-d["score"], d["symbol"]))

    # Truncate to top_n BEFORE normalizing so weights sum to 1.0 over exactly
    # the holdings surfaced (a negative top_n is treated as "no cap").
    if top_n is not None and top_n >= 0:
        scored = scored[:top_n]
    if not scored:
        return []

    total = sum(d["score"] for d in scored)
    for d in scored:
        d["weight"] = (d["score"] / total) if total > 0 else 0.0

    # Stable, explicit key order for the returned dicts.
    return [
        {
            "symbol": d["symbol"],
            "weight": d["weight"],
            "score": d["score"],
            "price": d["price"],
            "sector": d["sector"],
            "action": d["action"],
            "buy_range": d["buy_range"],
            "sell_range": d["sell_range"],
            "conviction": d["conviction"],
            "meta_label_composite": d["meta_label_composite"],
        }
        for d in scored
    ]


# ---------------------------------------------------------------------------
# Sector allocation
# ---------------------------------------------------------------------------

def sector_allocation(holdings: List[dict]) -> List[dict]:
    """Group ``holdings`` by sector and sum their weights.

    Returns ``[{"sector", "weight"}]`` sorted by weight descending (sector name
    ascending as a tie-break). A missing/blank ``sector`` is bucketed under
    ``"Unknown"``. Never raises.
    """
    buckets: Dict[str, float] = {}
    for h in holdings or []:
        if not isinstance(h, dict):
            continue
        sector = str(h.get("sector") or "").strip() or _UNKNOWN_SECTOR
        weight = _coerce_float(h.get("weight")) or 0.0
        buckets[sector] = buckets.get(sector, 0.0) + weight

    out = [{"sector": s, "weight": w} for s, w in buckets.items()]
    out.sort(key=lambda d: (-d["weight"], d["sector"]))
    return out


# ---------------------------------------------------------------------------
# Recent trades (day-over-day holdings diff across rotated history)
# ---------------------------------------------------------------------------

def _parse_history_timestamp(name: str) -> Optional[datetime]:
    """Parse a rotated-snapshot filename into a UTC datetime.

    Mirrors ``scripts.snapshot_diff``'s convention
    (``state_snapshot_<YYYYmmddTHHMMSSZ>.json``); returns ``None`` when ``name``
    does not match the rotation pattern.
    """
    if not (name.startswith(SNAPSHOT_FILENAME_PREFIX)
            and name.endswith(SNAPSHOT_FILENAME_SUFFIX)):
        return None
    core = name[len(SNAPSHOT_FILENAME_PREFIX):-len(SNAPSHOT_FILENAME_SUFFIX)]
    try:
        return datetime.strptime(core, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _load_history(directory: Path, lookback_days: int) -> tuple:
    """Return ``(entries, skipped)``: ``(timestamp, snapshot_dict)`` pairs,
    oldest → newest, and how many rotation-named files could not be read.

    Only files matching the rotation convention are considered; unreadable files
    are skipped and counted (so a caller can say so, rather than silently diff
    across the gap). When ``lookback_days > 0`` the window is measured relative
    to the NEWEST available snapshot's timestamp (deterministic and replay-safe —
    independent of when this runs).
    """
    entries: List[tuple] = []
    skipped = 0
    for p in directory.iterdir():
        if not p.is_file():
            continue
        ts = _parse_history_timestamp(p.name)
        if ts is None:
            continue
        data = _read_json_object(p)
        if data is None:
            skipped += 1
            continue
        entries.append((ts, data))

    entries.sort(key=lambda x: x[0])
    if not entries:
        return [], skipped

    if lookback_days and lookback_days > 0:
        cutoff = entries[-1][0] - timedelta(days=lookback_days)
        entries = [(ts, d) for ts, d in entries if ts >= cutoff]
    return entries, skipped


def pilot_trades_status(
    pilot: Pilot,
    lookback_days: int = 30,
    history_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """:func:`pilot_trades` plus an honest account of why the list may be empty.

    Returns ``{"trades", "reason", "read_error", "snapshots_used", "skipped_files"}``:

    * ``reason`` is ``None`` when at least two snapshots were read, so an empty
      ``trades`` really means "holdings did not change". Otherwise it says why
      there is nothing to show: no history yet, fewer than two snapshots in the
      window, or the history could not be read. A non-``None`` ``reason`` can
      also accompany real trades when some snapshot files were unreadable and
      skipped (the diff then spans the gap).
    * ``read_error`` is ``True`` only when the history could not be read at all
      (the API answers 503 for it); a cold or thin history is not an error.

    Never raises (CONSTRAINT #6).
    """
    out: Dict[str, Any] = {
        "trades": [], "reason": None, "read_error": False,
        "snapshots_used": 0, "skipped_files": 0,
    }
    try:
        directory = Path(history_dir) if history_dir else _default_history_dir()
        if not directory.exists() or not directory.is_dir():
            out["reason"] = "No snapshot history yet; the trail starts after two daily snapshots."
            return out

        snaps, skipped = _load_history(directory, lookback_days)
        out["snapshots_used"] = len(snaps)
        out["skipped_files"] = skipped
        skipped_note = (
            f" {skipped} snapshot file(s) could not be read and were skipped."
            if skipped else ""
        )
        if len(snaps) < 2:
            out["reason"] = (
                f"Only {len(snaps)} readable snapshot(s) in the last {lookback_days} days; "
                "the trail needs two to compare." + skipped_note
            )
            return out
        if skipped:
            logger.warning(
                "pilot_trades %s: %d unreadable snapshot file(s) skipped; the diff spans the gap.",
                getattr(pilot, "id", "?"), skipped,
            )
            out["reason"] = skipped_note.strip()

        events: List[dict] = []
        for (_prev_ts, prev), (curr_ts, curr) in zip(snaps, snaps[1:]):
            prev_h = {h["symbol"]: h["weight"] for h in pilot_holdings(pilot, prev)}
            curr_h = {h["symbol"]: h["weight"] for h in pilot_holdings(pilot, curr)}
            date = curr.get("timestamp") or curr_ts.strftime("%Y-%m-%dT%H:%M:%SZ")

            for sym in sorted(set(prev_h) | set(curr_h)):
                pw = prev_h.get(sym)
                cw = curr_h.get(sym)
                if pw is None and cw is not None:
                    events.append({
                        "date": date,
                        "symbol": sym,
                        "side": "ENTER",
                        "weight_delta": round(cw, 6),
                    })
                elif cw is None and pw is not None:
                    events.append({
                        "date": date,
                        "symbol": sym,
                        "side": "EXIT",
                        "weight_delta": round(-pw, 6),
                    })
                else:
                    delta = cw - pw
                    if abs(delta) >= _REWEIGHT_EPSILON:
                        events.append({
                            "date": date,
                            "symbol": sym,
                            "side": "REWEIGHT",
                            "weight_delta": round(delta, 6),
                        })
        out["trades"] = events
        return out
    except Exception as exc:  # noqa: BLE001 - dead-letter, but reported, not hidden
        # A read failure is NOT "no trades": say so (the API answers 503), and
        # log at WARNING -- this used to be a silent DEBUG line behind an [].
        logger.warning("pilot_trades failed for %s: %s", getattr(pilot, "id", "?"), exc)
        out.update(
            trades=[],
            reason=f"Trade history could not be read ({type(exc).__name__}).",
            read_error=True,
        )
        return out


def pilot_trades(
    pilot: Pilot,
    lookback_days: int = 30,
    history_dir: Optional[str] = None,
) -> List[dict]:
    """Diff a Pilot's holdings across consecutive historical snapshots.

    Loads the rotated snapshots under ``history_dir`` (default
    ``output/history/``), recomputes :func:`pilot_holdings` for each, and diffs
    the resulting symbol sets day-over-day into events:

    * ``ENTER``    — symbol newly in the top-N (``weight_delta`` = its new weight);
    * ``EXIT``     — symbol dropped from the top-N (``weight_delta`` = ``-old weight``);
    * ``REWEIGHT`` — symbol present in both but its weight moved by
      ``>= _REWEIGHT_EPSILON`` (``weight_delta`` = new − old).

    Each event is ``{"date", "symbol", "side", "weight_delta"}`` where ``date`` is
    the *later* snapshot's timestamp. Returns ``[]`` when the history directory is
    missing, empty, holds fewer than two usable snapshots, or cannot be read --
    use :func:`pilot_trades_status` to tell those apart. Never raises.
    """
    return pilot_trades_status(pilot, lookback_days, history_dir)["trades"]
