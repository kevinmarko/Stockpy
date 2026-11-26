"""
scripts/paper_cost_calibration.py
=================================
Read-only report: does the paper cost model (``TieredCostModel``, as the FMP
paper broker applies it) charge what REAL Robinhood fills actually cost?

For each real fill in ``data/broker_fills_store.py`` (opened with a
database-level read-only engine) it finds a reference price at the fill time
-- the mid of a supplied bid/ask quote, else the close of the last intraday
bar that ended at or before the fill -- and reports realized slippage in bps
(positive = cost to us) next to the model's charge, aggregated by tier, side,
session and order size with a verdict per bucket. The maths and the exact
definitions live in ``validation/paper_cost_calibration.py``.

It never writes any store: not the broker fills store, not the paper ledger,
not the transactions ledger. Its only output is markdown on stdout or at
``--out``. With ``--fetch`` it makes read-only FMP calls (intraday bars, and
quotes for market caps); ``data/fmp_client.py`` may record an out-of-plan
endpoint in its own observability file (``fmp_plan_skips.json``), as every
FMP caller does.

Examples::

    # On the Mac, against the real fills, fetching 1-minute bars from FMP:
    python -m scripts.paper_cost_calibration --fetch --interval 1min \\
        --out ~/Desktop/paper_cost_calibration.md

    # Offline, from fixture files:
    python -m scripts.paper_cost_calibration --fills-json fills.json \\
        --bars-dir bars/ --market-caps caps.csv

``--json-out PATH`` also writes the report as strict JSON (NaN -> null,
``validation.paper_cost_calibration.report_to_dict``); the Pilots API
Diagnostics bench reads ``OUTPUT_DIR/diagnostics/paper_cost_calibration.json``.

Exit codes: 0 = report written (even when every fill is unmeasured);
2 = bad arguments, an unreadable input file or an unwritable ``--json-out``.
"""
from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

if __name__ == "__main__":  # pragma: no cover - re-exec only when run as a script
    from scripts._bootstrap import bootstrap

    bootstrap()

import argparse  # noqa: E402
import csv  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402
from datetime import date  # noqa: E402
from typing import Any, Dict, Iterable, List, Optional, Sequence  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

import pandas as pd  # noqa: E402

from validation import paper_cost_calibration as pcc  # noqa: E402

logger = logging.getLogger(__name__)

_ET = ZoneInfo("America/New_York")
#: FMP /historical-chart intervals this report accepts, in seconds.
INTERVAL_SECONDS: Dict[str, int] = {
    "1min": 60,
    "5min": 300,
    "15min": 900,
    "30min": 1800,
    "1hour": 3600,
}


# --------------------------------------------------------------------------- #
# Loaders (all read-only)
# --------------------------------------------------------------------------- #

def load_fills_json(path: Path) -> List[Any]:
    """``OrderFill`` objects from a JSON list of ``OrderFill.to_dict()`` rows."""
    from data.robinhood_orders import OrderFill

    rows = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(rows, list):
        raise ValueError(f"{path}: expected a JSON list of fills")
    return [OrderFill.from_dict(r) for r in rows]


def load_fills_store(db_url: Optional[str]) -> List[Any]:
    """Every fill in the broker fills store, through a READ-ONLY engine."""
    from data.broker_fills_store import BrokerFillsStore

    return BrokerFillsStore(db_url, readonly=True).all_fills()


def filter_fills(
    fills: Iterable[Any],
    *,
    symbols: Optional[Sequence[str]] = None,
    since: Optional[date] = None,
    until: Optional[date] = None,
) -> List[Any]:
    """Fills for ``symbols`` with an ET fill date in [since, until]."""
    wanted = {s.upper() for s in symbols} if symbols else None
    out = []
    for f in fills:
        if wanted is not None and str(f.symbol).upper() not in wanted:
            continue
        d = pcc._as_utc(f.timestamp).astimezone(_ET).date()
        if since is not None and d < since:
            continue
        if until is not None and d > until:
            continue
        out.append(f)
    return out


