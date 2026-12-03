"""Analyst-revision tracker: dated snapshots of FMP's price-target consensus and
grades summary per symbol, so target/grade *revisions* can be read
point-in-time.

Why snapshots: FMP serves only the CURRENT consensus (``/price-target-consensus``,
``/grades-consensus``). A target read today for a past date is the post-revision
number, so the only honest way to see a revision is to have stored what we saw
on each earlier day. This module stores one row per observation, stamped with
OUR fetch time (``observed_at``, UTC) — never a vendor date, never backdated.

CLI (what the ``rh-*`` agents call through Bash)::

    python -m data.analyst_revisions snapshot [--symbols A,B] [--json]
    python -m data.analyst_revisions report --symbols A,B --days 30 --json

* ``snapshot`` default symbols = the tracked universe from
  ``pipeline.advisory_inputs.build_universe_detailed()`` with a CACHE-ONLY
  Robinhood snapshot (``fetch_account_snapshot(allow_live_fetch=False)``): a
  headless run never triggers a Robinhood login. A symbol snapshotted within
  ``--min-interval-hours``, or already stored by the daemon today, is skipped
  (saves FMP budget) unless ``--force``.
* ``report`` is read-only (database-level read-only engine). Default symbols =
  every symbol in the store plus every daemon symbol with grade counts. It
  never reports a revision from a single snapshot: with fewer than two usable
  snapshots for a leg, that leg is ``insufficient_history``.

Exit codes: 0 when the JSON carries a usable answer (including an honest
``insufficient_history``); 2 on bad arguments, an unreadable store, a
``snapshot`` run where no symbol was stored or skipped as recent (every one
failed or had no data), or a ``report`` where every symbol was unreadable. The
JSON is printed either way.

Not scheduled by anything in this repo. See the walkthrough
(``.claude/agent_tools_catalysts_and_revisions_walkthrough.md``) for the
recommended scheduling options; the operator decides.

Relationship to ``HistoricalStore.analyst_history`` (FMP PR 6): that table is
written by the daemon's analyst feed (when ``FMP_ANALYST_ENABLED``, once per UTC
day per symbol, ``INSERT OR REPLACE`` on ``(symbol, as_of)``) and now keeps the
raw grade counts and FMP's consensus label too, from the same download. So:

* ``snapshot`` does not download what the daemon already stored. A symbol whose
  newest ``analyst_history`` row is a real FMP observation dated today (UTC), or
  fetched within ``--min-interval-hours``, is skipped as
  ``skipped_daemon_recent``; the daemon will not fetch it again until the next
  UTC day, so a CLI fetch would be a second download of the same payload.
  ``--force`` still downloads and is the explicit double-pull override. The
  command is now mainly for symbols outside the daemon's dashboard universe.
* ``report`` reads BOTH stores (this one and the daemon's table, merged by
  ``_merged_history``): one observation per symbol per UTC day, this store
  winning a same-day tie. A daemon row written before the grade columns existed
  has no counts; its grades leg is ``unavailable`` (never inferred from
  ``grade_score``) and so cannot produce a grade revision.

This store keeps every observation (sub-day granularity, a per-leg status and
reason) and remains the richer record.

Honesty (CONSTRAINT #4 / #6): a leg FMP did not serve is stored as NULLs with a
status and reason (``fmp_out_of_plan`` for a 402/403 plan restriction), never
0.0. A symbol with nothing from either leg stores no row. Per-symbol work is
wrapped so one bad symbol never aborts the run. Write methods raise (never
silently no-op a write); read methods degrade to an honest unavailable status.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from sqlalchemy import Column, DateTime, Float, Integer, String, func
from sqlalchemy.orm import declarative_base, sessionmaker

from data import fmp_client
from data.fmp_client import FMPUnavailable
from db_config import create_db_engine, resolve_database_url, session_scope

logger = logging.getLogger(__name__)

Base = declarative_base()

SOURCE = "fmp"
DEFAULT_REPORT_DAYS = 30
DEFAULT_MIN_INTERVAL_HOURS = 20.0
# Degenerate-denominator guard (CLAUDE.md: ``< 1e-12``, never ``== 0``).
_DEGENERATE = 1e-12

STATUS_OK = "ok"
STATUS_EMPTY = "empty"
STATUS_UNAVAILABLE = "unavailable"
REASON_KEY_MISSING = "fmp_key_missing"
REASON_OUT_OF_PLAN = "fmp_out_of_plan"
REASON_FMP_UNAVAILABLE = "fmp_unavailable"
REASON_MALFORMED = "malformed_payload"
REASON_ERROR = "error"

TARGET_FIELDS: Tuple[str, ...] = ("target_consensus", "target_median", "target_high", "target_low")
GRADE_COUNT_FIELDS: Tuple[str, ...] = (
    "grade_strong_buy", "grade_buy", "grade_hold", "grade_sell", "grade_strong_sell")
_TARGET_KEYS = {"target_consensus": "targetConsensus", "target_median": "targetMedian",
                "target_high": "targetHigh", "target_low": "targetLow"}
_GRADE_KEYS = {"grade_strong_buy": "strongBuy", "grade_buy": "buy", "grade_hold": "hold",
               "grade_sell": "sell", "grade_strong_sell": "strongSell"}


class AnalystRevisionSnapshot(Base):
    __tablename__ = "analyst_revision_snapshots"

    id = Column(Integer, primary_key=True, autoincrement=True)
    symbol = Column(String(20), nullable=False, index=True)
    # Our wall-clock fetch time (UTC, stored naive). The point-in-time anchor.
    observed_at = Column(DateTime, nullable=False, index=True)
    source = Column(String(20), nullable=False, default=SOURCE)
    target_status = Column(String(20), nullable=False)
    target_reason = Column(String(200), nullable=True)
    target_consensus = Column(Float, nullable=True)
    target_median = Column(Float, nullable=True)
    target_high = Column(Float, nullable=True)
    target_low = Column(Float, nullable=True)
    grades_status = Column(String(20), nullable=False)
    grades_reason = Column(String(200), nullable=True)
    grade_strong_buy = Column(Integer, nullable=True)
    grade_buy = Column(Integer, nullable=True)
    grade_hold = Column(Integer, nullable=True)
    grade_sell = Column(Integer, nullable=True)
    grade_strong_sell = Column(Integer, nullable=True)
    grade_consensus = Column(String(40), nullable=True)


def _to_naive_utc(ts: datetime) -> datetime:
    if ts.tzinfo is not None:
        ts = ts.astimezone(timezone.utc).replace(tzinfo=None)
    return ts


def _iso(ts: Optional[datetime]) -> Optional[str]:
    if ts is None:
        return None
    return ts.replace(tzinfo=timezone.utc).isoformat(timespec="seconds")


def _row_to_dict(r: AnalystRevisionSnapshot) -> Dict[str, Any]:
    out: Dict[str, Any] = {"symbol": r.symbol, "observed_at": _iso(r.observed_at), "source": r.source,
                           "target_status": r.target_status, "target_reason": r.target_reason,
                           "grades_status": r.grades_status, "grades_reason": r.grades_reason,
                           "grade_consensus": r.grade_consensus}
    for f in TARGET_FIELDS + GRADE_COUNT_FIELDS:
        out[f] = getattr(r, f)
    return out


class AnalystRevisionStore:
    """Durable, append-only log of analyst-consensus observations.

    The DB is resolved through ``db_config`` (``resolve_database_url()``);
    ``readonly=True`` uses the database-level read-only engine and skips
    ``create_all`` (the report path never writes).
    """

    def __init__(self, db_url: Optional[str] = None, *, readonly: bool = False) -> None:
        db_url = db_url or resolve_database_url()
        self._readonly = readonly
        if readonly:
            from db_config import create_readonly_db_engine
            self.engine = create_readonly_db_engine(db_url)
        else:
            self.engine = create_db_engine(db_url)
            Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

    def record(self, snapshot: Mapping[str, Any]) -> None:
        """Append one observation. Raises on failure (never a silent no-op)."""
        if self._readonly:
            raise RuntimeError("AnalystRevisionStore is read-only; cannot record snapshots.")
        observed = snapshot.get("observed_at") or datetime.now(timezone.utc)
        row = AnalystRevisionSnapshot(
            symbol=str(snapshot["symbol"]).strip().upper(),
            observed_at=_to_naive_utc(observed),
            source=str(snapshot.get("source") or SOURCE),
            target_status=str(snapshot["target_status"]),
            target_reason=(str(snapshot["target_reason"])[:200] if snapshot.get("target_reason") else None),
            grades_status=str(snapshot["grades_status"]),
            grades_reason=(str(snapshot["grades_reason"])[:200] if snapshot.get("grades_reason") else None),
            grade_consensus=(str(snapshot["grade_consensus"])[:40] if snapshot.get("grade_consensus") else None),
            **{f: snapshot.get(f) for f in TARGET_FIELDS + GRADE_COUNT_FIELDS},
        )
        with session_scope(self.Session) as session:
            session.add(row)

    def history(self, symbol: str, *, as_of: Optional[datetime] = None) -> List[Dict[str, Any]]:
        """Every observation of ``symbol`` at or before ``as_of`` (default: all),
        oldest first. Raises on a read failure; callers decide how to degrade."""
        session = self.Session()
        try:
            q = session.query(AnalystRevisionSnapshot).filter(
                AnalystRevisionSnapshot.symbol == str(symbol).strip().upper())
            if as_of is not None:
                q = q.filter(AnalystRevisionSnapshot.observed_at <= _to_naive_utc(as_of))
            rows = q.order_by(AnalystRevisionSnapshot.observed_at.asc(), AnalystRevisionSnapshot.id.asc()).all()
            return [_row_to_dict(r) for r in rows]
        finally:
            session.close()

    def latest_observed_at(self, symbol: str) -> Optional[datetime]:
        """Newest ``observed_at`` for ``symbol`` (naive UTC), or None."""
        session = self.Session()
        try:
            return session.query(func.max(AnalystRevisionSnapshot.observed_at)).filter(
                AnalystRevisionSnapshot.symbol == str(symbol).strip().upper()).scalar()
        finally:
            session.close()

    def table_exists(self) -> bool:
        """True when the snapshots table exists (False before the first snapshot run)."""
        from sqlalchemy import inspect
        return bool(inspect(self.engine).has_table(AnalystRevisionSnapshot.__tablename__))

    def latest_settled_observed_at(self, symbol: str) -> Optional[datetime]:
        """Newest ``observed_at`` of a snapshot whose two legs both settled
        (``ok``, or ``empty`` = FMP has no coverage), or None. A snapshot with
        an ``unavailable`` leg does not count, so the failed leg is retried."""
        settled = (STATUS_OK, STATUS_EMPTY)
        session = self.Session()
        try:
            return session.query(func.max(AnalystRevisionSnapshot.observed_at)).filter(
                AnalystRevisionSnapshot.symbol == str(symbol).strip().upper(),
                AnalystRevisionSnapshot.target_status.in_(settled),
                AnalystRevisionSnapshot.grades_status.in_(settled)).scalar()
        finally:
            session.close()

    def symbols(self) -> List[str]:
        session = self.Session()
        try:
            return sorted(s for (s,) in session.query(AnalystRevisionSnapshot.symbol).distinct().all() if s)
        finally:
            session.close()


# ---------------------------------------------------------------------------
# Fetch
# ---------------------------------------------------------------------------

def _first_record(payload: Any) -> Optional[Mapping[str, Any]]:
    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, Mapping):
                return item
        return None
    if isinstance(payload, Mapping):
        return payload
    return None


def _num(raw: Any) -> Optional[float]:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if val != val or val in (float("inf"), float("-inf")):
        return None
    return val


def _count(raw: Any) -> Optional[int]:
    val = _num(raw)
    if val is None or val < 0 or abs(val - round(val)) > 1e-9:
        return None
    return int(round(val))


def _reason_for(endpoint: str) -> str:
    from settings import settings as _settings
    if not getattr(_settings, "FMP_API_KEY", None):
        return REASON_KEY_MISSING
    if fmp_client.is_endpoint_out_of_plan(endpoint):
        return REASON_OUT_OF_PLAN
    return REASON_FMP_UNAVAILABLE


def _leg(endpoint: str, call: Callable[[], Any], keys: Mapping[str, str], conv: Callable[[Any], Any],
         extra: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    """One FMP leg → ``{status, reason, <fields>}``; never raises."""
    fields: Dict[str, Any] = {k: None for k in keys}
    for k in (extra or {}):
        fields[k] = None
    try:
        payload = call()
    except FMPUnavailable as exc:
        return {"status": STATUS_UNAVAILABLE, "reason": f"{_reason_for(endpoint)}: {exc}", **fields}
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        return {"status": STATUS_UNAVAILABLE, "reason": f"{REASON_ERROR}: {type(exc).__name__}: {exc}", **fields}
    if payload in ([], {}):
        return {"status": STATUS_EMPTY, "reason": "FMP returned no record (no coverage)", **fields}
    rec = _first_record(payload)
    if rec is None:
        return {"status": STATUS_UNAVAILABLE, "reason": f"{REASON_MALFORMED}: {type(payload).__name__}", **fields}
    for k, vendor in keys.items():
        fields[k] = conv(rec.get(vendor))
    for k, vendor in (extra or {}).items():
        v = rec.get(vendor)
        fields[k] = str(v).strip() if v is not None and str(v).strip() else None
    if all(fields[k] is None for k in keys):
        return {"status": STATUS_UNAVAILABLE,
                "reason": f"{REASON_MALFORMED}: none of {sorted(keys.values())} present", **fields}
    return {"status": STATUS_OK, "reason": None, **fields}


def _utcnow() -> datetime:
    """Wall-clock UTC now. A function so tests can drive a fake clock."""
    return datetime.now(timezone.utc)


def fetch_snapshot(symbol: str, *, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Fetch one observation for ``symbol`` (two independent FMP legs).

    ``observed_at`` is read from the clock AFTER both legs return, so it is
    never earlier than the data it stamps (point-in-time safe for
    ``report --as-of``). ``now`` is a test-only override.
    """
    sym = str(symbol).strip().upper()
    target = _leg("price-target-consensus", lambda: fmp_client.price_target_consensus(sym), _TARGET_KEYS, _num)
    grades = _leg("grades-consensus", lambda: fmp_client.grades_summary(sym), _GRADE_KEYS, _count,
                  extra={"grade_consensus": "consensus"})
    observed = now if now is not None else _utcnow()
    snap: Dict[str, Any] = {"symbol": sym, "observed_at": observed, "source": SOURCE,
                            "target_status": target.pop("status"), "target_reason": target.pop("reason"),
                            "grades_status": grades.pop("status"), "grades_reason": grades.pop("reason")}
    snap.update(target)
    snap.update(grades)
    return snap


