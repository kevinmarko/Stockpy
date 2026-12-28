"""
scripts/lab_forecast_replay.py
==============================
The replays registered in ``docs/experiments/f1_volatility.md`` (volatility
forecasts) and ``f2_bands.md`` (adaptive conformal price bands). The rules are
``validation/lab_forecast.py``; every choice is fixed in those two files.

Two modes, and no third:

* ``--coverage-only``: what data each study would score (names per year and
  counts). No forecast is made and nothing is scored.
* ``--read``: the one read. Refused before :data:`READ_DATE`
  (2027-01-15), and each study's result is written once to
  ``OUTPUT_DIR/lab_studies/<file>_replay.json`` and never rewritten.

There is deliberately no dry run that scores real prices: a study looked at
before its read date is no longer a fixed-horizon study.

Bars come through the lab's own loader (``scripts/lab_backtest.py::load_bars``:
one admitted FMP bulk job tops the bar store up, then it is read offline).
F2 also needs each name's dividends (one FMP ``/dividends`` call a name, L16's
loader, its own cache). Nothing is traded and the trading database is opened
read-only.

Heavy: F1 refits the GJR-GARCH on every scored day of every name, F2 monthly
(about six hours on one core). Run it once, on a Friday or Saturday evening.

    python -m scripts.lab_forecast_replay --coverage-only
    python -m scripts.lab_forecast_replay --read
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import logging
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import lab_backtest as bt  # noqa: E402
from validation import lab_books  # noqa: E402
from validation import lab_forecast as lf  # noqa: E402

logger = logging.getLogger("lab_forecast_replay")

READ_DATE = date(2027, 1, 15)
#: A read is not frozen when more names than this share fail to compute.
MAX_FAILED_SHARE = 0.02
#: Nor when a run is broken in a way that would still produce numbers (dated
#: notes of 2026-12-23). None of these limits looks at a result.
MAX_FALLBACK_SHARE = 0.20       # fits that took the 20-day fallback: the baseline would not be the GJR
MIN_ORIGIN_SHARE = 0.90         # registered origin days that must hold a scored name
MAX_UNREADABLE_DIVIDENDS = 0.01  # dividend rows that could not be read
MIN_PAYER_SHARE = 0.20          # names with a dividend on file: fewer means the feed is broken
MAX_RELEASED_SHARE = 0.02       # names an operator may leave out of F2
STUDY_FILES = {"f1": "f1_volatility", "f2": "f2_bands"}
EXIT_FAILED = 1
EXIT_LOCKED = 2


@dataclass(frozen=True)
class ReplayConfig:
    """The registered dates. Tests shorten them; the CLI cannot."""

    data_start: str = "2004-01-01"
    data_end: str = "2026-12-31"
    f1_first_origin: str = "2015-03-01"
    f2_first_origin: str = "2015-01-01"
    first_year: int = 2015
    last_year: int = 2026


def frozen_path(output_dir: Path, study: str) -> Path:
    return Path(output_dir) / "lab_studies" / f"{STUDY_FILES[study]}_replay.json"


def inputs_path(output_dir: Path) -> Path:
    return Path(output_dir) / "lab_studies" / "f1_f2_candidates.json"


def pinned_candidates(output_dir: Path) -> Optional[Dict[str, Any]]:
    """The candidate list of the first study frozen, or None."""
    path = inputs_path(output_dir)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def today_eastern() -> date:
    return datetime.now(ZoneInfo("America/New_York")).date()


def last_session(on_or_before: str) -> pd.Timestamp:
    from shared.market_hours import is_nyse_trading_day

    day = date.fromisoformat(on_or_before)
    while day.weekday() >= 5 or is_nyse_trading_day(day) is False:
        day -= timedelta(days=1)
    return pd.Timestamp(day)


def origin_grid(calendar: pd.DatetimeIndex, first: str, step: int, warmup_sessions: int = 0) -> pd.DatetimeIndex:
    """Every ``step``-th session from the first one on or after ``first``,
    extended back by whole steps to cover ``warmup_sessions``."""
    i = int(calendar.searchsorted(pd.Timestamp(first)))
    back = (warmup_sessions // step) * step
    start = i - back if i >= back else i % step
    return calendar[start::step]


def universe_by_year(data: Dict[str, Any], calendar: pd.DatetimeIndex, config: ReplayConfig,
                     exclusions: Sequence[str], exclusions_sha: Optional[str]) -> Dict[int, List[str]]:
    """The lab universe (rule version 1) as of the last session of each
    December; year Y uses the one built at the end of Y-1."""
    days: Dict[int, pd.Timestamp] = {}
    for year in range(config.first_year, config.last_year + 1):
        before = calendar[calendar.year == year - 1]
        if len(before):
            days[year] = before[-1]
    membership, _ = lab_books.pit_universe(
        data["raw_close"], data["raw_volume"], calendar, list(days.values()),
        exclusions=exclusions, exclusions_sha256=exclusions_sha)
    return {year: sorted(set(membership[day]) - {bt.CALENDAR_SYMBOL}) for year, day in days.items()}


@dataclass
class SymbolBars:
    closes: np.ndarray
    raw: np.ndarray
    dates: pd.DatetimeIndex


def symbol_bars(data: Dict[str, Any], symbol: str, calendar: pd.DatetimeIndex) -> Optional[SymbolBars]:
    if symbol not in data["adj_close"].columns:
        return None
    s = data["adj_close"][symbol]
    s = s[np.isfinite(s) & (s > 0) & s.index.isin(calendar)]
    if len(s) < lf.MIN_HISTORY:
        return None
    raw = data["raw_close"].reindex(index=s.index, columns=[symbol])[symbol]
    return SymbolBars(s.to_numpy(dtype=float), raw.to_numpy(dtype=float), pd.DatetimeIndex(s.index))


def positions(bars: SymbolBars, grid: pd.DatetimeIndex, calendar: pd.DatetimeIndex, h: int,
              from_pos: int) -> List[int]:
    """Bar positions of the grid days on which this name has a bar and every one
    of the next ``h`` sessions too."""
    idx = bars.dates.get_indexer(grid)
    cal_idx = calendar.get_indexer(grid)
    out = []
    for i, c in zip(idx, cal_idx):
        if i < from_pos or i + h >= len(bars.dates) or c + h >= len(calendar):
            continue
        if bars.dates[i + h] == calendar[c + h]:
            out.append(int(i))
    return out


def needed_origins(at: Sequence[int], dates: pd.DatetimeIndex, years: Sequence[int]) -> List[int]:
    """The origins that are scored (in the name's universe years) and the ones
    before them that the blend's weights look back on."""
    pos = np.asarray(at, dtype=int)
    scored = pos[np.isin(dates[pos].year, list(years))]
    nxt = np.searchsorted(scored, pos)  # the first scored origin at or after each
    ok = nxt < scored.size
    ok[ok] = scored[nxt[ok]] - pos[ok] <= lf.BLEND_LOOKBACK
    return [int(i) for i in pos[ok]]


def warmup_position(bars: SymbolBars, years: Sequence[int], config: ReplayConfig) -> int:
    """Bands and forecasts start a year before the name's first universe year."""
    first = max(min(years), config.first_year) - 1
    return int(bars.dates.searchsorted(pd.Timestamp(year=first, month=1, day=1)))


def coverage(data: Dict[str, Any], calendar: pd.DatetimeIndex, members: Dict[int, List[str]],
             years_by_symbol: Dict[str, List[int]], config: ReplayConfig) -> Dict[str, Any]:
    """Counts only."""
    grids = {"f1": (origin_grid(calendar, config.f1_first_origin, lf.F1_HORIZON), lf.F1_HORIZON),
             "f2": (origin_grid(calendar, config.f2_first_origin, lf.F2_HORIZON), lf.F2_HORIZON)}
    counts = {k: 0 for k in grids}
    usable = 0
    for symbol, years in years_by_symbol.items():
        bars = symbol_bars(data, symbol, calendar)
        if bars is None:
            continue
        usable += 1
        for study, (grid, h) in grids.items():
            counts[study] += sum(1 for i in positions(bars, grid, calendar, h, lf.MIN_HISTORY)
                                 if bars.dates[i].year in years)
    return {
        "universe_size_by_year": {str(y): len(m) for y, m in members.items()},
        "names": len(years_by_symbol),
        "names_with_enough_history": usable,
        "origin_days": {k: int(sum(1 for d in grid if d >= pd.Timestamp(
            config.f1_first_origin if k == "f1" else config.f2_first_origin))) for k, (grid, _) in grids.items()},
        "name_origins": counts,
    }


def replay(data: Dict[str, Any], calendar: pd.DatetimeIndex, years_by_symbol: Dict[str, List[int]],
           studies: Sequence[str], dividends: Dict[str, Any], config: ReplayConfig) -> Dict[str, Any]:
    """Score every name once."""
    f1_h = (lf.F1_HORIZON, lf.F1_EXPLORATORY_HORIZON)
    f2_h = (lf.F2_HORIZON, lf.F2_EXPLORATORY_HORIZON)
    f1_grids = {h: origin_grid(calendar, config.f1_first_origin, h, lf.BLEND_LOOKBACK) for h in f1_h}
    f2_grids = {h: origin_grid(calendar, config.f2_first_origin, h) for h in f2_h}
    f1_rows: Dict[int, List[pd.DataFrame]] = {h: [] for h in f1_h}
    f2_rows: Dict[int, List[pd.DataFrame]] = {h: [] for h in f2_h}
    stats: Dict[str, Dict[str, int]] = {s: {} for s in studies}
    failed: Dict[str, str] = {}
    short: List[str] = []
    unscored: Dict[str, List[str]] = {s: [] for s in studies}
    unreadable_dividends = duplicate_dividends = 0
    for n, (symbol, years) in enumerate(sorted(years_by_symbol.items()), 1):
        if n % 50 == 0:
            logger.info("name %d of %d (%d fits so far)", n, len(years_by_symbol), sum(v.get("fits", 0) for v in stats.values()))
        try:
            bars = symbol_bars(data, symbol, calendar)
            if bars is None:
                short.append(symbol)
                continue
            start = warmup_position(bars, years, config)
            if "f1" in studies:
                first = pd.Timestamp(config.f1_first_origin)
                scored = 0
                at_h = {h: needed_origins([i for i in positions(bars, f1_grids[h], calendar, h, start)
                                           if i >= lf.MIN_HISTORY], bars.dates, years) for h in f1_h}
                fresh = lf.gjr_origin_path(bars.closes, bars.dates, sorted(set().union(*at_h.values())),
                                           stats["f1"])
                for h in f1_h:
                    table = lf.f1_symbol(bars.closes, bars.dates, at_h[h], h, fresh)
                    if table.empty:  # its columns have no dtype to compare dates with
                        continue
                    keep = (table["date"] >= first) & table["date"].map(lambda d: d.year in years)
                    f1_rows[h].append(table[keep.astype(bool)])
                    scored += int(keep.sum()) if h == lf.F1_HORIZON else 0
                if not scored:
                    unscored["f1"].append(symbol)
            if "f2" in studies and dividends.get(symbol) is not None:
                ratios, skipped = lf.dividend_ratios(dividends[symbol], bars.dates, bars.raw)
                unreadable_dividends += skipped
                keys = [json.dumps(row, sort_keys=True, default=str) for row in dividends[symbol]]
                duplicate_dividends += len(keys) - len(set(keys))
                path = lf.gjr_path(bars.closes, bars.dates, start, stats["f2"])
                drift = lf.monte_carlo_drift(bars.closes, bars.dates, lf.trailing_yield(ratios, bars.dates),
                                             start)
                for h in f2_h:
                    grid = f2_grids[h]
                    at = [i for i in positions(bars, grid, calendar, h, start) if bars.dates[i].year in years]
                    f2_rows[h].append(lf.f2_symbol(bars.closes, ratios, bars.dates, h, path, at, start, drift))
                if f2_rows[lf.F2_HORIZON][-1].empty:
                    unscored["f2"].append(symbol)
        except Exception as exc:  # noqa: BLE001 -- per-name dead-letter
            logger.warning("%s not computed: %s", symbol, exc)
            failed[symbol] = f"{type(exc).__name__}: {exc}"

    def joined(frames: List[pd.DataFrame]) -> pd.DataFrame:
        frames = [f for f in frames if len(f)]
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

    out: Dict[str, Any] = {"fits": stats, "failed_names": failed, "short_history_names": sorted(short),
                           "unscored_names": unscored}
    if "f1" in studies:
        out["f1"] = {"horizon_5": lf.f1_result(joined(f1_rows[lf.F1_HORIZON])),
                     "horizon_10_exploratory": lf.f1_result(joined(f1_rows[lf.F1_EXPLORATORY_HORIZON]))}
    if "f2" in studies:
        out["f2"] = {"horizon_10": lf.f2_result(joined(f2_rows[lf.F2_HORIZON])),
                     "horizon_30_exploratory": lf.f2_result(joined(f2_rows[lf.F2_EXPLORATORY_HORIZON])),
                     "unreadable_dividend_rows": unreadable_dividends,
                     "identical_dividend_rows": duplicate_dividends}
    return out


def broken_run(study: str, results: Dict[str, Any], origin_days: Dict[str, int],
               dividends: Dict[str, Any]) -> Optional[str]:
    """Why this study's numbers must not be frozen, or None. Counts only: a
    refusal never prints or depends on a loss, a coverage or a difference."""
    fits, fallback = (results["fits"][study].get(k, 0) for k in ("fits", "fallbacks"))
    if fallback > MAX_FALLBACK_SHARE * max(fits, 1):
        return f"{fallback} of {fits} GJR fits fell back to the 20-day estimate"
    main = results[study]["horizon_5" if study == "f1" else "horizon_10"]
    scored = main.get("n_origins" if study == "f1" else "n_dates", 0)
    if scored < MIN_ORIGIN_SHARE * origin_days[study] or not main["n_rows"]:
        return f"only {scored} of {origin_days[study]} origin days were scored"
    if study == "f2":
        rows = sum(len(v) for v in dividends.values() if v)
        bad = results["f2"]["unreadable_dividend_rows"]
        if bad > MAX_UNREADABLE_DIVIDENDS * rows:
            return f"{bad} of {rows} dividend rows could not be read"
        payers = sum(1 for v in dividends.values() if v)
        if payers < MIN_PAYER_SHARE * max(len(dividends), 1):
            return f"only {payers} of {len(dividends)} names have a dividend on file"
    return None


def dividends_cache(args: argparse.Namespace, output_dir: Path) -> Path:
    path = Path(args.dividends_cache or output_dir / "lab_forecast_cache" / "f2_dividends.pkl")
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def dividend_counts(rows: Dict[str, Any]) -> Dict[str, Any]:
    """The inputs of :func:`broken_run`'s dividend limits, before the read."""
    empty = pd.DatetimeIndex([])
    return {"names": len(rows), "failed_names": sorted(s for s, v in rows.items() if v is None),
            "names_with_a_dividend": sum(1 for v in rows.values() if v),
            "rows": sum(len(v) for v in rows.values() if v),
            "unreadable_rows": sum(lf.dividend_ratios(v, empty, np.array([]))[1] for v in rows.values() if v)}


def scorable_origin_days(calendar: pd.DatetimeIndex, config: ReplayConfig) -> Dict[str, int]:
    """Origin days whose window ends inside the data."""
    out = {}
    for study, first, h in (("f1", config.f1_first_origin, lf.F1_HORIZON),
                            ("f2", config.f2_first_origin, lf.F2_HORIZON)):
        at = calendar.get_indexer(origin_grid(calendar, first, h))
        out[study] = int(np.sum(at + h < len(calendar)))
    return out


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="lab_forecast_replay", description="The F1 and F2 forecast replays.")
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--coverage-only", action="store_true", help="counts only; no forecast is scored")
    mode.add_argument("--read", action="store_true", help=f"the one read, from {READ_DATE}; written once")
    p.add_argument("--with-dividends", action="store_true",
                   help="with --coverage-only: also fetch (and cache) the dividends and count the unusable ones")
    p.add_argument("--study", choices=("f1", "f2", "both"), default="both")
    p.add_argument("--output-dir", type=Path, default=None)
    p.add_argument("--db", type=Path, default=None, help="trading database (read-only) for the candidate names")
    p.add_argument("--candidates-file", type=Path, default=None)
    p.add_argument("--exclude-file", type=Path, default=bt.DEFAULT_EXCLUDE_FILE)
    p.add_argument("--bars-cache", type=Path, default=None)
    p.add_argument("--dividends-cache", type=Path, default=None)
    p.add_argument("--release-failed", default="",
                   help="comma-separated names whose dividends cannot be fetched: left out of F2 and recorded")
    return p


