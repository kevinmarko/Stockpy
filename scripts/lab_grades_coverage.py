"""
scripts/lab_grades_coverage.py
==============================
RESEARCH ONLY. A free-to-read coverage check for FMP ``/grades`` (per-event
analyst rating changes) over the paper lab's candidate universe, run before
anyone registers wave-3 idea #1 (analyst rating-change drift;
``.claude/lab_wave3_strategy_shortlist.md``). It registers no study, computes
no return, writes no signal and trades nothing.

What it does
------------
1. Reads the lab universe (``OUTPUT_DIR/lab_studies/lab_candidates.txt``, the
   write-once snapshot ``scripts/lab_scheduler.py`` uses; ``--candidates-file``
   overrides).
2. Fetches ``/grades?symbol=X`` for each name, one call per name, through the
   shared FMP client (``data.fmp_client.grades`` -> ``_fmp_get``: one throttle,
   one ledger) inside ONE admitted bulk job (``data.fmp_usage.admit``). A refused
   job exits 75 with nothing fetched or written.
3. Saves a dated raw snapshot (gzip JSON) under
   ``LOCAL_DATA_ROOT/lab_caches/grades`` and reuses a same-day snapshot of the
   same universe instead of refetching.
4. Reports, per calendar year: events, upgrades, downgrades, distinct names with
   at least one event and their share of the universe; per-name fetch status
   (``ok`` / ``empty`` / ``fetch_failed`` / ``not_fetched``) and the earliest
   event date.

A name whose fetch failed or was never fetched is "unavailable": it is never
counted as a name with zero events, and the coverage share is shown both over the
whole universe and over the names that were actually read (CONSTRAINT #4).

Point-in-time
-------------
One snapshot cannot show whether the history is point-in-time. ``--diff OLD``
compares an older snapshot with the newest one and counts events dated BEFORE
the old snapshot's date that appear only in the new one: rows FMP back-filled
into history after the fact. Zero back-filled rows over a meaningful gap is
evidence of a stable log; any are evidence the history is rewritten. It still
cannot show what FMP's dates meant when they were recorded.

Exit codes: 0 report written, 1 error or nothing readable, 75 job not admitted.

Usage::

    python -m scripts.lab_grades_coverage --dry-run
    python -m scripts.lab_grades_coverage --limit 25          # trial, own snapshot file
    python -m scripts.lab_grades_coverage [--json] [--force]  # full run, after 20:00 ET
    python -m scripts.lab_grades_coverage --diff <OLD_SNAPSHOT.json.gz> [--json]
"""
from __future__ import annotations

import argparse
import gzip
import json
import logging
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_NOT_ADMITTED = 75

SNAPSHOT_VERSION = 1
JOB_NAME = "lab_grades_coverage"

#: Admission estimate per name (bytes). A guess: the ledger measures the real
#: size; the first real run should replace this with the measured mean.
ESTIMATE_BYTES_PER_NAME = 120_000  # measured live: one name (PG) was ~51 KB for 388 events, so a safe over-estimate

STATUS_OK = "ok"
STATUS_EMPTY = "empty"
STATUS_FAILED = "fetch_failed"
STATUS_NOT_FETCHED = "not_fetched"

_ROW_KEY_FIELDS = ("symbol", "date", "gradingCompany", "previousGrade", "newGrade", "action")

Fetcher = Callable[..., Any]


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------

def default_candidates_path() -> Path:
    from scripts import lab_backtest as bt

    return Path(bt.default_output_dir()) / "lab_studies" / "lab_candidates.txt"


def read_universe(path: Path, limit: Optional[int] = None) -> List[str]:
    from scripts import lab_backtest as bt

    names = bt.read_candidates_file(Path(path))
    return names[:limit] if limit else names


def snapshot_dir() -> Path:
    from settings import settings

    return Path(settings.LOCAL_DATA_ROOT).expanduser() / "lab_caches" / "grades"


def snapshot_path(directory: Path, day: str, limit: Optional[int]) -> Path:
    suffix = f"_limit{int(limit)}" if limit else ""
    return Path(directory) / f"grades_{day}{suffix}.json.gz"


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

def parse_event_date(value: Any) -> Optional[date]:
    """``YYYY-MM-DD`` (a longer timestamp is cut to its date); else ``None``."""
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def normalize_action(value: Any) -> str:
    return str(value).strip().lower() if isinstance(value, str) else ""