def _daemon_store() -> Any:
    """Read-only handle on the daemon's ``analyst_history`` table. A function
    so tests can substitute a store; raises on an unreadable DB (callers fall
    through to the old path, CONSTRAINT #6)."""
    from data.historical_store import HistoricalStore
    return HistoricalStore(readonly=True)


def _parse_utc(raw: Any) -> Optional[datetime]:
    """An ISO timestamp as naive UTC, or None when unparseable."""
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return _to_naive_utc(dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc))


def _daemon_skip(sym: str, check_at: datetime, min_interval_hours: float) -> Optional[Dict[str, Any]]:
    """A ``skipped_daemon_recent`` result when the daemon's newest real FMP row
    for ``sym`` makes a CLI download a double pull, else None.

    Skip when that row's ``as_of`` is today's UTC date (the daemon's own gate
    fetches once per UTC day) or its ``fetched_at`` is within
    ``min_interval_hours``. The row must carry its grades leg (all five counts,
    or at least the derived ``grade_score`` for a row written before the count
    columns existed): a row whose ``/grades-consensus`` leg failed (counts and
    score NULL) does NOT skip, so that leg is retried here as ``take_snapshots``
    promises for an unsettled leg. A ``fmp-no-data`` sentinel never skips. Any
    read error returns None so the symbol is fetched as before.
    """
    try:
        row = _daemon_store().get_analyst_snapshot(sym)
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.info("analyst_revisions: daemon analyst_history unreadable for %s: %s", sym, exc)
        return None
    if not row or row.get("source") != SOURCE:
        return None
    now_naive = _to_naive_utc(check_at)
    as_of = str(row.get("as_of") or "")[:10]
    recent = as_of == now_naive.date().isoformat()
    if not recent:
        fetched = _parse_utc(row.get("fetched_at"))
        recent = fetched is not None and timedelta(0) <= now_naive - fetched < timedelta(hours=min_interval_hours)
    if not recent:
        return None
    try:
        latest = _daemon_store().get_analyst_grade_history(sym, as_of=row.get("as_of"), limit=1)
        has_counts = bool(latest) and all(latest[-1].get(f) is not None for f in GRADE_COUNT_FIELDS)
    except Exception:  # noqa: BLE001
        has_counts = False
    if not (has_counts or row.get("grade_score") is not None):
        return None
    return {"status": "skipped_daemon_recent", "daemon_as_of": row.get("as_of"),
            "daemon_fetched_at": row.get("fetched_at"), "has_grade_counts": has_counts}


