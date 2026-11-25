"""
scripts/lab_backtest.py
=======================
Runs a paper lab study's pre-registered backtest (phase 1 of the paper lab)
and prints its read. Study L1 (risk-managed vs raw momentum) is built; L3
comes in its own PR.

What it does, in order
----------------------
1. **Candidates.** Every symbol ``price_bars`` holds today (read-only), or the
   symbols in ``--candidates-file``, minus the reviewed ETF list
   ``docs/experiments/lab_universe_exclude.txt``. SPY is always fetched as
   the trading calendar and the crash filter's market series.
2. **Bars.** Two FMP daily series per symbol, ``--start`` to ``--end``:
   * ``dividend-adjusted`` closes, for returns (so dividends count), and
   * ``non-split-adjusted`` closes and volumes, for the universe rule only.
   Why two: split-adjusted prices for old dates are far below what traded
   (Apple's 2005 close is about $1.30 after its later splits, though it
   traded near $40), so the rule's $5 price floor would wrongly drop large
   companies before their splits. The rule needs the price as traded.
   ``--bars-cache`` saves both to one pickle so a re-run does not refetch.
3. **VIX.** FRED ``VIXCLS`` from the local ``macro_history`` table, read-only.
4. **Universe.** The phase 0 rule (``scripts/build_lab_universe.py``,
   rule version 1) rebuilt at every month end, point in time.
5. **Books.** ``validation/lab_books.py::build_l1_books``: raw, managed, the
   shared random control, and the exploratory band-only book, all net of
   ``TieredCostModel`` costs, $5,000 per arm.
6. **Read.** Primary metric d_t = managed minus raw, net daily, from the
   managed arm's first fill (after its 6-month volatility warm-up); a
   one-sided moving-block bootstrap (20-day blocks, 10,000 draws, seed
   20261125) of its mean (``validation/lab_stats.py``). Also the 2015 to
   2026 sub-period on its own (the survivorship check in lab_README.md rule
   1), the measured correlation of the arms, and the smallest Sharpe gain
   this backtest could detect at that correlation.
7. **Gate.** Each arm through ``validation.harness.StrategyValidationHarness``
   (PBO < 0.5, DSR > 0.95, net Sharpe > 0.5, max drawdown < 30%) with
   ``record_to_history_db=False`` and its own reports folder, so lab runs
   never enter the operator's validation history or the main family-wise
   statistics. The books are already net of per-trade costs, so the
   harness's flat turnover charge is set to 0 to avoid charging twice.

What it never does
------------------
No orders, no paper sleeves, no Pilot changes, no writes to the trading
database (both database reads open it with SQLite ``mode=ro``). It writes a
file only with ``--freeze``, which saves the read as
``OUTPUT_DIR/lab_studies/<study>_backtest.json`` and refuses if that file
already exists: a study's first read is frozen (lab_README.md, "Each read is
frozen when first run"). Without ``--freeze`` it is a dry run that prints.

It prints no "adopt" or "drop" verdict. The study's decision rule needs the
12-month paper read too; this prints the backtest half (gate and d_t) and
the study file gets a dated note.

Usage
-----
    # Dry run: fetch, build, print. Needs FMP_API_KEY and the local DB.
    python -m scripts.lab_backtest --study l1 --bars-cache ~/lab_l1_bars.pkl

    # Freeze the read once you are happy the run is clean.
    python -m scripts.lab_backtest --study l1 --bars-cache ~/lab_l1_bars.pkl --freeze

Exit codes: 0 done, 1 error, 2 a gate or data-coverage problem worth a look
(an arm failed the gate, or a rebalance had a universe short of 500).
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import sqlite3
import sys
from dataclasses import asdict
from datetime import date
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.build_lab_universe import (  # noqa: E402
    DEFAULT_EXCLUDE_FILE,
    UniverseRule,
    connect_readonly,
    default_db_path,
    read_exclusions,
)
from validation import lab_books, lab_stats  # noqa: E402

logger = logging.getLogger("lab_backtest")

STUDIES = ("l1",)
STUDY_FILES = {"l1": "l1_momentum"}
DEFAULT_START = "2005-01-01"
#: The survivorship check's sub-period (lab_README.md rule 1).
SUBPERIOD_START = "2015-01-01"
CALENDAR_SYMBOL = "SPY"
RETURNS_VARIANT = "dividend-adjusted"
UNIVERSE_VARIANT = "non-split-adjusted"
SLEEVE_CASH = 5_000.0
#: Bars a fetcher returns: one OHLCV frame per symbol.
BarsFetcher = Callable[[List[str], str, str, str], Dict[str, pd.DataFrame]]


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------

def read_candidates(conn: sqlite3.Connection) -> List[str]:
    """Every symbol ``price_bars`` holds, upper-cased and sorted."""
    rows = conn.execute("SELECT DISTINCT symbol FROM price_bars").fetchall()
    return sorted({str(r[0]).strip().upper() for r in rows if r and r[0]})


def read_candidates_file(path: Path) -> List[str]:
    """One symbol per line; ``#`` starts a comment."""
    out = set()
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        token = line.split("#", 1)[0].strip().upper()
        if token:
            out.add(token)
    return sorted(out)


