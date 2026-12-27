"""
scripts/lab_point_skill_replay.py
=================================
The replay registered in ``docs/experiments/f4_point_skill.md`` (study F4: do the
live price forecasters beat "the price stays flat" at 30 trading days, over all
names together?). The rules are ``validation/lab_point_skill.py``.

Four modes, run in this order (``docs/RUNBOOK.md`` section 3.41):

* ``--coverage-only``: names and origin days per year. No model is fitted.
* ``--forecasts``: pins the inputs once (candidate list, bars, dividends), then
  saves each name's forecasts in its own file. Stop it any time and start it
  again: finished names are skipped. No forecast error is computed.
* ``--size-check``: how often a model with no skill would pass, on made-up
  outcomes. Written once; the read needs it to have passed.
* ``--read``: the one read. Refused before :data:`READ_DATE`, and written once to
  ``OUTPUT_DIR/lab_studies/f4_point_skill_replay.json``.

There is deliberately no mode that scores real forecasts before the read date.

Bars and dividends come through the lab's own loaders (admitted FMP bulk jobs)
the first time ``--forecasts`` runs; every later step reads the pinned copy.
Everything lives in ``OUTPUT_DIR/lab_point_skill/``. F1's and F2's files are never
touched. About nine hours on one core.

    OMP_NUM_THREADS=1 nice -n 19 python -m scripts.lab_point_skill_replay --forecasts --max-minutes 240
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import inspect
import json
import logging
import subprocess  # nosec B404 - `git rev-parse` only
import sys
import time
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

import numpy as np
import pandas as pd

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import lab_backtest as bt  # noqa: E402
from scripts import lab_forecast_replay as rp  # noqa: E402
from validation import lab_forecast as lf  # noqa: E402
from validation import lab_point_skill as ps  # noqa: E402

logger = logging.getLogger("lab_point_skill_replay")

READ_DATE = date(2027, 1, 22)
STUDY_FILE = "f4_point_skill"
#: Limits of a run that would still produce numbers but is broken. None looks at a result.
MAX_FAILED_SHARE = 0.02          # names that could not be computed
MAX_NO_OUTPUT_SHARE = 0.20       # origins on which one model gave nothing at all
MIN_ORIGIN_SHARE = 0.90          # origin days that must hold enough scored names
EXIT_FAILED, EXIT_LOCKED, EXIT_REFUSED, EXIT_UNFINISHED = 1, 2, 75, 3


@dataclass(frozen=True)
class Config:
    """The registered dates. Tests shorten them; the CLI cannot."""

    data_start: str = "2004-01-01"
    data_end: str = "2026-12-31"
    first_origin: str = "2015-01-01"
    first_year: int = 2015
    last_year: int = 2026
    size_draws: int = ps.SIZE_DRAWS


class Refused(Exception):
    """A step that must not go on; ``code`` is the exit code."""

    def __init__(self, message: str, code: int = EXIT_FAILED):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------

def frozen_path(output_dir: Path) -> Path:
    return Path(output_dir) / "lab_studies" / f"{STUDY_FILE}_replay.json"


@dataclass(frozen=True)
class Folder:
    root: Path

    @classmethod
    def of(cls, output_dir: Path) -> "Folder":
        return cls(Path(output_dir) / "lab_point_skill")

    @property
    def manifest(self) -> Path:
        return self.root / "f4_manifest.json"

    @property
    def inputs(self) -> Path:
        return self.root / "f4_inputs.pkl"

    @property
    def dividends(self) -> Path:
        return self.root / "f4_dividends.pkl"

    @property
    def size_check(self) -> Path:
        return self.root / "f4_size_check.json"

    def forecasts(self, symbol: str) -> Path:
        return self.root / "forecasts" / f"{symbol.replace('/', '_')}.pkl"


def _sha_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def model_fingerprint() -> str:
    """Changes when the code or library that makes a forecast changes, and only
    then: an unrelated ``git pull`` between two nights does not end the run."""
    from importlib import metadata

    import forecasting_engine as fe

    engine = fe.ForecastingEngine
    parts = [inspect.getsource(f) for f in (
        fe.realized_daily_log_sigma, fe.clean_log_returns, fe.apply_forecast_guards, fe._prophet_class,
        fe._quiet_fit_warnings, engine.shrink_drift, engine.run_arima_fit, engine.forecast_from_arima_fit,
        engine.run_holt_winters_fit, engine.forecast_from_hw_fit, engine.run_prophet_forecast,
        engine._get_last_forecast_value, ps.window_slice, ps.forecast_origin)]
    parts.append(repr((engine._HW_CANDIDATES, ps.HORIZON, ps.HORIZONS, ps.STEP, ps.WINDOW_CALENDAR_DAYS,
                       ps.MIN_WINDOW_BARS, ps.CLAMP_K, ps.INPUT_TOLERANCE)))
    parts += [f"{name} {metadata.version(name)}" for name in ("numpy", "pandas", "scipy", "statsmodels", "prophet")]
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()


def code_commit() -> Optional[str]:
    try:
        out = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10,  # nosec
                             cwd=Path(__file__).resolve().parent, check=True)
        return out.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


# ---------------------------------------------------------------------------
# Inputs: pinned once
# ---------------------------------------------------------------------------

def read_lists(args: argparse.Namespace) -> Dict[str, Any]:
    if not Path(args.exclude_file).is_file():
        raise Refused(f"no exclusion file at {args.exclude_file} (without it ETFs would be scored)")
    conn = bt.connect_readonly(args.db or bt.default_db_path())
    try:
        candidates = (bt.read_candidates_file(args.candidates_file) if args.candidates_file
                      else bt.read_candidates(conn))
        exclusions, sha = bt.read_exclusions(args.exclude_file)
    finally:
        conn.close()
    return {"candidates": sorted(candidates), "exclusions": sorted(exclusions), "exclusions_sha256": sha}


def load_bars(lists: Dict[str, Any], config: Config, end: str, fetch: Optional[Callable[..., Any]]) -> Dict[str, Any]:
    from data import fmp_usage

    symbols = sorted((set(lists["candidates"]) - set(lists["exclusions"])) | {bt.CALENDAR_SYMBOL})
    try:
        return bt.load_bars(symbols, config.data_start, end, fetch, None, job_name="lab_point_skill_replay")
    except bt.BarsUnavailable as exc:
        raise Refused(f"{exc}; nothing saved", EXIT_REFUSED if exc.refused else EXIT_FAILED) from exc
    except fmp_usage.NotAdmitted as exc:
        raise Refused(f"the bar job was refused ({exc}); nothing saved", EXIT_REFUSED) from exc


def calendar_of(data: Dict[str, Any]) -> pd.DatetimeIndex:
    return pd.DatetimeIndex(data["adj_close"][bt.CALENDAR_SYMBOL].dropna().index)


def universe(data: Dict[str, Any], calendar: pd.DatetimeIndex, lists: Dict[str, Any],
             config: Config) -> Dict[str, List[int]]:
    """Each name's universe years."""
    members = rp.universe_by_year(
        data, calendar, rp.ReplayConfig(first_year=config.first_year, last_year=config.last_year),
        lists["exclusions"], lists["exclusions_sha256"])
    years: Dict[str, List[int]] = {}
    for year, names in members.items():
        for name in names:
            years.setdefault(name, []).append(year)
    return years