def take_snapshots(symbols: Iterable[str], store: AnalystRevisionStore, *,
                   min_interval_hours: float = DEFAULT_MIN_INTERVAL_HOURS, force: bool = False,
                   now: Optional[datetime] = None) -> Dict[str, Any]:
    """Fetch and store one observation per symbol. Never raises per symbol.

    Each symbol is stamped with its own fetch time (``now`` is a test-only
    override applied to every symbol). The recency skip counts only a
    *settled* earlier snapshot (both legs ``ok`` or ``empty``), so a leg that
    failed (``unavailable``) is retried on the next run instead of waiting out
    ``min_interval_hours``.
    """
    started = now if now is not None else _utcnow()
    results: Dict[str, Any] = {}
    for sym in dict.fromkeys(str(s).strip().upper() for s in symbols if s and str(s).strip()):
        try:
            if not force and min_interval_hours > 0:
                last = store.latest_settled_observed_at(sym)
                check_at = now if now is not None else _utcnow()
                if last is not None and _to_naive_utc(check_at) - last < timedelta(hours=min_interval_hours):
                    results[sym] = {"status": "skipped_recent", "last_settled_observed_at": _iso(last)}
                    continue
                daemon = _daemon_skip(sym, check_at, min_interval_hours)
                if daemon is not None:
                    results[sym] = daemon
                    continue
            snap = fetch_snapshot(sym, now=now)
            observed = _iso(_to_naive_utc(snap["observed_at"]))
            legs = {"target": {"status": snap["target_status"], "reason": snap["target_reason"]},
                    "grades": {"status": snap["grades_status"], "reason": snap["grades_reason"]}}
            if snap["target_status"] != STATUS_OK and snap["grades_status"] != STATUS_OK:
                results[sym] = {"status": "not_stored", "reason": "neither leg returned data",
                                "fetched_at": observed, "legs": legs}
                continue
            store.record(snap)
            results[sym] = {"status": "stored", "observed_at": observed, "legs": legs}
        except Exception as exc:  # noqa: BLE001 -- dead-letter this symbol only
            logger.warning("analyst_revisions: snapshot of %s failed: %s", sym, exc)
            results[sym] = {"status": "error", "reason": f"{type(exc).__name__}: {exc}"[:300]}
    counts: Dict[str, int] = {}
    for r in results.values():
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return {"generated_at": _iso(_to_naive_utc(started)), "counts": counts, "symbols": results}


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def _pct(a: Optional[float], b: Optional[float]) -> Optional[float]:
    if a is None or b is None or abs(a) < _DEGENERATE:
        return None
    return round((b - a) / abs(a) * 100.0, 4)