def read_vix(conn: sqlite3.Connection) -> pd.Series:
    """FRED VIXCLS closes from ``macro_history`` (empty if the table or the
    series is missing; the crash filter then counts every month as unknown
    and the report says how many)."""
    try:
        rows = conn.execute(
            "SELECT date, value FROM macro_history WHERE series_id = 'VIXCLS' ORDER BY date"
        ).fetchall()
    except sqlite3.Error as exc:
        logger.warning("VIXCLS unavailable from macro_history: %s", exc)
        return pd.Series(dtype=float, name="VIXCLS")
    if not rows:
        return pd.Series(dtype=float, name="VIXCLS")
    idx = pd.to_datetime([str(r[0])[:10] for r in rows])
    vals = pd.to_numeric(pd.Series([r[1] for r in rows]), errors="coerce").to_numpy()
    return pd.Series(vals, index=idx, name="VIXCLS").dropna()


def fmp_fetch_bars(tickers: List[str], start: str, end: str, variant: str) -> Dict[str, pd.DataFrame]:
    """FMP daily OHLCV per symbol for one adjustment ``variant``, with the
    same reshape path ``scripts/refresh_validations.py`` uses. A symbol that
    fails is logged and left out, never filled in."""
    import concurrent.futures

    from data import fmp_client
    from data.market_data import _fmp_bars_payload_to_df

    def one(sym: str) -> Tuple[str, Optional[pd.DataFrame]]:
        try:
            payload = fmp_client.historical_eod_full_range(sym, variant=variant, from_date=start, to_date=end)
            frame = _fmp_bars_payload_to_df(payload)
            if frame is None or frame.empty:
                return sym, None
            frame.index = pd.DatetimeIndex(frame.index).normalize()
            frame = frame[~frame.index.duplicated(keep="last")].sort_index()
            return sym, frame
        except Exception as exc:  # noqa: BLE001 -- per-symbol dead-letter
            logger.warning("no %s bars for %s: %s", variant, sym, exc)
            return sym, None

    out: Dict[str, pd.DataFrame] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(16, max(1, len(tickers)))) as pool:
        for sym, frame in pool.map(one, tickers):
            if frame is not None:
                out[sym] = frame
    return out


def wide(bars: Dict[str, pd.DataFrame], column: str) -> pd.DataFrame:
    """Dates by symbols for one OHLCV column."""
    series = {s: f[column] for s, f in bars.items() if column in f.columns}
    if not series:
        return pd.DataFrame()
    return pd.DataFrame(series).sort_index()


