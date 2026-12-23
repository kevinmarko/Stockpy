"""
scripts/lab_report.py
=====================
Progress of the F1 and F2 live shadows (``docs/experiments/f1_volatility.md``,
``f2_bands.md``): how much has been recorded and how far it is from the
registered sample.

    python scripts/lab_report.py --study f1|f2 [--json]

Counts only. It prints no loss, coverage, miss rate, width, alpha or any
difference between models or bands: neither study is read here. For F1 it also
prints the largest relative gap between a stored forecast and the same forecast
recomputed later, which is a data check. Reads only. Exit 0, also when nothing
is recorded yet; 1 when the shadow database cannot be read.
"""
from __future__ import annotations

import argparse
import importlib
import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

MODULES = {"f1": "validation.lab_vol_shadow", "f2": "forecasting.forecast_band_shadow"}
NOTHING = "nothing recorded yet"
_BANNED = re.compile(r"(^|_)(loss|losses|qlike|mse|coverage|miss|misses|width|alpha|delta)(_|$)")


def counts_only(value: Any) -> Any:
    """Integers and dates from a ``progress()`` result; anything else (a float,
    or a key naming a result) is dropped."""
    if isinstance(value, dict):
        return {str(k): counts_only(v) for k, v in value.items()
                if not _BANNED.search(str(k).lower()) and counts_only(v) is not None}
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return value
    return None


def _f1_checks(conn: sqlite3.Connection, progress: Dict[str, Any]) -> Dict[str, Any]:
    gap = conn.execute(
        "SELECT MAX(ABS(forecast_recheck - forecast) / forecast) FROM vol_forecasts "
        "WHERE forecast_recheck IS NOT NULL AND forecast > 0").fetchone()[0]
    return {
        "windows_to_target_for_the_furthest_name": max(
            0, progress["target_windows"] - progress["max_windows_per_symbol"]),
        "max_recheck_relative_gap": gap,
    }


def _db_path() -> Optional[str]:
    from db_config import resolve_lab_forecast_shadow_database_url, sqlite_file_path

    url, _reason = resolve_lab_forecast_shadow_database_url()
    return sqlite_file_path(url) if url else None


def report(study: str, db_path: Optional[Path] = None) -> Dict[str, Any]:
    """``{"study", "status"[, "progress", ...]}``. Raises on a damaged database."""
    empty = {"study": study, "status": NOTHING}
    try:
        module = importlib.import_module(MODULES[study])
        path = db_path or _db_path()
    except (ImportError, AttributeError) as exc:
        return {**empty, "reason": f"not available: {exc}"}
    if not path or not Path(path).exists():
        return {**empty, "reason": "no shadow database"}
    from db_config import sqlite_readonly_uri

    conn = sqlite3.connect(sqlite_readonly_uri(str(path)), uri=True, timeout=30)
    try:
        progress = counts_only(module.progress(conn))
        extra = _f1_checks(conn, progress) if study == "f1" else {}
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc):
            raise
        return {**empty, "reason": "this study's tables do not exist yet"}
    finally:
        conn.close()
    return {"study": study, "status": "recording", "progress": progress, **extra}


def _lines(value: Any, indent: int = 0) -> List[str]:
    out: List[str] = []
    for key, item in value.items():
        label = " " * indent + str(key).replace("_", " ")
        if isinstance(item, dict):
            out.append(label + ":")
            out.extend(_lines(item, indent + 2))
        else:
            out.append(f"{label}: {'not measured' if item is None else item}")
    return out


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="lab_report", description="F1 and F2 live shadow progress.")
    parser.add_argument("--study", choices=sorted(MODULES), required=True)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--db", type=Path, default=None, help="shadow database (default: the live one)")
    args = parser.parse_args(argv)
    try:
        result = report(args.study, args.db)
    except Exception as exc:  # noqa: BLE001 -- say it, never a traceback or a guess
        print(f"lab report: the shadow database cannot be read: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2) if args.json else "\n".join(_lines(result)))
    return 0


if __name__ == "__main__":
    from scripts._bootstrap import bootstrap

    bootstrap()
    raise SystemExit(main())