def clean_rows(payload: Any, symbol: str) -> Optional[List[Dict[str, Any]]]:
    """The dict rows of a ``/grades`` payload, or ``None`` when the payload is
    not a list (a failure, never an empty history). Non-dict members drop."""
    if not isinstance(payload, list):
        return None
    out: List[Dict[str, Any]] = []
    for r in payload:
        if not isinstance(r, dict):
            continue
        row = {k: r.get(k) for k in _ROW_KEY_FIELDS}
        row["symbol"] = row.get("symbol") or symbol
        out.append(row)
    return out


def row_key(row: Mapping[str, Any]) -> Tuple[Any, ...]:
    """Identity of one event; the date is normalized to YYYY-MM-DD so a format
    change alone never reads as a back-fill."""
    parts = []
    for k in _ROW_KEY_FIELDS:
        v = row.get(k)
        if k == "date":
            d = parse_event_date(v)
            v = d.isoformat() if d else v
        parts.append(str(v or ""))
    return tuple(parts)


# ---------------------------------------------------------------------------
# Fetch
# ---------------------------------------------------------------------------

def fetch_grades(symbols: Sequence[str], fetch: Fetcher, *, job: Any = None
                 ) -> Dict[str, Dict[str, Any]]:
    """One call per name. ``{symbol: {"status", "rows", "error"?}}``.

    An exception or a non-list payload is ``fetch_failed`` (never empty). After a
    request skipped with zero network (no key, cooldown, dead endpoint) or a
    refused job request, the remaining names are ``not_fetched``: a skip is not
    a failed attempt per name."""
    from data.fmp_client import FMPRequestSkipped

    out: Dict[str, Dict[str, Any]] = {}
    stopped = False
    for sym in symbols:
        if not stopped and job is not None and job.request_refusal():
            stopped = True  # the job's reservation is used or the quota stop is on
        if stopped:
            out[sym] = {"status": STATUS_NOT_FETCHED, "rows": []}
            continue
        try:
            payload = fetch(sym, job=job) if job is not None else fetch(sym)
        except FMPRequestSkipped as exc:
            cause = str(getattr(exc, "cause", "") or "unknown")
            out[sym] = {"status": STATUS_NOT_FETCHED, "rows": [], "cause": cause, "error": str(exc)[:200]}
            # dead_param_value is latched for this one symbol value only: carry on.
            # Every other cause (no_api_key, cooldown, dead_endpoint, not_in_plan,
            # not_admitted, local_cap) ends the run.
            if cause != "dead_param_value":
                stopped = True
            continue
        except Exception as exc:  # noqa: BLE001 -- one bad name never aborts the run
            out[sym] = {"status": STATUS_FAILED, "rows": [], "error": f"{type(exc).__name__}: {exc}"[:200]}
            continue
        rows = clean_rows(payload, sym)
        if rows is None:
            out[sym] = {"status": STATUS_FAILED, "rows": [], "error": "payload was not a list"}
        elif not rows:
            out[sym] = {"status": STATUS_EMPTY, "rows": []}
        else:
            out[sym] = {"status": STATUS_OK, "rows": rows}
    return out


# ---------------------------------------------------------------------------
# Snapshots
# ---------------------------------------------------------------------------

def write_snapshot(path: Path, names: Mapping[str, Dict[str, Any]], universe: Sequence[str],
                   *, day: str, limit: Optional[int], now: Optional[datetime] = None) -> None:
    payload = {
        "version": SNAPSHOT_VERSION,
        "date": day,
        "fetched_at": (now or datetime.now(timezone.utc)).isoformat(),
        "limit": limit,
        "universe": list(universe),
        "names": dict(names),
    }
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as fh:
        json.dump(payload, fh, sort_keys=True)
    tmp.replace(path)


def load_snapshot(path: Path) -> Optional[Dict[str, Any]]:
    """The snapshot dict, or ``None`` for a missing, unreadable or wrong-shape file."""
    try:
        with gzip.open(Path(path), "rt", encoding="utf-8") as fh:
            snap = json.load(fh)
    except (OSError, ValueError, EOFError):
        return None
    if not isinstance(snap, dict) or not isinstance(snap.get("names"), dict) \
            or parse_event_date(snap.get("date")) is None:
        return None
    return snap


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def _share(num: int, den: int) -> Optional[float]:
    return round(num / den, 4) if den > 0 else None