def pin_inputs(args: argparse.Namespace, config: Config, folder: Folder, today: date,
               fetch: Optional[Callable[..., Any]], dividends_fetch: Optional[Callable[..., Any]]) -> None:
    """Load bars and dividends once and write them with the manifest."""
    from data import fmp_usage
    from execution import lab_files

    lists = read_lists(args)
    data = load_bars(lists, config, config.data_end, fetch)
    calendar = calendar_of(data)
    if calendar.max() < rp.last_session(config.data_end):
        raise Refused(f"bars end {calendar.max().date()}, before {rp.last_session(config.data_end).date()}")
    years = universe(data, calendar, lists, config)
    if not years:
        raise Refused("no name is in the universe")
    folder.root.mkdir(parents=True, exist_ok=True)
    try:
        loaded = bt.load_l16_dividends(sorted(years), config.data_end, fetch=dividends_fetch, cache=folder.dividends)
    except fmp_usage.NotAdmitted as exc:
        raise Refused(f"the dividend job was refused ({exc}); run again", EXIT_REFUSED) from exc
    rows = loaded["rows"]
    asked = {s.strip().upper() for s in args.release_failed.split(",") if s.strip()}
    failed = sorted(s for s, v in rows.items() if v is None)
    waiting = [s for s in failed if s not in asked]
    if waiting:
        raise Refused(f"dividends failed for {len(waiting)} names ({', '.join(waiting[:10])}). Run again, or leave "
                      "them out with --release-failed.")
    if len(failed) > rp.MAX_RELEASED_SHARE * len(years) + 1:
        raise Refused(f"{len(failed)} names released, too many to leave out")
    counts = rp.dividend_counts(rows)
    if counts["unreadable_rows"] > rp.MAX_UNREADABLE_DIVIDENDS * max(counts["rows"], 1):
        raise Refused(f"{counts['unreadable_rows']} of {counts['rows']} dividend rows could not be read")
    if counts["names_with_a_dividend"] < rp.MIN_PAYER_SHARE * len(rows):
        raise Refused(f"only {counts['names_with_a_dividend']} of {len(rows)} names have a dividend on file")

    years = {s: y for s, y in years.items() if s not in failed}
    keep = sorted(set(years) | {bt.CALENDAR_SYMBOL})
    payload = {"years": years, "dividends": {s: rows[s] for s in years},
               **{k: data[k].reindex(columns=keep) for k in ("adj_close", "raw_close")}}
    bt._write_pickle_atomic(folder.inputs, payload)
    manifest = {
        "study": "f4", "pinned_on": today.isoformat(), "model_fingerprint": model_fingerprint(),
        "code_commit": code_commit(), "inputs_sha256": _sha_file(folder.inputs), **lists,
        "names": len(years), "released_names": failed, "dividends": counts,
        "data": {"start": config.data_start, "end": str(calendar.max().date()),
                 "manifest_sha": data.get("manifest_sha")},
        "candidates_without_bars": sorted(
            s for s in set(lists["candidates"]) - set(lists["exclusions"])
            if s not in data["adj_close"].columns or not data["adj_close"][s].notna().any()),
    }
    # Last: a manifest on disk means every input is.
    if not lab_files.write_once(folder.manifest, json.dumps(manifest, indent=2)):
        raise Refused(f"{folder.manifest} already exists")