def main(argv: Optional[Sequence[str]] = None, *, today: Optional[date] = None,
         fetch: Optional[Callable[..., Any]] = None, dividends_fetch: Optional[Callable[..., Any]] = None,
         config: Optional[ReplayConfig] = None) -> int:
    args = build_parser().parse_args(argv)
    config = config or ReplayConfig()
    today = today or today_eastern()
    studies = ["f1", "f2"] if args.study == "both" else [args.study]
    output_dir = Path(args.output_dir or bt.default_output_dir())

    if not Path(args.exclude_file).is_file():
        print(f"refused: no exclusion file at {args.exclude_file} (without it ETFs would be scored)", file=sys.stderr)
        return EXIT_FAILED
    if args.read:
        if today < READ_DATE:
            print(f"refused: the F1 and F2 read is {READ_DATE}; today is {today}. Nothing loaded or scored.",
                  file=sys.stderr)
            return EXIT_LOCKED
        for study in list(studies):
            path = frozen_path(output_dir, study)
            if path.exists():
                print(f"{path} is already frozen; not re-run.", file=sys.stderr)
                studies.remove(study)
        if not studies:
            return 0
        lock_path = output_dir / "lab_forecast_cache" / "read.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "w", encoding="utf-8") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                print("refused: another read is running", file=sys.stderr)
                return EXIT_FAILED
            return _run(args, config, today, studies, output_dir, fetch, dividends_fetch)
    return _run(args, config, today, studies, output_dir, fetch, dividends_fetch)