def _leg_values(row: Mapping[str, Any], leg: str) -> Dict[str, Any]:
    if leg == "target":
        return {f: row.get(f) for f in TARGET_FIELDS}
    return {**{f: row.get(f) for f in GRADE_COUNT_FIELDS}, "grade_consensus": row.get("grade_consensus")}


def _diff(a: Mapping[str, Any], b: Mapping[str, Any]) -> Dict[str, Any]:
    """Fields whose value differs between two usable observations. A field null
    on either side is a coverage gap, not a revision, so it is skipped."""
    out: Dict[str, Any] = {}
    for k in a:
        va, vb = a.get(k), b.get(k)
        if va is None or vb is None or va == vb:
            continue
        entry: Dict[str, Any] = {"from": va, "to": vb}
        if isinstance(va, (int, float)) and isinstance(vb, (int, float)):
            entry["delta"] = round(vb - va, 6)
            if k in TARGET_FIELDS:
                entry["pct"] = _pct(float(va), float(vb))
        out[k] = entry
    return out


def _leg_report(rows: List[Mapping[str, Any]], leg: str, window_start: datetime) -> Dict[str, Any]:
    status_key = f"{leg}_status"
    usable = [r for r in rows if r.get(status_key) == STATUS_OK]
    # Baseline: the last usable observation BEFORE the window (the value in
    # force when the window opened), plus every usable one inside it.
    before = [r for r in usable if r["observed_at"] < _iso(window_start)]
    inside = [r for r in usable if r["observed_at"] >= _iso(window_start)]
    series = ([before[-1]] if before else []) + inside
    if len(series) < 2:
        return {"status": "insufficient_history", "n_snapshots": len(series),
                "note": "a revision needs at least two usable snapshots; none is reported from one",
                "latest": ({"observed_at": series[-1]["observed_at"], **_leg_values(series[-1], leg)}
                           if series else None)}
    first, last = series[0], series[-1]
    revisions = []
    for a, b in zip(series, series[1:], strict=False):
        d = _diff(_leg_values(a, leg), _leg_values(b, leg))
        if d:
            revisions.append({"from_date": a["observed_at"], "to_date": b["observed_at"], "changes": d})
    return {
        "status": "ok",
        "n_snapshots": len(series),
        "baseline_before_window": bool(before),
        "from": {"observed_at": first["observed_at"], **_leg_values(first, leg)},
        "to": {"observed_at": last["observed_at"], **_leg_values(last, leg)},
        "net_change": _diff(_leg_values(first, leg), _leg_values(last, leg)),
        "revisions": revisions,
        "changed": bool(revisions),
    }


