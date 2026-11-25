"""
scripts/build_lab_universe.py
=============================
Builds the paper lab's fixed research universe: the N most liquid stocks in
``price_bars`` by median daily dollar volume over a trailing window that ends
on an as-of date (default: the 500 names over 60 sessions).

Why this exists
---------------
The paper lab (``docs/experiments/lab_README.md``) tests cross-sectional
strategies (L1 momentum, L2 ML ranker, L3 quality) against near-twin controls.
They need one shared universe that is

* broad, so results are not dominated by the live 27-name high-yield list;
* liquid, so a $5,000 sleeve's fills match the cost model;
* fixed in advance, so nobody can pick names after seeing results; and
* point in time, so the Phase 1 backtest can rebuild it at each past
  rebalance date with exactly the same rule: ``--as-of`` from ``price_bars``
  (which starts 2014-12), or :func:`select_universe` on the vendor bars the
  backtest downloads for earlier dates.

The rule (pre-registered in the study files, not tuned afterwards)
------------------------------------------------------------------
1. Window: the last ``--window`` trading sessions on or before ``--as-of``.
   A session is a date on which SPY has a bar, so a symbol missing a day is
   counted as missing, not silently skipped.
2. Coverage: a symbol needs a usable bar (close > 0 and volume > 0) on at
   least ``--min-coverage`` of those sessions (default 0.9).
3. Price floor: its last close in the window is at least ``--min-price``
   (default $5), to keep out names whose spreads swamp the cost model.
4. Exclusions: symbols listed in ``--exclude-file`` are removed. The default
   file, ``docs/experiments/lab_universe_exclude.txt``, lists ETFs, funds and
   index proxies; ``price_bars`` has no asset-type column, so that reviewed
   list is how ETFs are kept out. The file is read, never written.
5. Rank: median of ``close * volume`` over the covered sessions, highest
   first; ties broken by symbol so the result is deterministic. Keep the top
   ``--size``.

Dollar volume uses the stored ``close`` column. Splits change price and volume
in opposite directions, so the product is stable across a split day.

Safety
------
* The database is opened **read-only** (SQLite URI ``mode=ro``). Nothing in
  the database is changed.
* Dry run by default: the result is printed. A snapshot file is written only
  when ``--write PATH`` is given, and an existing file is never overwritten
  unless ``--force`` is passed too.
* Never fabricates data. A symbol without enough bars is dropped and counted
  in the report; if fewer than ``--size`` names qualify, the snapshot holds
  what qualified and says so (``short_by``).

Usage
-----
    python scripts/build_lab_universe.py                      # dry run, latest date
    python scripts/build_lab_universe.py --as-of 2026-12-31   # dry run, fixed date
    python scripts/build_lab_universe.py --as-of 2026-12-31 \\
        --write docs/experiments/lab_universe_2026-12-31.json  # save the snapshot
    python scripts/build_lab_universe.py --json               # machine-readable

Exit codes: 0 = ``--size`` names qualified; 2 = fewer qualified (the snapshot,
if requested, is still written, flagged ``short_by``); 1 = an error such as a
missing database or no SPY bars in the window.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Iterable, List, Optional, Sequence

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import pandas as pd

RULE_VERSION = 1
DEFAULT_SIZE = 500
DEFAULT_WINDOW = 60
DEFAULT_MIN_COVERAGE = 0.9
DEFAULT_MIN_PRICE = 5.0
CALENDAR_SYMBOL = "SPY"
DEFAULT_EXCLUDE_FILE = _REPO_ROOT / "docs" / "experiments" / "lab_universe_exclude.txt"


@dataclass(frozen=True)
class UniverseRule:
    """The pre-registered selection rule. Stored inside every snapshot."""

    size: int = DEFAULT_SIZE
    window: int = DEFAULT_WINDOW
    min_coverage: float = DEFAULT_MIN_COVERAGE
    min_price: float = DEFAULT_MIN_PRICE
    calendar_symbol: str = CALENDAR_SYMBOL
    rule_version: int = RULE_VERSION


@dataclass
class UniverseResult:
    """What one build produced: the ranked names and why others dropped."""

    as_of: str
    window_start: str
    window_end: str
    sessions: int
    rule: UniverseRule
    symbols: List[str] = field(default_factory=list)
    median_dollar_volume: List[float] = field(default_factory=list)
    candidates: int = 0
    dropped_coverage: int = 0
    dropped_price: int = 0
    dropped_excluded: int = 0
    excluded_list_sha256: Optional[str] = None
    short_by: int = 0

    def to_snapshot(self) -> dict:
        """JSON-safe snapshot payload, with a hash of the ordered symbol list."""
        payload = asdict(self)
        payload["rule"] = asdict(self.rule)
        payload["symbols_sha256"] = hashlib.sha256(
            "\n".join(self.symbols).encode("utf-8")
        ).hexdigest()
        payload["built_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        return payload


def default_db_path() -> Path:
    """The operator's live DB location, resolved the same way other read-only
    scripts do (``settings.LOCAL_DATA_ROOT / quant_platform.db``, falling back
    to ``./quant_platform.db``)."""
    try:
        from settings import settings

        candidate = Path(settings.LOCAL_DATA_ROOT) / "quant_platform.db"
        if candidate.exists():
            return candidate
    except Exception:  # settings import problems fall back to the repo copy
        pass
    return Path("quant_platform.db")


def connect_readonly(db_path: Path) -> sqlite3.Connection:
    """Open ``db_path`` read-only. Raises ``FileNotFoundError`` when missing,
    so a typo never silently creates an empty database."""
    db_path = Path(db_path)
    if not db_path.exists():
        raise FileNotFoundError(f"Database not found at {db_path}")
    return sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)


def read_exclusions(path: Optional[Path]) -> tuple[set[str], Optional[str]]:
    """Read one ticker per line; ``#`` starts a comment. Returns the set and a
    SHA-256 of the file's bytes (so a snapshot records which list it used).
    A missing path returns an empty set and ``None``."""
    if path is None:
        return set(), None
    path = Path(path)
    if not path.exists():
        return set(), None
    raw = path.read_bytes()
    symbols: set[str] = set()
    for line in raw.decode("utf-8").splitlines():
        token = line.split("#", 1)[0].strip().upper()
        if token:
            symbols.add(token)
    return symbols, hashlib.sha256(raw).hexdigest()


def _session_dates(conn: sqlite3.Connection, as_of: str, window: int, calendar_symbol: str) -> List[str]:
    rows = conn.execute(
        "SELECT DISTINCT substr(date, 1, 10) AS day FROM price_bars "
        "WHERE symbol = ? AND substr(date, 1, 10) <= ? ORDER BY day DESC LIMIT ?",
        (calendar_symbol, as_of, window),
    ).fetchall()
    return sorted(str(r[0])[:10] for r in rows)


def latest_session(conn: sqlite3.Connection, calendar_symbol: str = CALENDAR_SYMBOL) -> Optional[str]:
    row = conn.execute(
        "SELECT MAX(date) FROM price_bars WHERE symbol = ?", (calendar_symbol,)
    ).fetchone()
    return str(row[0])[:10] if row and row[0] else None


def select_universe(
    bars: pd.DataFrame,
    sessions: Sequence[str],
    as_of: str,
    rule: UniverseRule = UniverseRule(),
    exclusions: Iterable[str] = (),
    exclusions_sha256: Optional[str] = None,
) -> UniverseResult:
    """Apply the rule to a bar frame with columns ``symbol``, ``day``
    (``YYYY-MM-DD``), ``close`` and ``volume``.

    Pure: no database, no network. ``build_universe`` feeds it from
    ``price_bars``; the phase 1 backtest feeds it the vendor bars it downloads
    for dates before ``price_bars`` begins (2014-12), so both use one rule.
    Only rows whose ``day`` is in ``sessions`` are used.
    """
    if not sessions:
        raise ValueError("No sessions given; cannot apply the universe rule.")
    sessions = sorted(sessions)
    result = UniverseResult(
        as_of=as_of,
        window_start=sessions[0],
        window_end=sessions[-1],
        sessions=len(sessions),
        rule=rule,
        excluded_list_sha256=exclusions_sha256,
    )
    if bars.empty:
        result.short_by = rule.size
        return result

    bars = bars.copy()
    bars["symbol"] = bars["symbol"].astype(str).str.upper()
    bars["day"] = bars["day"].astype(str).str[:10]
    bars = bars[bars["day"].isin(set(sessions))]
    close = pd.to_numeric(bars["close"], errors="coerce")
    volume = pd.to_numeric(bars["volume"], errors="coerce")
    usable = bars[(close > 0) & (volume > 0)].copy()
    usable["dollar_volume"] = (
        pd.to_numeric(usable["close"], errors="coerce") * pd.to_numeric(usable["volume"], errors="coerce")
    )

    all_symbols = set(bars["symbol"])
    result.candidates = len(all_symbols)

    excluded = {str(s).upper() for s in exclusions}
    result.dropped_excluded = len(all_symbols & excluded)
    usable = usable[~usable["symbol"].isin(excluded)]

    needed = rule.min_coverage * len(sessions)
    counts = usable.groupby("symbol")["day"].nunique()
    covered = set(counts[counts >= needed].index)
    result.dropped_coverage = len((all_symbols - excluded) - covered)
    usable = usable[usable["symbol"].isin(covered)]

    last_close = usable.sort_values("day").groupby("symbol")["close"].last()
    priced = set(last_close[last_close >= rule.min_price].index)
    result.dropped_price = len(covered - priced)
    usable = usable[usable["symbol"].isin(priced)]

    ranked = (
        usable.groupby("symbol")["dollar_volume"].median()
        .reset_index()
        .sort_values(["dollar_volume", "symbol"], ascending=[False, True])
        .head(rule.size)
    )
    result.symbols = ranked["symbol"].tolist()
    result.median_dollar_volume = [round(float(v), 2) for v in ranked["dollar_volume"]]
    result.short_by = max(0, rule.size - len(result.symbols))
    return result


def build_universe(
    conn: sqlite3.Connection,
    as_of: str,
    rule: UniverseRule = UniverseRule(),
    exclusions: Iterable[str] = (),
    exclusions_sha256: Optional[str] = None,
) -> UniverseResult:
    """Apply the rule to ``price_bars`` as of ``as_of`` (``YYYY-MM-DD``).

    Only bars dated on or before ``as_of`` are read, so the result is point in
    time and the backtest can call this at every past rebalance date that
    ``price_bars`` covers.
    """
    sessions = _session_dates(conn, as_of, rule.window, rule.calendar_symbol)
    if not sessions:
        raise ValueError(
            f"No {rule.calendar_symbol} bars on or before {as_of}; cannot define sessions."
        )
    bars = pd.read_sql(
        "SELECT symbol, substr(date, 1, 10) AS day, close, volume FROM price_bars "
        "WHERE substr(date, 1, 10) >= ? AND substr(date, 1, 10) <= ?",
        conn,
        params=(sessions[0], sessions[-1]),
    )
    return select_universe(bars, sessions, as_of, rule, exclusions, exclusions_sha256)


def write_snapshot(result: UniverseResult, path: Path, force: bool = False) -> Path:
    """Write the snapshot JSON. Refuses to replace an existing file unless
    ``force`` is set, because a saved universe is a pre-registered record."""
    path = Path(path)
    if path.exists() and not force:
        raise FileExistsError(f"{path} exists; pass --force to replace it")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result.to_snapshot(), indent=2) + "\n", encoding="utf-8")
    return path


def _parse_date(text: str) -> str:
    return date.fromisoformat(text).isoformat()


def _summary_lines(result: UniverseResult, top: int = 10) -> List[str]:
    lines = [
        f"Lab universe as of {result.as_of} (rule v{result.rule.rule_version})",
        f"Window: {result.window_start} to {result.window_end}, {result.sessions} sessions",
        f"Candidates with bars: {result.candidates}",
        f"Dropped: {result.dropped_excluded} excluded, {result.dropped_coverage} short of "
        f"{result.rule.min_coverage:.0%} coverage, {result.dropped_price} under "
        f"${result.rule.min_price:.2f}",
        f"Selected: {len(result.symbols)} of {result.rule.size}"
        + (f" (short by {result.short_by})" if result.short_by else ""),
    ]
    if result.symbols:
        lines.append(f"Top {min(top, len(result.symbols))} by median dollar volume:")
        for sym, dv in list(zip(result.symbols, result.median_dollar_volume))[:top]:
            lines.append(f"  {sym:<8} ${dv / 1e6:,.1f}M")
    return lines


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build the paper lab universe from price_bars (read-only; dry run unless --write)."
    )
    parser.add_argument("--db", type=Path, default=None, help="SQLite DB (default: live DB, read-only)")
    parser.add_argument("--as-of", type=_parse_date, default=None, help="YYYY-MM-DD (default: latest SPY bar)")
    parser.add_argument("--size", type=int, default=DEFAULT_SIZE)
    parser.add_argument("--window", type=int, default=DEFAULT_WINDOW)
    parser.add_argument("--min-coverage", type=float, default=DEFAULT_MIN_COVERAGE)
    parser.add_argument("--min-price", type=float, default=DEFAULT_MIN_PRICE)
    parser.add_argument("--exclude-file", type=Path, default=DEFAULT_EXCLUDE_FILE)
    parser.add_argument("--write", type=Path, default=None, help="save the snapshot JSON here")
    parser.add_argument("--force", action="store_true", help="allow --write to replace a file")
    parser.add_argument("--json", action="store_true", help="print the snapshot JSON")
    args = parser.parse_args(argv)

    if args.size <= 0 or args.window <= 0 or not 0 < args.min_coverage <= 1:
        print("size and window must be positive and min-coverage in (0, 1]", file=sys.stderr)
        return 1

    rule = UniverseRule(
        size=args.size,
        window=args.window,
        min_coverage=args.min_coverage,
        min_price=args.min_price,
    )
    exclusions, excl_sha = read_exclusions(args.exclude_file)
    try:
        conn = connect_readonly(args.db or default_db_path())
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    try:
        as_of = args.as_of or latest_session(conn, rule.calendar_symbol)
        if as_of is None:
            print(f"No {rule.calendar_symbol} bars in price_bars.", file=sys.stderr)
            return 1
        result = build_universe(conn, as_of, rule, exclusions, excl_sha)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        conn.close()

    if args.json:
        print(json.dumps(result.to_snapshot(), indent=2))
    else:
        print("\n".join(_summary_lines(result)))
    if args.write is not None:
        try:
            path = write_snapshot(result, args.write, force=args.force)
        except FileExistsError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"Snapshot written to {path}", file=sys.stderr)
    else:
        print("Dry run: no snapshot written (pass --write PATH to save one).", file=sys.stderr)
    return 2 if result.short_by else 0


if __name__ == "__main__":
    from scripts._bootstrap import bootstrap

    bootstrap()
    sys.exit(main())