def load_bars(
    symbols: List[str],
    start: str,
    end: str,
    fetch: BarsFetcher,
    cache: Optional[Path],
    *,
    match_end: bool = True,
) -> Dict[str, Any]:
    """Return ``{"adj_close", "raw_close", "raw_volume", "requested",
    "fetched_returns", "fetched_universe", "end"}``, using ``cache`` when it
    exists and matches the request, and writing it after a fetch.

    ``match_end=False`` (the operator gave no ``--end``) reuses a cache made
    for the same symbols, start and variants whatever day it ended on, so a
    coverage run and the read made on a later day use the same bars; the
    returned ``"end"`` is the cached one. Only a cache that was itself made
    without ``--end`` is reused this way: one made for an explicit end date
    (an old window, say) is kept for runs that ask for that date.
    """
    key = {"symbols": symbols, "start": start, "end": end,
           "variants": [RETURNS_VARIANT, UNIVERSE_VARIANT]}
    if cache is not None and Path(cache).exists():
        payload = pd.read_pickle(cache)  # nosec B301 - the operator's own cache file, written by this script
        cached_key = payload.get("key") if isinstance(payload, dict) else None
        same = cached_key == key
        if not same and not match_end and isinstance(cached_key, dict) and payload.get("end_defaulted"):
            same = {k: v for k, v in cached_key.items() if k != "end"} == {k: v for k, v in key.items() if k != "end"}
        if same:
            logger.info("using cached bars from %s (ending %s)", cache, cached_key.get("end"))
            data = dict(payload["data"])
            data["end"] = cached_key.get("end")
            return data
        logger.info("cache %s was made for a different request; refetching", cache)
    adj = fetch(symbols, start, end, RETURNS_VARIANT)
    raw = fetch(symbols, start, end, UNIVERSE_VARIANT)
    data = {
        "adj_close": wide(adj, "Close"),
        "raw_close": wide(raw, "Close"),
        "raw_volume": wide(raw, "Volume"),
        "requested": len(symbols),
        "fetched_returns": len(adj),
        "fetched_universe": len(raw),
        "end": end,
    }
    if cache is not None:
        Path(cache).parent.mkdir(parents=True, exist_ok=True)
        pd.to_pickle({"key": key, "data": data, "end_defaulted": not match_end}, cache)
    return data


# ---------------------------------------------------------------------------
# The read
# ---------------------------------------------------------------------------

def _window(series: pd.Series, start: Optional[pd.Timestamp]) -> pd.Series:
    s = series.dropna()
    return s.loc[start:] if start is not None else s


def compare(treatment: pd.Series, control: pd.Series, start: Optional[pd.Timestamp],
            seed: int = lab_stats.DEFAULT_SEED, n_draws: int = lab_stats.DEFAULT_N_DRAWS) -> Dict[str, Any]:
    """d_t = treatment - control on their common days from ``start``, with
    the bootstrap, the arms' correlation and the detectable Sharpe gain."""
    a = _window(treatment, start)
    b = _window(control, start)
    frame = pd.concat([a.rename("t"), b.rename("c")], axis=1, join="inner").dropna()
    d = frame["t"] - frame["c"]
    boot = lab_stats.moving_block_bootstrap_mean(d, seed=seed, n_draws=n_draws)
    rho = lab_stats.return_correlation(frame["t"], frame["c"])
    years = len(frame) / lab_stats.TRADING_DAYS_PER_YEAR
    return {
        "d_t": boot,
        "rho": rho,
        "years": years,
        "detectable_sharpe_gain": lab_stats.detectable_sharpe_gain(years, rho) if rho is not None else None,
        "sharpe_treatment": lab_stats.annualized_sharpe(frame["t"]),
        "sharpe_control": lab_stats.annualized_sharpe(frame["c"]),
        "max_drawdown_treatment": lab_stats.max_drawdown(frame["t"]),
        "max_drawdown_control": lab_stats.max_drawdown(frame["c"]),
    }


def gate_book(book: lab_books.BookResult, start: Optional[pd.Timestamp], study: str,
              reports_dir: Path, harness_cls: Any = None, cost_model: Any = None,
              n_cpcv_splits: int = 6, n_test_splits: int = 2) -> Dict[str, Any]:
    """Run one arm through the harness gate. Never raises: a failure is
    returned as ``{"deployable": False, "error": ...}``."""
    name = f"lab_{study}_{book.name}"
    try:
        if harness_cls is None:
            from validation.harness import StrategyValidationHarness as harness_cls  # noqa: N813
        if cost_model is None:
            from execution.cost_model import TieredCostModel

            cost_model = TieredCostModel()
        from scripts.refresh_validations import _make_strategy_fn

        r = _window(book.returns, start)
        if len(r) < lab_stats.MIN_OBS:
            raise RuntimeError(f"only {len(r)} days of returns")
        X = pd.DataFrame({
            "exposure": book.exposure.reindex(r.index).fillna(0.0),
            "cost": book.costs.reindex(r.index).fillna(0.0),
        }, index=r.index)
        strategy_fn = _make_strategy_fn({book.name: r}, turnover=0.0)
        reports_dir.mkdir(parents=True, exist_ok=True)
        harness = harness_cls(
            strategy_fn=strategy_fn,
            # The names the arm held at any fill: what its universe really was.
            universe_fn=lambda *_, u=sorted({s for v in book.holdings.values() for s in v}): u,
            cost_model=cost_model,
            n_cpcv_splits=n_cpcv_splits,
            n_test_splits=n_test_splits,
            reports_dir=str(reports_dir),
            record_to_history_db=False,
        )
        report = harness.run(
            start_date=str(r.index[0].date()),
            end_date=str(r.index[-1].date()),
            X=X,
            y=r,
            strategy_name=name,
        )
        summary = report.to_summary_dict()
        keep = ("deployable", "sharpe", "dsr", "max_drawdown", "report_date")
        out = {k: summary.get(k) for k in keep}
        # PBO ranks the in-sample best of several configurations against the
        # out-of-sample median. An arm is one configuration, so the best is
        # the median and PBO is 0 by construction: it is reported as not
        # measurable, never as a pass (lab_README.md dated note, 2026-11-25).
        out["pbo"] = None
        out["pbo_note"] = "not measurable: one configuration per arm, so the harness's PBO is 0 by construction"
        out["harness_pbo"] = summary.get("pbo")
        out["n_trials"] = 1
        out["gate_basis"] = "DSR, Sharpe and max drawdown; PBO not measurable"
        return out
    except Exception as exc:  # noqa: BLE001 -- a gate failure is a result, not a crash
        logger.error("gate failed for %s: %s", name, exc, exc_info=True)
        return {"deployable": False, "error": str(exc)}