def _daemon_row_to_observation(row: Mapping[str, Any]) -> Dict[str, Any]:
    """One ``analyst_history`` row (``HistoricalStore.get_analyst_grade_history``)
    shaped like an ``AnalystRevisionStore`` observation.

    ``observed_at`` is the row's own ``fetched_at`` (our wall clock, UTC), never
    the vendor date. The target leg is ``ok`` iff any target field is stored;
    the grades leg is ``ok`` iff all five counts are, else ``unavailable`` with
    the reason (counts are never inferred from ``grade_score``). A
    ``fmp-no-data`` row is ``empty`` on both legs."""
    fetched = datetime.fromisoformat(str(row.get("fetched_at")).replace("Z", "+00:00"))
    if fetched.tzinfo is None:
        fetched = fetched.replace(tzinfo=timezone.utc)
    obs: Dict[str, Any] = {"symbol": row.get("symbol"), "observed_at": _iso(_to_naive_utc(fetched)),
                           "source": f"analyst_history:{row.get('source')}",
                           "grade_consensus": row.get("grade_consensus")}
    for f in TARGET_FIELDS + GRADE_COUNT_FIELDS:
        obs[f] = row.get(f)
    if row.get("source") == "fmp-no-data":
        obs.update(target_status=STATUS_EMPTY, target_reason="daemon recorded no FMP coverage",
                   grades_status=STATUS_EMPTY, grades_reason="daemon recorded no FMP coverage")
        return obs
    has_target = any(obs[f] is not None for f in TARGET_FIELDS)
    obs["target_status"] = STATUS_OK if has_target else STATUS_UNAVAILABLE
    obs["target_reason"] = None if has_target else "daemon_row_leg_missing"
    counts = [obs[f] for f in GRADE_COUNT_FIELDS]
    if all(c is not None for c in counts):
        obs.update(grades_status=STATUS_OK, grades_reason=None)
    elif all(c is None for c in counts) and row.get("grade_score") is not None:
        obs.update(grades_status=STATUS_UNAVAILABLE, grades_reason="daemon_row_predates_grade_columns")
    else:
        obs.update(grades_status=STATUS_UNAVAILABLE, grades_reason="daemon_row_leg_missing")
    return obs