@dataclass
class Inputs:
    manifest: Dict[str, Any]
    data: Dict[str, Any]
    years: Dict[str, List[int]]
    dividends: Dict[str, Any]
    calendar: pd.DatetimeIndex
    grid: pd.DatetimeIndex


def pinned_inputs(folder: Folder, config: Config) -> Inputs:
    if not folder.manifest.exists():
        raise Refused("no inputs are pinned yet: run --forecasts first")
    manifest = json.loads(folder.manifest.read_text(encoding="utf-8"))
    if manifest["model_fingerprint"] != model_fingerprint():
        raise Refused(f"the forecasting code or a library changed since {manifest['pinned_on']} (commit "
                      f"{manifest['code_commit']}). Saved and new forecasts must not be mixed: restore that version, "
                      f"or move {folder.root} away and start again.")
    if _sha_file(folder.inputs) != manifest["inputs_sha256"]:
        raise Refused(f"{folder.inputs} is not the file that was pinned")
    payload = pd.read_pickle(folder.inputs)  # nosec B301 - written by this script, checked against its hash
    calendar = calendar_of(payload)
    return Inputs(manifest, payload, payload["years"], payload["dividends"], calendar,
                  rp.origin_grid(calendar, config.first_origin, ps.STEP))


# ---------------------------------------------------------------------------
# Forecasts
# ---------------------------------------------------------------------------

def origins(bars: rp.SymbolBars, inputs: Inputs, years: Sequence[int]) -> List[int]:
    """Bar positions this name is forecast at (its shortest window is complete)."""
    return [i for i in rp.positions(bars, inputs.grid, inputs.calendar, min(ps.HORIZONS), lf.MIN_HISTORY - 1)
            if bars.dates[i].year in years]


def forecast_symbol(symbol: str, inputs: Inputs, engine: Any) -> pd.DataFrame:
    """One row per origin: date, sigma, deviations, reasons. No outcome."""
    bars = rp.symbol_bars(inputs.data, symbol, inputs.calendar)
    if bars is None:
        return pd.DataFrame()
    rows = []
    for pos in origins(bars, inputs, inputs.years[symbol]):
        row = ps.forecast_origin(bars.closes, bars.dates, pos, engine, last_price=float(bars.raw[pos]))
        if row is not None:
            rows.append({"date": bars.dates[pos], "symbol": symbol, **row})
    return pd.DataFrame(rows)