def run_l1(data: Dict[str, Any], vix: pd.Series, exclusions: Iterable[str], exclusions_sha: Optional[str],
           cost_model: Any, *, seed: int = lab_stats.DEFAULT_SEED,
           n_draws: int = lab_stats.DEFAULT_N_DRAWS, gate: Optional[Callable[..., Dict[str, Any]]] = None,
           rule: UniverseRule = UniverseRule()) -> Dict[str, Any]:
    """Build L1's books from loaded bars and compute its read."""
    adj = data["adj_close"]
    if CALENDAR_SYMBOL not in adj.columns or adj[CALENDAR_SYMBOL].dropna().empty:
        raise RuntimeError("SPY bars are missing; they are the calendar and the crash filter's market series")
    calendar = pd.DatetimeIndex(adj[CALENDAR_SYMBOL].dropna().index)
    closes = adj.reindex(calendar)
    raw = data["raw_close"]
    if CALENDAR_SYMBOL not in raw.columns or raw[CALENDAR_SYMBOL].dropna().empty:
        raise RuntimeError("SPY's as-traded closes are missing; the crash filter reads SPY's price level")
    # The crash filter reads SPY's price level, as the study registers it,
    # so it gets the as-traded closes; the adjusted series is the calendar.
    spy_price = raw[CALENDAR_SYMBOL].reindex(calendar)
    trade_prices = raw.reindex(calendar)
    # The first signal day needs a full universe window and 12-1 momentum.
    first_ok = calendar[min(len(calendar) - 1, max(rule.window, 252))]
    signals = lab_books.month_end_signal_days(calendar, start=first_ok)
    universe, uni_diag = lab_books.pit_universe(
        data["raw_close"], data["raw_volume"], calendar, signals,
        rule=rule, exclusions=exclusions, exclusions_sha256=exclusions_sha,
    )
    built = lab_books.build_l1_books(closes, universe, spy_price, vix, cost_model, sleeve_cash=SLEEVE_CASH,
                                     trade_prices=trade_prices)
    books: Dict[str, lab_books.BookResult] = built["books"]
    t0 = built["comparison_start"]
    sub0 = max(pd.Timestamp(SUBPERIOD_START), t0) if t0 is not None else None

    report: Dict[str, Any] = {
        "study": "l1_momentum",
        "primary": "d_t = managed - raw, net daily return",
        "comparison_start": str(t0.date()) if t0 is not None else None,
        "primary_read": compare(books["managed"].returns, books["raw"].returns, t0, seed, n_draws),
        "subperiod_2015": compare(books["managed"].returns, books["raw"].returns, sub0, seed, n_draws),
        "exploratory": {
            "managed_vs_control": compare(books["managed"].returns, books["control"].returns, t0, seed, n_draws),
            "raw_vs_control": compare(books["raw"].returns, books["control"].returns, t0, seed, n_draws),
            "band_only_vs_raw": compare(books["band_only"].returns, books["raw"].returns, t0, seed, n_draws),
            "crash_filter_months": built["crash_filter_months"],
            "vix_unknown_months": built["vix_unknown_months"],
        },
        # Every arm summarized over the comparison window, like the read.
        "arms": {k: b.summary(t0) for k, b in books.items()},
        "params": asdict(built["params"]),
        "universe": {
            "rule": asdict(rule),
            "exclusions_sha256": exclusions_sha,
            "rebalances": len(uni_diag),
            "short_rebalances": int(sum(1 for d in uni_diag if d["short_by"] > 0)),
            "min_size": int(min((d["size"] for d in uni_diag), default=0)),
            "by_rebalance": uni_diag,
        },
        "exposure_log": built["exposure_log"],
    }
    if gate is not None:
        report["gate"] = {arm: gate(books[arm], t0) for arm in ("raw", "managed", "control")}
    return report


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def _fmt(value: Any, pct: bool = False, digits: int = 3) -> str:
    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        return "unavailable"
    if pct:
        return f"{100.0 * float(value):.2f}%"
    return f"{float(value):.{digits}f}"