def _merged_history(store: AnalystRevisionStore, sym: str, as_of: datetime) -> List[Dict[str, Any]]:
    """This store's observations plus the daemon's ``analyst_history`` rows,
    oldest first, all at or before ``as_of``.

    One settled observation per symbol per UTC date: when both stores hold one
    for the same date this store's row wins. A daemon-side read failure
    degrades to this store alone. Raises only if THIS store is unreadable."""
    rows = store.history(sym, as_of=as_of)
    try:
        daemon_rows = _daemon_store().get_analyst_grade_history(
            sym, as_of=_to_naive_utc(as_of).date().isoformat())
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.info("analyst_revisions: daemon history unavailable for %s: %s", sym, exc)
        daemon_rows = []
    settled = (STATUS_OK, STATUS_EMPTY)
    own_days = {r["observed_at"][:10] for r in rows
                if r.get("target_status") in settled and r.get("grades_status") in settled}
    cutoff = _iso(_to_naive_utc(as_of))
    merged = list(rows)
    for drow in daemon_rows:
        try:
            obs = _daemon_row_to_observation(drow)
        except (TypeError, ValueError):
            continue
        if obs["observed_at"] > cutoff or obs["observed_at"][:10] in own_days:
            continue
        merged.append(obs)
    merged.sort(key=lambda r: r["observed_at"])
    return merged


class _EmptyRevisionStore:
    """Stands in for ``AnalystRevisionStore`` when its table does not exist yet
    but the daemon's ``analyst_history`` has rows to report from."""

    def history(self, symbol: str, *, as_of: Optional[datetime] = None) -> List[Dict[str, Any]]:
        return []

    def symbols(self) -> List[str]:
        return []


def _daemon_has_rows(sym: str) -> bool:
    try:
        return bool(_daemon_store().get_analyst_grade_history(sym, limit=1))
    except Exception:  # noqa: BLE001
        return False


