"""How much does the paper lab's candidate list flatter a backtest?

Builds ``lab/control/equal_weight`` (every universe member, monthly, net of
``TieredCostModel`` costs) twice from January 2016: once on today's
``price_bars`` symbols, the list every registered study uses, and once with
the reviewed names in ``docs/experiments/lab_dated_candidates.csv`` added
(``validation/lab_candidates.py``). It builds **no study's treatment arm**, so it
says nothing new about L1 to L16 and re-runs no frozen read.

Offline: it reads the FMP bar store and never downloads. Seed the names first,
in bulk hours::

    python -m scripts.lab_candidate_compare --write-symbols FILE
    python -m data.eod_bar_store seed --symbols-file FILE --start 2014-01-01
    python -m scripts.lab_candidate_compare --names-only   # which names are usable; no return
    python -m scripts.lab_candidate_compare

The result is written once to ``OUTPUT_DIR/lab_candidates/equal_weight_compare.json``
and printed from there afterwards.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import pandas as pd

if __name__ == "__main__":  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from scripts._bootstrap import bootstrap

    bootstrap()

from scripts import lab_backtest as bt  # noqa: E402
from scripts.build_lab_universe import UniverseRule, connect_readonly, default_db_path, read_exclusions  # noqa: E402
from validation import lab_books, lab_candidates, lab_price_books  # noqa: E402

#: Bars start early enough for the 60-session window before the first signal.
DATA_START = "2015-06-01"
FIRST_SIGNAL = pd.Timestamp("2015-12-31")


def equal_weight(data: Dict[str, Any], exclusions: Any, ex_sha: Optional[str], cost_model: Any,
                 rule: UniverseRule = UniverseRule(), first_signal: pd.Timestamp = FIRST_SIGNAL) -> Dict[str, Any]:
    """The equal-weight book on ``data`` from the first signal on."""
    cal = bt.lab_calendar(data)
    signals = lab_books.month_end_signal_days(cal, start=first_signal)
    universe, diag = lab_books.pit_universe(data["raw_close"], data["raw_volume"], cal, signals, rule=rule,
                                            exclusions=exclusions, exclusions_sha256=ex_sha)
    book = lab_books.simulate_book("equal_weight", data["adj_close"].reindex(cal),
                                   lab_price_books.equal_weight_schedule(cal, universe), cost_model,
                                   bt.SLEEVE_CASH, data["raw_close"].reindex(cal))
    later = cal[cal > book.start] if book.start is not None else []
    start = pd.Timestamp(later[0]) if len(later) else None
    return {"book": book, "universe": universe, "start": start, "summary": book.summary(start),
            "min_size": min((d["size"] for d in diag), default=0)}


def compare(data: Dict[str, Any], current: Sequence[str], rows: Sequence[lab_candidates.DatedCandidate],
            exclusions: Any, ex_sha: Optional[str], cost_model: Any, rule: UniverseRule = UniverseRule(),
            first_signal: pd.Timestamp = FIRST_SIGNAL) -> Dict[str, Any]:
    """Old list against fuller list, on the same days."""
    keep = {str(s).upper() for s in current} | {bt.CALENDAR_SYMBOL}
    old_data = dict(data)
    for k in ("adj_close", "raw_close", "raw_volume"):
        old_data[k] = data[k][[c for c in data[k].columns if c in keep]]
    new_data, names = lab_candidates.apply_dated_candidates(data, rows, bt.lab_calendar(data), rule=rule,
                                                            already_followed=sorted(keep))
    old = equal_weight(old_data, exclusions, ex_sha, cost_model, rule, first_signal)
    new = equal_weight(new_data, exclusions, ex_sha, cost_model, rule, first_signal)
    o, n = old["book"].returns, new["book"].returns
    both = pd.concat([o, n], axis=1, keys=["old", "new"]).loc[old["start"]:].dropna()
    ann = lab_books.TRADING_DAYS_PER_YEAR
    diff = both["old"] - both["new"]
    added = set(names["used"])
    return {
        "current": old["summary"], "fuller": new["summary"],
        "current_mean_annual": float(both["old"].mean() * ann), "fuller_mean_annual": float(both["new"].mean() * ann),
        "flattery_mean_annual": float(diff.mean() * ann),
        "flattery_by_year": {str(y): float(v.mean() * ann) for y, v in diff.groupby(diff.index.year)},
        "added_names_in_universe": {str(s.date()): len(added & set(m)) for s, m in new["universe"].items()
                                    if s.month == 12},
        "min_universe_size": {"current": old["min_size"], "fuller": new["min_size"]},
        "names": names,
    }


def read_bars(symbols: List[str], start: str, end: Optional[str]) -> Dict[str, Any]:
    """The store's bars, offline. Raises unless every symbol was asked for."""
    from data import eod_bar_store as ebs

    store = ebs.get_store()
    if end is None:
        cov = store.coverage_many(bt.UNIVERSE_VARIANT, symbols)
        missing = sorted(set(symbols) - {s for s, c in cov.items() if c.checked_through})
        if missing:
            raise bt.BarsUnavailable(f"{len(missing)} names not in the bar store (seed them first): {missing[:8]}")
        end = min(c.checked_through for c in cov.values())
    manifest = store.manifest(symbols, [bt.RETURNS_VARIANT, bt.UNIVERSE_VARIANT], start, end)
    if not manifest.complete:
        raise bt.BarsUnavailable(manifest.summary())
    return {"adj_close": store.read_wide(symbols, bt.RETURNS_VARIANT, start, end),
            "raw_close": store.read_wide(symbols, bt.UNIVERSE_VARIANT, start, end),
            "raw_volume": store.read_wide(symbols, bt.UNIVERSE_VARIANT, start, end, column="Volume"),
            "end": end, "manifest_sha": manifest.manifest_sha}


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--end", default=None, help="last session (default: the last one every name was checked through)")
    ap.add_argument("--db", type=Path, default=None)
    ap.add_argument("--output-dir", type=Path, default=None)
    ap.add_argument("--dated-file", type=Path, default=lab_candidates.DEFAULT_PATH)
    ap.add_argument("--write-symbols", type=Path, default=None, metavar="FILE",
                    help="write the listed names, one per line, for the bar store's seed job; computes nothing")
    ap.add_argument("--names-only", action="store_true",
                    help="print which listed names are used, rejected or without bars; computes and writes nothing")
    args = ap.parse_args(argv)
    rows, sha = lab_candidates.read_dated_candidates(args.dated_file)
    if args.write_symbols is not None:
        args.write_symbols.write_text("".join(f"{r.symbol}\n" for r in rows), encoding="utf-8")
        print(f"{len(rows)} names written to {args.write_symbols}")
        return 0
    from data.eod_bar_store import EodBarsUnavailable

    if args.names_only:
        try:
            data = read_bars(sorted({r.symbol for r in rows} | {bt.CALENDAR_SYMBOL}), DATA_START, args.end)
        except (bt.BarsUnavailable, EodBarsUnavailable) as exc:
            print(f"bars unavailable: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(lab_candidates.apply_dated_candidates(data, rows, bt.lab_calendar(data))[1], indent=2,
                         sort_keys=True))
        return 0
    out = (args.output_dir or bt.default_output_dir()) / "lab_candidates" / "equal_weight_compare.json"
    if out.exists():
        print(out.read_text(encoding="utf-8"))
        print(f"{out} exists; printed it instead of re-running.", file=sys.stderr)
        return 0
    exclusions, ex_sha = read_exclusions(bt.build_parser().get_default("exclude_file"))
    try:
        conn = connect_readonly(args.db or default_db_path())
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    try:
        current = sorted((set(bt.read_candidates(conn)) - set(exclusions)) | {bt.CALENDAR_SYMBOL})
    finally:
        conn.close()
    from execution.cost_model import TieredCostModel

    try:
        data = read_bars(sorted(set(current) | {r.symbol for r in rows}), DATA_START, args.end)
    except (bt.BarsUnavailable, EodBarsUnavailable) as exc:
        print(f"bars unavailable: {exc}; nothing computed", file=sys.stderr)
        return 1
    report = compare(data, current, rows, exclusions, ex_sha, TieredCostModel())
    report.update({"end": data["end"], "manifest_sha": data["manifest_sha"], "dated_file_sha256": sha,
                   "current_names": len(current)})
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, indent=2, sort_keys=True, default=str), encoding="utf-8")
    os.replace(tmp, out)
    print(out.read_text(encoding="utf-8"))
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