def make_forecasts(inputs: Inputs, folder: Folder, max_minutes: Optional[float], engine: Any = None) -> int:
    """Fill the missing per-name files. A name that fails is retried next time."""
    todo = [s for s in sorted(inputs.years) if not folder.forecasts(s).exists()]
    done = len(inputs.years) - len(todo)
    if todo and engine is None:
        from forecasting_engine import PROPHET_AVAILABLE, ForecastingEngine

        if not PROPHET_AVAILABLE:
            raise Refused("Prophet is not installed here; it is one of the five candidates")
        engine = ForecastingEngine()
    started, failed = time.monotonic(), []
    for n, symbol in enumerate(todo, 1):
        if max_minutes is not None and time.monotonic() - started > 60.0 * max_minutes:
            print(f"stopped after {max_minutes:g} minutes: {done + n - 1 - len(failed)} of {len(inputs.years)} names "
                  "saved. Run it again to go on.", file=sys.stderr)
            return EXIT_UNFINISHED
        try:
            bt._write_pickle_atomic(folder.forecasts(symbol), forecast_symbol(symbol, inputs, engine))
        except Exception as exc:  # noqa: BLE001 -- per-name dead-letter
            logger.warning("%s not computed: %s: %s", symbol, type(exc).__name__, exc)
            failed.append(symbol)
        if n % 10 == 0:
            logger.info("%d of %d names saved", done + n - len(failed), len(inputs.years))
    print(f"{len(inputs.years) - len(failed)} of {len(inputs.years)} names saved"
          + (f"; not computed: {', '.join(failed[:20])}" if failed else ""), file=sys.stderr)
    return EXIT_UNFINISHED if failed else 0


def saved_forecasts(inputs: Inputs, folder: Folder) -> Dict[str, Any]:
    """All saved forecasts in one table, with their hash and what is missing."""
    frames, missing, empty = [], [], []
    for symbol in sorted(inputs.years):
        path = folder.forecasts(symbol)
        if not path.exists():
            missing.append(symbol)
            continue
        frame = pd.read_pickle(path)  # nosec B301 - written by this script
        if len(frame):
            frames.append(frame)
        else:
            empty.append(symbol)
    if len(missing) > MAX_FAILED_SHARE * len(inputs.years):
        raise Refused(f"{len(missing)} of {len(inputs.years)} names have no forecasts yet: run --forecasts",
                      EXIT_UNFINISHED)
    if not frames:
        raise Refused("no forecast was made for any name")
    rows = pd.concat(frames, ignore_index=True)
    for m in ps.BASE_MODELS:
        share = float((rows[f"{m}_{ps.HORIZON}_reason"] == ps.REASON_NO_OUTPUT).mean())
        if share > MAX_NO_OUTPUT_SHARE:
            raise Refused(f"{m} gave no forecast on {share:.0%} of origins: the run is broken")
    digest = hashlib.sha256(pd.util.hash_pandas_object(rows, index=False).to_numpy().tobytes()).hexdigest()
    return {"rows": rows, "sha256": digest, "missing_names": missing, "names_without_a_forecast": empty}


# ---------------------------------------------------------------------------
# Outcomes: real price moves
# ---------------------------------------------------------------------------

def ten_day_moves(inputs: Inputs, names: Sequence[str]) -> np.ndarray:
    """Log price move from each grid day to the next, grid days x names."""
    out = np.full((len(inputs.grid), len(names)), np.nan)
    for j, symbol in enumerate(names):
        bars = rp.symbol_bars(inputs.data, symbol, inputs.calendar)
        if bars is None:
            continue
        ratios, _ = lf.dividend_ratios(inputs.dividends[symbol], bars.dates, bars.raw)
        move = lf.price_log_return(bars.closes, ratios, ps.STEP)
        at = rp.positions(bars, inputs.grid, inputs.calendar, ps.STEP, 0)
        out[inputs.grid.get_indexer(bars.dates[at]), j] = move[at]
    return out