def _bars_frame(rows: List[Dict[str, Any]]) -> Optional[pd.DataFrame]:
    """FMP-shaped bar dicts (``date``, ``close`` ...) -> ``Close`` frame."""
    from data.market_data import _fmp_bars_payload_to_df

    return _fmp_bars_payload_to_df(rows)


def load_bars_dir(directory: Path, symbols: Iterable[str]) -> Dict[str, pd.DataFrame]:
    """``<SYMBOL>.csv`` per symbol: columns ``date,open,high,low,close[,volume]``
    (FMP's /historical-chart shape). A missing file means no bars for that
    symbol, so its fills are unmeasured -- never an error."""
    out: Dict[str, pd.DataFrame] = {}
    for sym in sorted({s.upper() for s in symbols}):
        path = Path(directory) / f"{sym}.csv"
        if not path.exists():
            continue
        with path.open(newline="", encoding="utf-8") as fh:
            rows = [{k.strip().lower(): v for k, v in row.items()} for row in csv.DictReader(fh)]
        df = _bars_frame(rows)
        if df is not None and len(df):
            out[sym] = df
    return out


def fetch_bars_fmp(fills: Sequence[Any], interval: str) -> Dict[str, pd.DataFrame]:
    """Intraday bars from FMP for each symbol over the ET dates of its fills.

    One request per symbol per ET date (FMP caps the rows per intraday call).
    A failed fetch leaves that day without bars, so its fills are listed as
    unmeasured with the reason; nothing is retried or invented.

    A symbol-day holding any fill outside the regular session (pre-market,
    after-hours, overnight) is requested with ``extended=true`` so FMP returns
    the extended-hours bars those fills are priced against; a regular-only day
    is requested exactly as before. A day FMP still has no extended bars for
    leaves its fills unmeasured with the usual reason.
    """
    from data import fmp_client

    days: Dict[str, set] = {}
    ext_days: Dict[str, set] = {}
    for f in fills:
        d = pcc._as_utc(f.timestamp).astimezone(_ET).date()
        sym = str(f.symbol).upper()
        days.setdefault(sym, set()).add(d)
        if pcc.classify_session(f.timestamp) != "regular":
            ext_days.setdefault(sym, set()).add(d)
    out: Dict[str, pd.DataFrame] = {}
    for sym, ds in sorted(days.items()):
        frames = []
        for d in sorted(ds):
            try:
                kwargs: Dict[str, Any] = {}
                if d in ext_days.get(sym, ()):
                    kwargs["extended"] = True
                payload = fmp_client.intraday(
                    sym, interval=interval, from_date=d.isoformat(), to_date=d.isoformat(),
                    **kwargs,
                )
                df = _bars_frame(payload if isinstance(payload, list) else [])
                if df is not None and len(df):
                    frames.append(df)
                else:
                    logger.warning("No %s bars from FMP for %s on %s", interval, sym, d)
            except Exception as exc:  # noqa: BLE001 - dead-letter one symbol-day
                logger.warning("FMP %s bars for %s on %s failed: %s", interval, sym, d, exc)
        if frames:
            df = pd.concat(frames)
            out[sym] = df[~df.index.duplicated(keep="last")].sort_index()
    return out


def load_quotes_csv(path: Path) -> Dict[str, pd.DataFrame]:
    """``symbol,timestamp,bid,ask`` rows (timestamp ISO-8601; naive = UTC)."""
    df = pd.read_csv(path)
    cols = {c.lower().strip(): c for c in df.columns}
    missing = {"symbol", "timestamp", "bid", "ask"} - set(cols)
    if missing:
        raise ValueError(f"{path}: missing columns {sorted(missing)}")
    df = df.rename(columns={v: k for k, v in cols.items()})
    ts = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
    df = df.assign(timestamp=ts).dropna(subset=["timestamp"])
    out: Dict[str, pd.DataFrame] = {}
    for sym, grp in df.groupby(df["symbol"].astype(str).str.upper()):
        out[sym] = grp.set_index("timestamp")[["bid", "ask"]].sort_index()
    return out