def summary_lines(report: Dict[str, Any]) -> List[str]:
    """A short plain-text read for the terminal."""
    p = report["primary_read"]
    d = p["d_t"]
    lines = [
        f"Study {report['study']}: backtest read (dry run unless frozen)",
        f"Comparison window: {d.get('start')} to {d.get('end')} ({_fmt(p['years'], digits=1)} years, n={d.get('n')})",
        f"Primary d_t (managed - raw): {_fmt(d.get('mean_annualized'), pct=True)} a year, "
        f"one-sided p = {_fmt(d.get('p_better'), digits=4)} "
        f"(90% interval {_fmt(d.get('ci90_low_annualized'), pct=True)} to {_fmt(d.get('ci90_high_annualized'), pct=True)})",
        f"Arms' correlation rho = {_fmt(p['rho'])}; this backtest detects a Sharpe gain of about "
        f"{_fmt(p['detectable_sharpe_gain'], digits=2)} with 80% power",
        f"Sharpe raw {_fmt(p['sharpe_control'], digits=2)}, managed {_fmt(p['sharpe_treatment'], digits=2)}; "
        f"max drawdown raw {_fmt(p['max_drawdown_control'], pct=True)}, managed {_fmt(p['max_drawdown_treatment'], pct=True)}",
    ]
    s = report["subperiod_2015"]["d_t"]
    lines.append(
        f"2015+ check: d_t {_fmt(s.get('mean_annualized'), pct=True)} a year, one-sided p = {_fmt(s.get('p_better'), digits=4)}"
    )
    u = report["universe"]
    lines.append(f"Universe: {u['rebalances']} rebalances, {u['short_rebalances']} short of {u['rule']['size']} (smallest {u['min_size']})")
    lines.extend(_data_lines(report))
    for arm, g in (report.get("gate") or {}).items():
        if "error" in g:
            lines.append(f"Gate {arm}: did not run ({g['error']})")
        else:
            lines.append(
                f"Gate {arm}: {'PASS' if g.get('deployable') else 'FAIL'} on DSR, Sharpe and max drawdown "
                f"(Sharpe {_fmt(g.get('sharpe'), digits=2)}, DSR {_fmt(g.get('dsr'))}, "
                f"max DD {_fmt(g.get('max_drawdown'), pct=True)}; PBO not measurable with one configuration)"
            )
    return lines


def _data_lines(report: Dict[str, Any]) -> List[str]:
    """The bars' date range, so a read made from a cache says which days it saw."""
    d = report.get("data") or {}
    if not d.get("end"):
        return []
    return [f"Bars: {d.get('start')} to {d.get('end')}"]


def _jsonable(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, (np.floating, float)):
        f = float(obj)
        return f if math.isfinite(f) else None
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (pd.Timestamp, date)):
        return obj.isoformat()[:10]
    return obj


def freeze(report: Dict[str, Any], path: Path) -> Path:
    """Write the read once. Refuses to overwrite: a frozen read stays frozen."""
    path = Path(path)
    if path.exists():
        raise FileExistsError(f"{path} already exists; a frozen read is never rewritten")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(_jsonable(report), indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)
    return path