def add_outcomes(rows: pd.DataFrame, inputs: Inputs) -> pd.DataFrame:
    """Each origin's realized price and total moves, its trailing price drift and
    its dividend group. Called by the read only."""
    parts = []
    for symbol, sub in rows.groupby("symbol", sort=True):
        bars = rp.symbol_bars(inputs.data, symbol, inputs.calendar)
        ratios, _ = lf.dividend_ratios(inputs.dividends[symbol], bars.dates, bars.raw)
        yields = lf.trailing_yield(ratios, bars.dates)
        pos = bars.dates.get_indexer(pd.DatetimeIndex(sub["date"]))
        out = sub.assign(
            drift=[ps.trailing_price_drift(bars.closes, ratios, bars.dates, int(i)) for i in pos],
            group=[lf.yield_group(float(yields[i])) if np.isfinite(yields[i]) else None for i in pos])
        for h in ps.HORIZONS:
            whole = np.isin(pos, rp.positions(bars, inputs.grid, inputs.calendar, h, 0))
            price = lf.price_log_return(bars.closes, ratios, h)
            total = np.full(bars.closes.size, np.nan)
            total[: -h] = np.log(bars.closes[h:] / bars.closes[: -h])
            out[f"price_{h}"] = np.where(whole, price[pos], np.nan)
            out[f"total_{h}"] = np.where(whole, total[pos], np.nan)
        parts.append(out)
    return pd.concat(parts, ignore_index=True)


# ---------------------------------------------------------------------------
# Modes
# ---------------------------------------------------------------------------

def coverage(args: argparse.Namespace, config: Config, today: date, fetch: Optional[Callable[..., Any]]) -> int:
    lists = read_lists(args)
    end = min(config.data_end, (today - timedelta(days=1)).isoformat())
    data = load_bars(lists, config, end, fetch)
    calendar = calendar_of(data)
    years = universe(data, calendar, lists, config)
    inputs = Inputs({}, data, years, {}, calendar, rp.origin_grid(calendar, config.first_origin, ps.STEP))
    per_year = {y: {"names": sum(1 for v in years.values() if y in v), "origin_days": 0, "forecasts": 0}
                for y in range(config.first_year, config.last_year + 1)}
    for day in inputs.grid:
        if day.year in per_year:
            per_year[day.year]["origin_days"] += 1
    for symbol, member in years.items():
        bars = rp.symbol_bars(data, symbol, calendar)
        for i in origins(bars, inputs, member) if bars is not None else ():
            per_year[bars.dates[i].year]["forecasts"] += 1
    print(json.dumps({"names": len(years), "by_year": {str(k): v for k, v in per_year.items()},
                      "forecasts": sum(v["forecasts"] for v in per_year.values())}, indent=2))
    return 0


def run_size_check(config: Config, folder: Folder, today: date) -> int:
    if folder.size_check.exists():
        print(folder.size_check.read_text(encoding="utf-8"))
        print(f"{folder.size_check} is already written; not re-run.", file=sys.stderr)
        return 0
    inputs = pinned_inputs(folder, config)
    saved = saved_forecasts(inputs, folder)
    panel = ps.Panel(saved["rows"], inputs.grid)
    result = ps.size_check(panel, ten_day_moves(inputs, panel.names), draws=config.size_draws)
    report = {"study": "f4", "checked_on": today.isoformat(), "code_commit": code_commit(),
              "forecasts_sha256": saved["sha256"], "missing_names": saved["missing_names"],
              "forecast_census": {str(h): ps.census(saved["rows"], h) for h in ps.HORIZONS}, "size_check": result}
    bt.freeze(report, folder.size_check)
    print(folder.size_check.read_text(encoding="utf-8"))
    return 0 if result["passed"] else EXIT_FAILED