def build_report(snapshot: Mapping[str, Any]) -> Dict[str, Any]:
    """Coverage numbers from one snapshot. No returns, nothing is scored."""
    names: Mapping[str, Dict[str, Any]] = snapshot["names"]
    universe = list(snapshot.get("universe") or names.keys())
    status_counts = Counter(str((names.get(s) or {}).get("status", STATUS_NOT_FETCHED)) for s in universe)
    readable = [s for s in universe if (names.get(s) or {}).get("status") in (STATUS_OK, STATUS_EMPTY)]

    per_year: Dict[int, Dict[str, Any]] = defaultdict(
        lambda: {"events": 0, "upgrades": 0, "downgrades": 0, "names": set()})
    earliest: Dict[str, Optional[str]] = {}
    undated = 0
    for sym in universe:
        entry = names.get(sym) or {}
        first: Optional[date] = None
        for row in entry.get("rows") or []:
            d = parse_event_date(row.get("date"))
            if d is None:
                undated += 1
                continue
            y = per_year[d.year]
            y["events"] += 1
            act = normalize_action(row.get("action"))
            if act == "upgrade":
                y["upgrades"] += 1
            elif act == "downgrade":
                y["downgrades"] += 1
            y["names"].add(sym)
            if first is None or d < first:
                first = d
        earliest[sym] = first.isoformat() if first else None

    years = []
    for yr in sorted(per_year):
        y = per_year[yr]
        n = len(y["names"])
        years.append({
            "year": yr, "events": y["events"], "upgrades": y["upgrades"], "downgrades": y["downgrades"],
            "names_with_event": n,
            "share_of_universe": _share(n, len(universe)),
            "share_of_readable": _share(n, len(readable)),
        })
    dated = [v for v in earliest.values() if v]
    per_name = {s: {"status": (names.get(s) or {}).get("status", STATUS_NOT_FETCHED),
                    "events": len((names.get(s) or {}).get("rows") or []),
                    "earliest": earliest.get(s)} for s in universe}
    return {
        "snapshot_date": snapshot.get("date"),
        "fetched_at": snapshot.get("fetched_at"),
        "universe_size": len(universe),
        "readable_names": len(readable),
        "status_counts": {k: status_counts.get(k, 0) for k in
                          (STATUS_OK, STATUS_EMPTY, STATUS_FAILED, STATUS_NOT_FETCHED)},
        "unavailable_names": sorted(s for s in universe if s not in set(readable)),
        "earliest_event": min(dated) if dated else None,
        "undated_rows": undated,
        "years": years,
        "per_name": per_name,
        "point_in_time_note": ("One snapshot cannot prove point-in-time status: the history may have been "
                               "back-filled before this fetch. Re-run later and compare with --diff."),
    }


def report_lines(report: Mapping[str, Any]) -> List[str]:
    sc = report["status_counts"]
    lines = [
        f"FMP /grades coverage, snapshot {report['snapshot_date']} (research only; no return computed)",
        f"universe {report['universe_size']} names: ok {sc[STATUS_OK]}, empty {sc[STATUS_EMPTY]}, "
        f"fetch_failed {sc[STATUS_FAILED]}, not_fetched {sc[STATUS_NOT_FETCHED]}",
        f"earliest event: {report['earliest_event'] or 'unavailable'}; undated rows: {report['undated_rows']}",
        "failed / not-fetched names are UNAVAILABLE, not zero events; "
        "share_readable is over ok+empty names only",
        f"{'year':>6} {'events':>8} {'up':>7} {'down':>7} {'names':>6} {'of_univ':>8} {'of_read':>8}",
    ]
    for y in report["years"]:
        def pct(v: Optional[float]) -> str:
            return "n/a" if v is None else f"{100 * v:.1f}%"
        lines.append(f"{y['year']:>6} {y['events']:>8} {y['upgrades']:>7} {y['downgrades']:>7} "
                     f"{y['names_with_event']:>6} {pct(y['share_of_universe']):>8} {pct(y['share_of_readable']):>8}")
    lines.append(report["point_in_time_note"])
    return lines


# ---------------------------------------------------------------------------
# Diff (point-in-time test)
# ---------------------------------------------------------------------------