def _daemon_report_symbols() -> List[str]:
    try:
        return list(_daemon_store().analyst_symbols_with_grade_counts())
    except Exception as exc:  # noqa: BLE001
        logger.info("analyst_revisions: daemon symbols unavailable: %s", exc)
        return []


def revision_report(store: AnalystRevisionStore, symbols: Iterable[str], *, days: int = DEFAULT_REPORT_DAYS,
                    as_of: Optional[datetime] = None) -> Dict[str, Any]:
    """Target/grade changes over ``[as_of - days, as_of]`` per symbol.

    Only observations at or before ``as_of`` are read (point-in-time). Never a
    revision from one snapshot. A read failure degrades that symbol to
    ``unavailable``; never raises.
    """
    as_of_dt = _to_naive_utc(as_of or datetime.now(timezone.utc))
    window_start = as_of_dt - timedelta(days=max(0, int(days)))
    out: Dict[str, Any] = {}
    for sym in dict.fromkeys(str(s).strip().upper() for s in symbols if s and str(s).strip()):
        try:
            rows = _merged_history(store, sym, as_of_dt)
        except Exception as exc:  # noqa: BLE001
            out[sym] = {"status": "unavailable", "reason": f"store unreadable: {type(exc).__name__}: {exc}"[:300]}
            continue
        target = _leg_report(rows, "target", window_start)
        grades = _leg_report(rows, "grades", window_start)
        if target["status"] == "insufficient_history" and grades["status"] == "insufficient_history":
            status = "insufficient_history"
        else:
            status = "ok"
        out[sym] = {"status": status, "n_snapshots_total": len(rows), "target": target, "grades": grades}
    return {"as_of": _iso(as_of_dt), "window": {"from": _iso(window_start), "to": _iso(as_of_dt), "days": days},
            "source": (f"{SOURCE}:/price-target-consensus + {SOURCE}:/grades-consensus (our dated snapshots: "
                       "analyst_revision_snapshots + the daemon's analyst_history)"),
            "symbols": out}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def default_universe() -> Tuple[List[str], str]:
    """The tracked universe via ``build_universe_detailed()``, with a cache-only
    Robinhood snapshot (never a login). Returns ``(symbols, note)``."""
    from pipeline.advisory_inputs import build_universe_detailed

    note = "build_universe_detailed() with the cached Robinhood snapshot"
    snapshot = None
    try:
        from data.robinhood_portfolio import fetch_account_snapshot
        snapshot = fetch_account_snapshot(allow_live_fetch=False)
    except Exception as exc:  # noqa: BLE001 -- no cache: held positions unknown, say so
        note = f"build_universe_detailed() WITHOUT held positions (no cached Robinhood snapshot: {exc})"
    return list(build_universe_detailed(snapshot).symbols), note


def _store_file_exists() -> bool:
    """True unless the store is a SQLite file that does not exist yet (the
    normal state before the first snapshot run). Non-SQLite backends: True."""
    import os.path
    from db_config import sqlite_file_path
    path = sqlite_file_path(resolve_database_url())
    return path is None or os.path.exists(path)