def _run(args: argparse.Namespace, config: ReplayConfig, today: date, studies: List[str], output_dir: Path,
         fetch: Optional[Callable[..., Any]], dividends_fetch: Optional[Callable[..., Any]]) -> int:
    end = config.data_end
    if args.coverage_only:
        end = min(end, (today - timedelta(days=1)).isoformat())

    conn = bt.connect_readonly(args.db or bt.default_db_path())
    try:
        candidates = (bt.read_candidates_file(args.candidates_file) if args.candidates_file
                      else bt.read_candidates(conn))
        exclusions, exclusions_sha = bt.read_exclusions(args.exclude_file)
    finally:
        conn.close()
    pinned = pinned_candidates(output_dir) if args.read else None
    if pinned is not None:
        # F1 and F2 may be read on different nights; both use one candidate list.
        if pinned["exclusions_sha256"] != exclusions_sha:
            print("refused: the exclusion file changed since the first read; restore it", file=sys.stderr)
            return EXIT_FAILED
        if args.candidates_file and list(candidates) != pinned["candidates"]:
            print(f"refused: --candidates-file differs from the list the first read used ({inputs_path(output_dir)})",
                  file=sys.stderr)
            return EXIT_FAILED
        candidates = pinned["candidates"]
    symbols = sorted((set(candidates) - set(exclusions)) | {bt.CALENDAR_SYMBOL})

    try:
        data = bt.load_bars(symbols, config.data_start, end, fetch, args.bars_cache,
                            job_name="lab_forecast_replay")
    except bt.BarsUnavailable as exc:
        from data.eod_bar_store import EXIT_REFUSED

        print(f"lab forecast replay: {exc}; nothing scored", file=sys.stderr)
        return EXIT_REFUSED if exc.refused else EXIT_FAILED
    calendar = pd.DatetimeIndex(data["adj_close"][bt.CALENDAR_SYMBOL].dropna().index)
    if args.read and calendar.max() < last_session(config.data_end):
        print(f"refused: bars end {calendar.max().date()}, before {last_session(config.data_end).date()}",
              file=sys.stderr)
        return EXIT_FAILED

    members = universe_by_year(data, calendar, config, exclusions, exclusions_sha)
    years_by_symbol: Dict[str, List[int]] = {}
    for year, names in members.items():
        for name in names:
            years_by_symbol.setdefault(name, []).append(year)

    if args.coverage_only:
        report = coverage(data, calendar, members, years_by_symbol, config)
        if args.with_dividends:
            from data import fmp_usage

            try:
                loaded = bt.load_l16_dividends(sorted(years_by_symbol), end, fetch=dividends_fetch,
                                               cache=dividends_cache(args, output_dir))
            except fmp_usage.NotAdmitted as exc:
                print(f"the dividend job was refused ({exc})", file=sys.stderr)
                return 75
            report["dividends"] = dividend_counts(loaded["rows"])
        print(json.dumps(report, indent=2))
        return 0

    exit_code = 0
    requested = {s.strip().upper() for s in args.release_failed.split(",") if s.strip()}
    released: List[str] = []
    dividends: Dict[str, Any] = {}
    dividend_stats: Dict[str, Any] = {}
    if "f2" in studies:
        from data import fmp_usage

        cache = dividends_cache(args, output_dir)
        try:
            loaded = bt.load_l16_dividends(sorted(years_by_symbol), end, fetch=dividends_fetch, cache=cache)
        except fmp_usage.NotAdmitted as exc:
            print(f"F2 not read this time: the dividend job was refused ({exc})", file=sys.stderr)
            studies.remove("f2")
            exit_code = 75
        else:
            dividend_stats = loaded["stats"]
            # Only a name whose fetch really failed can be released.
            released = sorted(s for s, v in loaded["rows"].items() if v is None and s in requested)
            if requested - set(released):
                print(f"not released (their dividends loaded, or not in the study): "
                      f"{', '.join(sorted(requested - set(released)))}", file=sys.stderr)
            dividends = {s: v for s, v in loaded["rows"].items() if s not in released}
            failures = sorted(s for s, v in dividends.items() if v is None)
            if failures:
                print(f"F2 not read this time: dividends failed for {len(failures)} names "
                      f"({', '.join(failures[:10])}). Run again, or release them with --release-failed.",
                      file=sys.stderr)
                studies.remove("f2")
                exit_code = EXIT_FAILED
            elif len(released) > MAX_RELEASED_SHARE * len(years_by_symbol) + 1:
                print(f"F2 not read: {len(released)} names released, too many to leave out", file=sys.stderr)
                studies.remove("f2")
                exit_code = EXIT_FAILED
    if not studies:
        return exit_code

    results = replay(data, calendar, years_by_symbol, studies, dividends, config)
    if len(results["failed_names"]) > MAX_FAILED_SHARE * max(len(years_by_symbol), 1):
        print(f"not frozen: {len(results['failed_names'])} of {len(years_by_symbol)} names failed to compute",
              file=sys.stderr)
        return EXIT_FAILED

    membership_sha = hashlib.sha256(json.dumps(members, sort_keys=True).encode()).hexdigest()
    meta = {
        "read_on": today.isoformat(),
        "data": {"start": config.data_start, "end": str(calendar.max().date()),
                 "manifest_sha": data.get("manifest_sha"), "universe_sha": membership_sha,
                 "candidates": len(candidates), "exclusions_sha256": exclusions_sha,
                 "names": len(years_by_symbol)},
        "failed_names": results["failed_names"],
        "short_history_names": results["short_history_names"],
        "candidates_without_bars": sorted(
            s for s in symbols if s not in data["adj_close"].columns or not data["adj_close"][s].notna().any()),
    }
    origin_days = scorable_origin_days(calendar, config)
    frozen: List[Path] = []
    for study in studies:
        reason = broken_run(study, results, origin_days, dividends)
        if reason:
            print(f"{study} not frozen: {reason}. Fix the cause and run again.", file=sys.stderr)
            exit_code = EXIT_FAILED
            continue
        report = {"study": study, "registered": f"docs/experiments/{STUDY_FILES[study]}.md", **meta, "fits": results["fits"][study],
                  "unscored_names": results["unscored_names"][study], "results": results[study]}
        if study == "f2":
            report["dividends"] = {**dividend_stats, "released": released}
        if pinned is None:  # only now: a failed attempt must not fix a wrong list
            from execution import lab_files

            pinned = {"pinned_on": today.isoformat(), "candidates": list(candidates),
                      "exclusions_sha256": exclusions_sha}
            lab_files.write_once(inputs_path(output_dir), json.dumps(pinned))
        frozen.append(bt.freeze(report, frozen_path(output_dir, study)))
    for path in frozen:  # after both are on disk: a broken pipe cannot lose one
        print(path.read_text(encoding="utf-8"))
        print(f"frozen: {path}", file=sys.stderr)
    return exit_code


if __name__ == "__main__":
    from scripts._bootstrap import bootstrap

    bootstrap()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    raise SystemExit(main())