def diff_snapshots(old: Mapping[str, Any], new: Mapping[str, Any]) -> Dict[str, Any]:
    """Events dated before the OLD snapshot's date that exist only in the NEW one.

    Compared over names read OK-or-empty in BOTH snapshots (a name that failed in
    either is skipped, never read as "no new events"). Matching is on the full
    row key, so a corrected grade is one removed and one added row."""
    old_day = parse_event_date(old.get("date"))
    new_day = parse_event_date(new.get("date"))
    if old_day is None or new_day is None:
        raise ValueError("both snapshots need a valid date")
    readable = (STATUS_OK, STATUS_EMPTY)
    common = sorted(s for s in new["names"]
                    if (new["names"][s] or {}).get("status") in readable
                    and ((old["names"].get(s) or {}).get("status") in readable))
    skipped = sorted((set(new["names"]) | set(old["names"])) - set(common))
    backfilled: List[Dict[str, Any]] = []
    removed = 0
    pre_total = 0
    for sym in common:
        old_keys = {row_key(r) for r in old["names"][sym].get("rows") or []}
        new_rows = new["names"][sym].get("rows") or []
        new_keys = {row_key(r) for r in new_rows}
        for r in new_rows:
            d = parse_event_date(r.get("date"))
            if d is None or d >= old_day:
                continue
            pre_total += 1
            if row_key(r) not in old_keys:
                backfilled.append(r)
        for r in old["names"][sym].get("rows") or []:
            d = parse_event_date(r.get("date"))
            if d is not None and d < old_day and row_key(r) not in new_keys:
                removed += 1
    by_year = Counter(parse_event_date(r["date"]).year for r in backfilled)  # type: ignore[union-attr]
    by_name = Counter(r["symbol"] for r in backfilled)
    gap_days = (new_day - old_day).days
    return {
        "old_snapshot_date": old_day.isoformat(),
        "new_snapshot_date": new_day.isoformat(),
        "gap_days": gap_days,
        "names_compared": len(common),
        "names_skipped": skipped,
        "events_before_old_date_in_new": pre_total,
        "backfilled_events": len(backfilled),
        "backfilled_share": _share(len(backfilled), pre_total),
        "removed_events": removed,
        "backfilled_by_year": {str(y): c for y, c in sorted(by_year.items())},
        "backfilled_names": len(by_name),
        "backfilled_top_names": dict(by_name.most_common(10)),
        "note": ("Zero back-filled events over a short gap is weak evidence; one snapshot pair cannot "
                 "prove point-in-time status, and it says nothing about what each date meant when "
                 "FMP first recorded it."),
    }


def diff_lines(d: Mapping[str, Any]) -> List[str]:
    return [
        f"/grades back-fill test: snapshot {d['old_snapshot_date']} vs {d['new_snapshot_date']} "
        f"({d['gap_days']} days apart)",
        f"names compared {d['names_compared']} (skipped, unreadable in either: {len(d['names_skipped'])})",
        f"events dated before {d['old_snapshot_date']} in the new snapshot: {d['events_before_old_date_in_new']}",
        f"of those, absent from the old snapshot (back-filled): {d['backfilled_events']} "
        f"in {d['backfilled_names']} names; removed since: {d['removed_events']}",
        f"back-filled by year: {d['backfilled_by_year']}",
        d["note"],
    ]


# ---------------------------------------------------------------------------
# Job admission
# ---------------------------------------------------------------------------

def admit_job(symbols: Sequence[str], *, force: bool = False) -> Any:
    """Admit ONE job for the whole list; raises ``fmp_usage.NotAdmitted`` (exit
    75) unless every name is admitted, before any request."""
    from data import fmp_usage

    estimates = {s: ESTIMATE_BYTES_PER_NAME for s in symbols}
    allowance_mb = max(1.0, 0.1 * ESTIMATE_BYTES_PER_NAME * len(estimates) / fmp_usage.MB)
    job = fmp_usage.admit(JOB_NAME, estimates, refetch_allowance_mb=allowance_mb, force=force)
    print(job.describe(), file=sys.stderr)
    return job.require_complete()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--candidates-file", type=Path, default=None,
                   help="one symbol per line (default OUTPUT_DIR/lab_studies/lab_candidates.txt)")
    p.add_argument("--limit", type=int, default=None, help="first N names only (a trial; its own snapshot file)")
    p.add_argument("--dry-run", action="store_true", help="print the plan; no admission, fetch or write")
    p.add_argument("--json", action="store_true", help="print the report as JSON")
    p.add_argument("--force", action="store_true", help="lift the 20:00-04:00 ET bulk-hours rule only")
    p.add_argument("--snapshot-dir", type=Path, default=None, help="override LOCAL_DATA_ROOT/lab_caches/grades")
    p.add_argument("--diff", type=Path, default=None, metavar="OLD_SNAPSHOT",
                   help="compare OLD_SNAPSHOT with the newest snapshot (or --new-snapshot); no fetch")
    p.add_argument("--new-snapshot", type=Path, default=None, help="the newer file for --diff")
    return p