def run_read(config: Config, folder: Folder, output_dir: Path, today: date) -> int:
    path = frozen_path(output_dir)
    if path.exists():
        print(f"{path} is already frozen; not re-run.", file=sys.stderr)
        return 0
    if not folder.size_check.exists():
        raise Refused("the size check has not been run: --size-check first", EXIT_LOCKED)
    check = json.loads(folder.size_check.read_text(encoding="utf-8"))
    if check["size_check"].get("passed") is not True:
        raise Refused("the size check did not pass: the test needs a dated amendment before any read", EXIT_LOCKED)
    inputs = pinned_inputs(folder, config)
    saved = saved_forecasts(inputs, folder)
    if saved["sha256"] != check["forecasts_sha256"]:
        raise Refused("the saved forecasts are not the ones the size check used", EXIT_LOCKED)
    rows = add_outcomes(saved["rows"], inputs)
    primary = ps.horizon_result(rows)
    scorable = int(np.sum(inputs.calendar.get_indexer(inputs.grid) + ps.HORIZON < len(inputs.calendar)))
    if primary["n_dates"] < MIN_ORIGIN_SHARE * scorable:
        raise Refused(f"only {primary['n_dates']} of {scorable} origin days could be scored: not frozen")
    cannot_tell = [m for m, r in check["size_check"]["models"].items() if r["cannot_tell"]]
    manifest = inputs.manifest
    report = {
        "study": "f4", "registered": f"docs/experiments/{STUDY_FILE}.md", "read_on": today.isoformat(),
        "code_commit": code_commit(), "forecast_commit": manifest["code_commit"],
        "data": {**manifest["data"], "inputs_sha256": manifest["inputs_sha256"],
                 "forecasts_sha256": saved["sha256"], "names": manifest["names"],
                 "exclusions_sha256": manifest["exclusions_sha256"]},
        "released_names": manifest["released_names"], "missing_names": saved["missing_names"],
        "names_without_a_forecast": saved["names_without_a_forecast"],
        "candidates_without_bars": manifest["candidates_without_bars"],
        "origin_days_scorable": scorable, "size_check": check["size_check"],
        "result": ps.verdict(primary, cannot_tell), "horizon_30": primary,
        "exploratory": {
            **{f"horizon_{h}": ps.horizon_result(rows, h) for h in ps.HORIZONS if h != ps.HORIZON},
            "horizon_30_total_return": ps.horizon_result(rows, ps.HORIZON, "total"),
            "ranking_30": ps.rank_result(rows), "gain_by_dividend_group": ps.group_gains(rows)},
    }
    bt.freeze(report, path)
    print(path.read_text(encoding="utf-8"))
    print(f"frozen: {path}", file=sys.stderr)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="lab_point_skill_replay", description="The F4 point-forecast skill replay.")
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--coverage-only", action="store_true", help="counts only; no model is fitted")
    mode.add_argument("--forecasts", action="store_true", help="make and save the forecasts; resumable, no scores")
    mode.add_argument("--size-check", action="store_true", help="test the test on made-up outcomes; written once")
    mode.add_argument("--read", action="store_true", help=f"the one read, from {READ_DATE}; written once")
    p.add_argument("--max-minutes", type=float, default=None, help="with --forecasts: stop after this long")
    p.add_argument("--output-dir", type=Path, default=None)
    p.add_argument("--db", type=Path, default=None, help="trading database (read-only) for the candidate names")
    p.add_argument("--candidates-file", type=Path, default=None)
    p.add_argument("--exclude-file", type=Path, default=bt.DEFAULT_EXCLUDE_FILE)
    p.add_argument("--release-failed", default="",
                   help="comma-separated names whose dividends cannot be fetched: left out and recorded")
    return p


def main(argv: Optional[Sequence[str]] = None, *, today: Optional[date] = None,
         fetch: Optional[Callable[..., Any]] = None, dividends_fetch: Optional[Callable[..., Any]] = None,
         config: Optional[Config] = None, engine: Any = None) -> int:
    args = build_parser().parse_args(argv)
    config = config or Config()
    today = today or rp.today_eastern()
    output_dir = Path(args.output_dir or bt.default_output_dir())
    folder = Folder.of(output_dir)
    if args.read and today < READ_DATE:
        print(f"refused: the F4 read is {READ_DATE}; today is {today}. Nothing loaded or scored.", file=sys.stderr)
        return EXIT_LOCKED
    try:
        if args.coverage_only:
            return coverage(args, config, today, fetch)
        folder.root.mkdir(parents=True, exist_ok=True)
        with open(folder.root / "f4.lock", "w", encoding="utf-8") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise Refused("another F4 run is going") from None
            if args.forecasts:
                if folder.size_check.exists():
                    raise Refused("the size check used the forecasts as they are; no more are added")
                if not folder.manifest.exists():
                    pin_inputs(args, config, folder, today, fetch, dividends_fetch)
                return make_forecasts(pinned_inputs(folder, config), folder, args.max_minutes, engine)
            if args.size_check:
                return run_size_check(config, folder, today)
            return run_read(config, folder, output_dir, today)
    except Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return exc.code


if __name__ == "__main__":
    from scripts._bootstrap import bootstrap

    bootstrap()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    raise SystemExit(main())