def load_market_caps(path: Path) -> Dict[str, pcc.MarketCapInfo]:
    """JSON ``{symbol: cap}`` or CSV ``symbol,market_cap``. A blank or
    non-positive cap is unknown (None), never 0."""
    path = Path(path)
    if path.suffix.lower() == ".json":
        raw = json.loads(path.read_text(encoding="utf-8"))
        items = raw.items()
    else:
        with path.open(newline="", encoding="utf-8") as fh:
            items = [
                (row.get("symbol", ""), row.get("market_cap"))
                for row in ({k.strip().lower(): v for k, v in r.items()} for r in csv.DictReader(fh))
            ]
    out: Dict[str, pcc.MarketCapInfo] = {}
    for sym, cap in items:
        value = pcc._finite_pos(cap)
        out[str(sym).upper()] = pcc.MarketCapInfo(value, "file" if value is not None else "unknown")
    return out


def fetch_market_caps_fmp(symbols: Iterable[str]) -> Dict[str, pcc.MarketCapInfo]:
    """Today's FMP quote ``marketCap`` per symbol -- the field the paper broker
    tiers on. It is current, not as of the fill, and says so."""
    from data import fmp_client

    out: Dict[str, pcc.MarketCapInfo] = {}
    for sym in sorted({s.upper() for s in symbols}):
        try:
            resp = fmp_client.quote(sym)
            row = resp[0] if isinstance(resp, list) and resp else {}
            value = pcc._finite_pos(row.get("marketCap"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("FMP quote for %s failed: %s", sym, exc)
            value = None
        out[sym] = pcc.MarketCapInfo(value, "FMP quote, current" if value is not None else "unknown")
    return out


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def _date(value: str) -> date:
    return date.fromisoformat(value)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m scripts.paper_cost_calibration",
        description=(
            "Compare the paper cost model (TieredCostModel) with what real Robinhood fills cost. "
            "Read-only: writes no store; prints markdown or writes it to --out."
        ),
    )
    src = p.add_argument_group("fills")
    src.add_argument("--fills-json", type=Path, help="JSON list of OrderFill dicts instead of the broker fills store.")
    src.add_argument("--db-url", help="Database URL for the broker fills store (default: db_config's).")
    src.add_argument("--symbol", action="append", help="Only this symbol (repeatable).")
    src.add_argument("--since", type=_date, help="First ET fill date (YYYY-MM-DD).")
    src.add_argument("--until", type=_date, help="Last ET fill date (YYYY-MM-DD).")

    ref = p.add_argument_group("reference prices")
    ref.add_argument("--fetch", action="store_true",
                     help="Fetch intraday bars (and market caps, unless --market-caps) from FMP, read-only.")
    ref.add_argument("--bars-dir", type=Path, help="Directory of <SYMBOL>.csv intraday bars (FMP shape).")
    ref.add_argument("--interval", choices=sorted(INTERVAL_SECONDS, key=INTERVAL_SECONDS.get), default="1min",
                     help="Bar interval (default 1min). Only 1hour was probed on FMP Starter.")
    ref.add_argument("--bars-tz", default="America/New_York",
                     help="Time zone of naive bar timestamps (default America/New_York, FMP's).")
    ref.add_argument("--bar-label", choices=("start", "end"), default="start",
                     help="Whether a bar's timestamp is its start (FMP, default) or its end.")
    ref.add_argument("--quotes-csv", type=Path,
                     help="Optional symbol,timestamp,bid,ask quotes; a quote at/before the fill gives a mid reference.")
    ref.add_argument("--max-reference-age-seconds", type=float, default=pcc.DEFAULT_MAX_REFERENCE_AGE_S,
                     help=f"Oldest usable reference before the fill (default {pcc.DEFAULT_MAX_REFERENCE_AGE_S:.0f}).")
    ref.add_argument("--max-abs-deviation-bps", type=float, default=pcc.DEFAULT_MAX_ABS_DEVIATION_BPS,
                     help="A fill further than this from its reference is a data problem and is excluded "
                          f"(default {pcc.DEFAULT_MAX_ABS_DEVIATION_BPS:.0f}).")

    mdl = p.add_argument_group("model")
    mdl.add_argument("--market-caps", type=Path, help="JSON {symbol: cap} or CSV symbol,market_cap.")
    mdl.add_argument("--order-type", choices=("market", "limit"), default="market",
                     help="Order type to price in the model (Robinhood fills do not record it; default market).")

    st = p.add_argument_group("statistics")
    st.add_argument("--draws", type=int, default=pcc.DEFAULT_N_DRAWS, help="Bootstrap draws.")
    st.add_argument("--seed", type=int, default=pcc.DEFAULT_SEED, help="Bootstrap seed.")
    st.add_argument("--min-fills", type=int, default=pcc.MIN_FILLS_FOR_VERDICT,
                    help=f"Compared fills a bucket needs for a verdict (default {pcc.MIN_FILLS_FOR_VERDICT}).")

    p.add_argument("--out", type=Path, help="Write the markdown here instead of stdout.")
    p.add_argument("--json-out", type=Path,
                   help="Also write the report as JSON here (NaN -> null), e.g. "
                        "$OUTPUT_DIR/diagnostics/paper_cost_calibration.json for the Diagnostics bench.")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s", stream=sys.stderr)
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.fetch and args.bars_dir:
        parser.error("use --fetch or --bars-dir, not both")
    if not args.fetch and not args.bars_dir and not args.quotes_csv:
        parser.error("no reference source: pass --fetch, --bars-dir or --quotes-csv")

    try:
        if args.fills_json:
            fills = load_fills_json(args.fills_json)
            fills_source = f"`{args.fills_json}`"
        else:
            fills = load_fills_store(args.db_url)
            fills_source = "the broker fills store (read-only engine)"
        fills = filter_fills(fills, symbols=args.symbol, since=args.since, until=args.until)
        symbols = {str(f.symbol).upper() for f in fills}

        if args.fetch:
            bars = fetch_bars_fmp(fills, args.interval)
            bars_source = f"FMP /historical-chart/{args.interval}"
        elif args.bars_dir:
            bars = load_bars_dir(args.bars_dir, symbols)
            bars_source = f"`{args.bars_dir}`"
        else:
            bars, bars_source = {}, "none"
        quotes = load_quotes_csv(args.quotes_csv) if args.quotes_csv else {}

        if args.market_caps:
            caps = load_market_caps(args.market_caps)
            caps_source = f"`{args.market_caps}`"
        elif args.fetch:
            caps = fetch_market_caps_fmp(symbols)
            caps_source = "today's FMP quote marketCap (not as of each fill)"
        else:
            caps, caps_source = {}, "none supplied (every cap unknown)"
    except (OSError, ValueError, KeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    report = pcc.build_report(
        fills,
        bars=bars,
        quotes=quotes,
        market_caps=caps,
        order_type=args.order_type,
        interval_s=float(INTERVAL_SECONDS[args.interval]),
        bars_tz=args.bars_tz,
        bar_label=args.bar_label,
        max_reference_age_s=args.max_reference_age_seconds,
        max_abs_deviation_bps=args.max_abs_deviation_bps,
        n_draws=args.draws,
        seed=args.seed,
        min_n=args.min_fills,
        params={
            "fills_source": fills_source,
            "bars_source": bars_source + (f" + quotes `{args.quotes_csv}`" if args.quotes_csv else ""),
            "interval_label": args.interval,
            "market_caps_source": caps_source,
        },
    )
    text = pcc.render_markdown(report)
    if args.out:
        out = args.out.expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        print(f"wrote {out} ({len(report.measured)} measured, {len(report.unmeasured)} unmeasured)", file=sys.stderr)
    else:
        sys.stdout.write(text)
    if args.json_out:
        jout = args.json_out.expanduser()
        try:
            jout.parent.mkdir(parents=True, exist_ok=True)
            tmp = jout.with_name(jout.name + ".tmp")
            tmp.write_text(json.dumps(pcc.report_to_dict(report), indent=2, allow_nan=False), encoding="utf-8")
            tmp.replace(jout)
        except (OSError, ValueError) as exc:
            print(f"error: could not write --json-out {jout}: {exc}", file=sys.stderr)
            return 2
        print(f"wrote {jout}", file=sys.stderr)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