def default_output_dir() -> Path:
    try:
        from settings import settings

        if getattr(settings, "OUTPUT_DIR", None):
            return Path(settings.OUTPUT_DIR)
    except Exception:  # noqa: BLE001 -- settings problems fall back to ./output
        pass
    return Path("output")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _parse_date(text: str) -> str:
    return pd.Timestamp(text).strftime("%Y-%m-%d")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="lab_backtest",
        description="Run a paper lab study's pre-registered backtest and print its read (dry run unless --freeze).",
    )
    p.add_argument("--study", choices=STUDIES, required=True)
    p.add_argument("--start", type=_parse_date, default=DEFAULT_START)
    p.add_argument("--end", type=_parse_date, default=None,
                   help="last day of bars (default today; with --bars-cache, the cached bars' end)")
    p.add_argument("--db", type=Path, default=None, help="local database (opened read-only)")
    p.add_argument("--candidates-file", type=Path, default=None, help="symbols to consider, instead of price_bars")
    p.add_argument("--exclude-file", type=Path, default=DEFAULT_EXCLUDE_FILE)
    p.add_argument("--bars-cache", type=Path, default=None, help="pickle to reuse fetched bars across runs")
    p.add_argument("--output-dir", type=Path, default=None)
    p.add_argument("--no-gate", action="store_true", help="skip the harness gate (faster look at d_t)")
    p.add_argument("--freeze", action="store_true", help="save the read; refuses if one was saved already")
    p.add_argument("--json", action="store_true", help="print the whole read as JSON")
    p.add_argument("--n-draws", type=int, default=lab_stats.DEFAULT_N_DRAWS, help=argparse.SUPPRESS)
    return p


def main(argv: Optional[Sequence[str]] = None, *, fetch: Optional[BarsFetcher] = None,
         harness_cls: Any = None, cost_model: Any = None) -> int:
    args = build_parser().parse_args(argv)
    end_given = args.end is not None
    if not end_given:
        args.end = date.today().isoformat()
    if args.start >= args.end:
        print("--start must be before --end", file=sys.stderr)
        return 1
    if args.freeze and args.n_draws != lab_stats.DEFAULT_N_DRAWS:
        print("a frozen read must use the registered 10,000 draws", file=sys.stderr)
        return 1
    output_dir = args.output_dir or default_output_dir()
    frozen_path = output_dir / "lab_studies" / f"{STUDY_FILES[args.study]}_backtest.json"
    if args.freeze and frozen_path.exists():
        print(frozen_path.read_text(encoding="utf-8"))
        print(f"{frozen_path} is already frozen; printed it instead of re-running.", file=sys.stderr)
        return 0
    try:
        db_path = args.db or default_db_path()
        conn = connect_readonly(db_path)
        try:
            candidates = read_candidates_file(args.candidates_file) if args.candidates_file else read_candidates(conn)
            vix = read_vix(conn)
        finally:
            conn.close()
        exclusions, ex_sha = read_exclusions(args.exclude_file)
        symbols = sorted((set(candidates) - exclusions) | {CALENDAR_SYMBOL})
        data = load_bars(symbols, args.start, args.end, fetch or fmp_fetch_bars, args.bars_cache,
                         match_end=end_given)
        args.end = data.get("end") or args.end
        if cost_model is None:
            from execution.cost_model import TieredCostModel

            cost_model = TieredCostModel()
        gate = None
        if not args.no_gate:
            reports_dir = output_dir / "lab_studies" / "harness"

            def gate(book, start):  # noqa: E306
                return gate_book(book, start, args.study, reports_dir, harness_cls=harness_cls)
        report = run_l1(data, vix, exclusions, ex_sha, cost_model,
                        n_draws=args.n_draws, gate=gate)
        report["data"] = {
            "start": args.start,
            "end": args.end,
            "symbols_requested": data["requested"],
            "symbols_with_return_bars": data["fetched_returns"],
            "symbols_with_universe_bars": data["fetched_universe"],
            "vix_days": int(len(vix)),
            "candidates_source": str(args.candidates_file) if args.candidates_file else "price_bars",
            "survivorship": "candidates are symbols that exist today; see lab_README.md rule 1",
        }
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 -- top-level CLI error
        logger.error("lab backtest failed: %s", exc, exc_info=True)
        print(f"lab backtest failed: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(_jsonable(report), indent=2, sort_keys=True))
    else:
        print("\n".join(summary_lines(report)))
    if args.freeze:
        print(f"Frozen read saved to {freeze(report, frozen_path)}")
    gate_problem = any(not g.get("deployable") for g in (report.get("gate") or {}).values()
                       if isinstance(g, dict))
    short = report["universe"]["short_rebalances"] > 0
    return 2 if (gate_problem or short) else 0


if __name__ == "__main__":
    from scripts._bootstrap import bootstrap

    bootstrap()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    raise SystemExit(main())