def _parse_as_of(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _split(raw: Optional[str]) -> List[str]:
    return [s.strip().upper() for s in (raw or "").split(",") if s.strip()]


def _render_report_text(rep: Mapping[str, Any]) -> str:
    lines = [f"Analyst revisions {rep['window']['from']} .. {rep['window']['to']}"]
    for sym, v in rep["symbols"].items():
        if v.get("status") == "unavailable":
            lines.append(f"{sym}: unavailable ({v.get('reason')})")
            continue
        for leg in ("target", "grades"):
            lr = v[leg]
            if lr["status"] != "ok":
                lines.append(f"{sym} {leg}: {lr['status']} ({lr['n_snapshots']} snapshot(s))")
                continue
            lines.append(f"{sym} {leg}: {lr['from']['observed_at']} -> {lr['to']['observed_at']} "
                         f"{'changed' if lr['changed'] else 'no change'}")
            for k, ch in lr["net_change"].items():
                lines.append(f"    {k}: {ch['from']} -> {ch['to']}")
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Dated FMP analyst-consensus snapshots and revision reports.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("snapshot", help="fetch and store one observation per symbol")
    s.add_argument("--symbols", help="comma-separated (default: the tracked universe)")
    s.add_argument("--min-interval-hours", type=float, default=DEFAULT_MIN_INTERVAL_HOURS,
                   help=f"skip a symbol observed within this many hours (default {DEFAULT_MIN_INTERVAL_HOURS:g})")
    s.add_argument("--force", action="store_true",
                   help="ignore --min-interval-hours and download even a symbol the daemon stored today "
                        "(an explicit double pull)")
    s.add_argument("--json", action="store_true")
    r = sub.add_parser("report", help="target/grade changes between stored snapshots")
    r.add_argument("--symbols", help="comma-separated (default: every symbol in the store)")
    r.add_argument("--days", type=int, default=DEFAULT_REPORT_DAYS, help=f"window (default {DEFAULT_REPORT_DAYS})")
    r.add_argument("--as-of", help="ISO timestamp; ignore snapshots after it (default: now)")
    r.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    if args.cmd == "snapshot":
        if args.symbols:
            symbols, note = _split(args.symbols), "argument"
        else:
            try:
                symbols, note = default_universe()
            except Exception as exc:  # noqa: BLE001
                print(json.dumps({"error": f"tracked universe unavailable: {type(exc).__name__}: {exc}"}))
                return 2
        if not symbols:
            print(json.dumps({"error": "no symbols to snapshot", "symbols_source": note}))
            return 2
        try:
            store = AnalystRevisionStore()
        except Exception as exc:  # noqa: BLE001
            print(json.dumps({"error": f"store unavailable: {type(exc).__name__}: {exc}"}))
            return 2
        result = take_snapshots(symbols, store, min_interval_hours=args.min_interval_hours, force=args.force)
        result["symbols_source"] = note
        print(json.dumps(result, indent=2, sort_keys=True) if args.json
              else "\n".join(f"{k}: {v['status']}" for k, v in result["symbols"].items()))
        # Exit 2 when no symbol was stored or legitimately skipped (every one
        # failed or had nothing): the JSON above still says why, per symbol.
        usable = (result["counts"].get("stored", 0) + result["counts"].get("skipped_recent", 0)
                  + result["counts"].get("skipped_daemon_recent", 0))
        return 0 if usable else 2

    try:
        as_of = _parse_as_of(args.as_of)
    except ValueError as exc:
        print(json.dumps({"error": f"bad --as-of: {exc}"}))
        return 2
    if args.days < 0:
        print(json.dumps({"error": "--days must be >= 0"}))
        return 2
    try:
        store = AnalystRevisionStore(readonly=True)
        has_table = store.table_exists()
    except Exception as exc:  # noqa: BLE001 -- e.g. the SQLite file does not exist yet
        has_table = False
        store_error = f"{type(exc).__name__}: {exc}"
    else:
        store_error = None
    if store_error is not None and _store_file_exists():
        # The DB exists but cannot be opened read-only: a real failure, not
        # "no history yet".
        print(json.dumps({"error": f"store unreadable: {store_error}", "status": "unavailable"}))
        return 2
    explicit = _split(args.symbols)
    daemon_known = set(_daemon_report_symbols()) | {s for s in explicit if _daemon_has_rows(s)}
    if not has_table and daemon_known:
        # The snapshots table is absent but the daemon's analyst_history has
        # rows: report from those alone.
        store = _EmptyRevisionStore()
        has_table = True
    if not has_table:
        # Nothing has ever been snapshotted (or the DB cannot be opened): that is
        # "no history", said plainly, never an empty "no revisions".
        print(json.dumps({"status": "insufficient_history",
                          "reason": "no analyst snapshots stored yet (run the snapshot subcommand)",
                          "store_error": store_error, "symbols": {s: {"status": "insufficient_history",
                                                                      "n_snapshots_total": 0}
                                                                  for s in _split(args.symbols)}},
                         indent=2, sort_keys=True))
        return 0
    try:
        symbols = explicit or sorted(set(store.symbols()) | daemon_known)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"error": f"store unreadable: {type(exc).__name__}: {exc}", "status": "unavailable"}))
        return 2
    if not symbols:
        print(json.dumps({"status": "insufficient_history", "reason": "the store holds no snapshots yet",
                          "symbols": {}}))
        return 0
    rep = revision_report(store, symbols, days=args.days, as_of=as_of)
    print(json.dumps(rep, indent=2, sort_keys=True) if args.json else _render_report_text(rep))
    # Exit 2 when every symbol's history could not be read. insufficient_history
    # is an honest answer, not a failure, so it exits 0.
    all_failed = all(v.get("status") == "unavailable" for v in rep["symbols"].values())
    return 2 if all_failed else 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