def _emit(obj: Dict[str, Any], lines: Iterable[str], as_json: bool) -> None:
    if as_json:
        print(json.dumps(obj, indent=2, sort_keys=True, default=str))
    else:
        print("\n".join(lines))


def run_diff(args: argparse.Namespace, directory: Path) -> int:
    old = load_snapshot(args.diff)
    if old is None:
        print(f"cannot read old snapshot {args.diff}", file=sys.stderr)
        return EXIT_ERROR
    new_path = args.new_snapshot
    if new_path is None:
        full = sorted(p for p in Path(directory).glob("grades_*.json.gz") if "_limit" not in p.name)
        new_path = full[-1] if full else None
    new = load_snapshot(new_path) if new_path else None
    if new is None:
        print("no readable newer snapshot (pass --new-snapshot)", file=sys.stderr)
        return EXIT_ERROR
    if Path(new_path).resolve() == Path(args.diff).resolve() or new["date"] <= old["date"]:
        print("the newer snapshot must be dated after the old one", file=sys.stderr)
        return EXIT_ERROR
    result = diff_snapshots(old, new)
    _emit(result, diff_lines(result), args.json)
    return EXIT_OK


def main(argv: Optional[Sequence[str]] = None, *, fetch: Optional[Fetcher] = None,
         today: Optional[date] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")
    directory = args.snapshot_dir or snapshot_dir()
    if args.diff:
        return run_diff(args, directory)

    cand = args.candidates_file or default_candidates_path()
    try:
        universe = read_universe(cand, args.limit)
    except FileNotFoundError:
        print(f"candidates file not found: {cand}", file=sys.stderr)
        return EXIT_ERROR
    if not universe:
        print(f"no symbols in {cand}", file=sys.stderr)
        return EXIT_ERROR

    day = (today or date.today()).isoformat()
    path = snapshot_path(directory, day, args.limit)
    snap = load_snapshot(path)
    same = snap is not None and list(snap.get("universe") or []) == universe
    if same:
        todo = [s for s in universe
                if (snap["names"].get(s) or {}).get("status") in (STATUS_FAILED, STATUS_NOT_FETCHED, None)]
    else:
        todo = list(universe)
    reusable = same and not todo

    if args.dry_run:
        plan = {"dry_run": True, "universe_size": len(universe), "calls": len(todo),
                "estimate_mb": round(len(todo) * ESTIMATE_BYTES_PER_NAME / 1e6, 1),
                "snapshot": str(path), "snapshot_reused": reusable, "merge_into_existing": same and bool(todo),
                "candidates_file": str(cand)}
        _emit(plan, [f"dry run: {plan['calls']} /grades calls for {plan['universe_size']} names "
                     f"(about {plan['estimate_mb']} MB, estimated); snapshot {path} "
                     f"{'would be reused' if reusable else 'would be merged' if plan['merge_into_existing'] else 'would be written'}"],
              args.json)
        return EXIT_OK

    if not reusable:
        if fetch is None:
            from data import fmp_client

            fetch = fmp_client.grades
        from data.fmp_usage import NotAdmitted

        try:
            job = admit_job(todo, force=args.force)
        except NotAdmitted as exc:
            print(f"FMP job not admitted; nothing fetched or written: {exc}", file=sys.stderr)
            return exc.exit_code
        try:
            fetched = fetch_grades(todo, fetch, job=job if getattr(job, "metered", False) else None)
        finally:
            job.close()
        names = dict(snap["names"]) if same else {}
        names.update(fetched)  # ok/empty rows already paid for are kept
        try:
            write_snapshot(path, names, universe, day=day, limit=args.limit)
        except OSError as exc:
            print(f"snapshot {path} could not be written: {exc}", file=sys.stderr)
            return EXIT_ERROR
        snap = load_snapshot(path)
        if snap is None:
            print(f"snapshot {path} could not be read back after writing", file=sys.stderr)
            return EXIT_ERROR
    else:
        print(f"reusing same-day snapshot {path} (no unavailable names)", file=sys.stderr)

    report = build_report(snap)  # type: ignore[arg-type]
    report["snapshot_path"] = str(path)
    _emit(report, report_lines(report) + [f"snapshot: {path}"], args.json)
    if report["readable_names"] == 0:
        print("no name was readable: coverage is unavailable, not zero", file=sys.stderr)
        return EXIT_ERROR
    return EXIT_OK


if __name__ == "__main__":
    from scripts._bootstrap import bootstrap

    bootstrap()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    raise SystemExit(main())
