"""
scripts/lab_l3_label_check.py
=============================
How much of L3's frozen edge comes from which names have a sector label?
A separate, exploratory analysis fixed in ``docs/experiments/l3_quality.md``
(dated note of 2026-12-23) before any of its numbers existed. It never
re-runs, rewrites or decides anything about the frozen read.

L3's quality arm ranks only names with a label in
``forecasting/data/ticker_sectors.csv``, the S&P 500 members on the day that
file was built. Its control ranks any name. The check rebuilds L3's books, by
the same code (``validation/lab_quality.py::build_l3_books``) on the same
inputs, in four versions:

* ``as_frozen``: the read's own inputs. Must reproduce the frozen d_t and the
  frozen input counts at every rebalance, or the run stops.
* ``rankable_only``: at each signal day both arms choose from the names both
  could rank. A diagnostic only: inside a pool of later index members the
  control's tilt to small names picks later winners, which favours it.
* ``full_labels``: L2's label map (nearly every name labelled), same universe.
* ``full_labels_rankable_only``: both changes. The main comparison.

Offline and read-only: it reads the read's cached bars and EDGAR facts, opens
the database read-only, and writes only ``--out``. Example (on the Mac)::

    python -m scripts.lab_l3_label_check --bars B.pkl --facts F.pkl \
        --candidates C.txt --frozen l3_quality_backtest.json --out result.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

import pandas as pd

# bootstrap() re-runs this file by path, which puts scripts/ first on sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import lab_backtest as lb  # noqa: E402
from validation import lab_books, lab_quality  # noqa: E402

logger = logging.getLogger("lab_l3_label_check")

#: The rebuilt d_t must equal the frozen one to this many units of annual
#: return (0.00001%/yr): floating-point noise only.
REPRODUCE_TOL = 1e-7
VARIANTS = ("as_frozen", "rankable_only", "full_labels", "full_labels_rankable_only")
MAIN_VERSION = "full_labels_rankable_only"
PAIRS = (("quality", "multifactor"), ("quality", "pool_equal_weight"), ("multifactor", "pool_equal_weight"))


def rankable_universe(closes: pd.DataFrame, raw_close: pd.DataFrame, universe: Mapping[pd.Timestamp, Sequence[str]],
                      edgar_facts: Mapping[str, pd.DataFrame], fundamentals: Mapping[str, pd.DataFrame],
                      sector_of: Mapping[str, str],
                      params: lab_quality.L3Params = lab_quality.L3Params()) -> Dict[pd.Timestamp, List[str]]:
    """Each signal day's members that BOTH arms give a score, by the same
    functions :func:`validation.lab_quality.build_l3_books` ranks with."""
    splits = lab_quality.split_index(raw_close.reindex(closes.index), closes, params.split_threshold)
    traded = {str(c): raw_close[c].dropna() for c in raw_close.columns}
    out: Dict[pd.Timestamp, List[str]] = {}
    for s in sorted(pd.Timestamp(x) for x in universe):
        members = [str(m) for m in universe[s] if str(m) in closes.columns]
        edgar = lab_quality.edgar_inputs_asof(edgar_facts, members, s, params.max_input_age_days)
        fund = lab_quality.fundamentals_inputs_asof(fundamentals, traded, members, s, params, splits)
        q_in = pd.concat([edgar, fund[["leverage", "earnings_vol"]]], axis=1)[list(lab_quality.QUALITY_INPUTS)]
        groups = lab_quality._default_peer_groups({m: sector_of.get(m) for m in members})
        q = lab_books.rank_members(lab_quality.sector_neutral_composite(q_in, groups, params), members)
        m = lab_books.rank_members(lab_quality.multifactor_composite(
            lab_quality.multifactor_inputs_asof(closes, fund, members, s, params), params), members)
        out[s] = sorted(set(q) & set(m))
    return out


def _equal_weight(name: str, closes: pd.DataFrame, raw_close: pd.DataFrame,
                  pool: Mapping[pd.Timestamp, Sequence[str]], cost_model: Any) -> lab_books.BookResult:
    """Every name of ``pool``, equal weight, rebalanced on L3's quarterly fills."""
    signals = sorted(pool)
    fills = lab_books.fill_days(pd.DatetimeIndex(closes.index), signals, 1)
    sched = {fills[s]: lab_books._equal_weights([m for m in pool[s] if m in closes.columns])
             for s in signals if s in fills}
    return lab_books.simulate_book(name, closes, sched, cost_model, lb.SLEEVE_CASH, raw_close)


def verdict(frozen_mean: float, main: Mapping[str, Any], drop: Mapping[str, Any]) -> str:
    """The reading rule of the study file, on the main comparison's d_t and the
    paired drop from the frozen d_t. An unmeasured number is never a verdict."""
    mean, p, low = main["mean_annualized"], main["p_better"], drop["ci90_low_annualized"]
    if mean is None or p is None or low is None:
        return "unavailable"
    if mean < frozen_mean / 2 and low > 0:
        return "mostly labels or data availability"
    if mean >= frozen_mean / 2 and p < 0.05:
        return "holds up"
    return "unclear"


def _overlap(a: lab_books.BookResult, b: lab_books.BookResult, start: pd.Timestamp) -> Optional[float]:
    """Mean share of ``a``'s names also in ``b``, over fills from ``start``."""
    days = [d for d in a.holdings if d >= start and a.holdings[d] and d in b.holdings]
    if not days:
        return None
    return float(sum(len(set(a.holdings[d]) & set(b.holdings[d])) / len(a.holdings[d]) for d in days) / len(days))


def run_check(data: Dict[str, Any], u: Dict[str, Any], edgar_facts: Mapping[str, pd.DataFrame],
              fundamentals: Mapping[str, pd.DataFrame], labels: Mapping[str, str], full_labels: Mapping[str, str],
              frozen: Mapping[str, Any], cost_model: Any, *, n_draws: int = lb.lab_stats.DEFAULT_N_DRAWS,
              tol: float = REPRODUCE_TOL) -> Dict[str, Any]:
    """The four versions of L3's books. ``status`` is ``not_reproduced``, with
    no other number, when ``as_frozen`` does not give the frozen d_t."""
    closes = data["adj_close"].reindex(u["calendar"])
    raw_close = data["raw_close"].reindex(u["calendar"])
    floor = pd.Timestamp(lb.L3_STUDY_START)

    def build(universe: Mapping[pd.Timestamp, Sequence[str]], sector_of: Mapping[str, str]) -> Dict[str, Any]:
        return lab_quality.build_l3_books(closes, raw_close, universe, edgar_facts, fundamentals, sector_of,
                                          cost_model, sleeve_cash=lb.SLEEVE_CASH, min_start=floor)

    base = build(u["universe"], labels)
    t0 = base["comparison_start"]
    q0, m0 = base["books"]["quality"], base["books"]["multifactor"]
    first = lb.compare(q0.returns, m0.returns, t0, n_draws=n_draws)
    want = frozen["primary_read"]["d_t"]
    got = first["d_t"]
    same = (str(t0.date()) if t0 is not None else None) == frozen["comparison_start"] and got["n"] == want["n"] \
        and got["mean_annualized"] is not None and abs(got["mean_annualized"] - want["mean_annualized"]) <= tol
    # Quality never ranks an unlabelled name here, so d_t alone cannot see that such a
    # name's inputs are missing; the input counts, over every member, can.
    inputs_same = lb._jsonable(base["coverage"]) == frozen["coverage_by_rebalance"]
    same = bool(same and inputs_same)
    reproduction = {"matches": same, "input_counts_match": inputs_same, "rebuilt": got["mean_annualized"], "frozen": want["mean_annualized"],
                    "n_rebuilt": got["n"], "n_frozen": want["n"], "tolerance": tol}
    if not same:
        return {"status": "not_reproduced", "reproduction": reproduction}

    pools = {"labels": rankable_universe(closes, raw_close, u["universe"], edgar_facts, fundamentals, labels),
             "full": rankable_universe(closes, raw_close, u["universe"], edgar_facts, fundamentals, full_labels)}
    runs = {"as_frozen": (u["universe"], labels, "labels", base),
            "rankable_only": (pools["labels"], labels, "labels", None),
            "full_labels": (u["universe"], full_labels, "full", None),
            "full_labels_rankable_only": (pools["full"], full_labels, "full", None)}
    pool_books = {k: _equal_weight(f"pool_{k}", closes, raw_close, p, cost_model) for k, p in pools.items()}
    everyone = _equal_weight("everyone", closes, raw_close, u["universe"], cost_model)

    versions: Dict[str, Any] = {}
    for name in VARIANTS:
        universe, sector_of, pool, built = runs[name]
        built = built or build(universe, sector_of)
        books = {**built["books"], "pool_equal_weight": pool_books[pool]}
        cov = [r for r in built["coverage"] if pd.Timestamp(r["signal_day"]) >= floor]
        sub0 = max(pd.Timestamp(lb.SUBPERIOD_START), t0)
        versions[name] = {
            "d_t": {f"{a}_minus_{b}": lb.compare(books[a].returns, books[b].returns, t0, n_draws=n_draws)
                    for a, b in PAIRS},
            "drop_from_frozen": lb.compare(
                q0.returns - m0.returns, books["quality"].returns - books["multifactor"].returns, t0,
                n_draws=n_draws)["d_t"],
            "since_2015": lb.compare(books["quality"].returns, books["multifactor"].returns, sub0, n_draws=n_draws),
            "gross": lb.compare(books["quality"].gross_returns, books["multifactor"].gross_returns, t0,
                                n_draws=n_draws),
            "arms": {k: b.summary(t0) for k, b in books.items() if k != "control"},
            "mean_ranked": {k: float(pd.Series([r[k] for r in cov]).mean())
                            for k in ("members", "quality_ranked", "multifactor_ranked")},
            "names_shared_with_frozen": {"quality": _overlap(books["quality"], q0, t0),
                                         "multifactor": _overlap(books["multifactor"], m0, t0)},
            "comparison_start_own": str(built["comparison_start"].date()) if built["comparison_start"] else None,
        }
    main = versions[MAIN_VERSION]
    return {
        "status": "ok", "main_version": MAIN_VERSION,
        "verdict": verdict(want["mean_annualized"], main["d_t"]["quality_minus_multifactor"]["d_t"],
                           main["drop_from_frozen"]),
        "comparison_start": str(t0.date()), "reproduction": reproduction, "versions": versions,
        # Does the pool alone, with no quality ranking, beat the whole universe?
        "pool_vs_everyone": {k: lb.compare(b.returns, everyone.returns, t0, n_draws=n_draws)
                             for k, b in pool_books.items()},
        "labelled_members": {k: sum(1 for m in u["members"] if lab.get(m)) for k, lab in
                             (("labels", labels), ("full", full_labels))},
        "members_ever": len(u["members"]),
    }


def _sha(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="lab_l3_label_check", description="L3's sector-label check (exploratory).")
    p.add_argument("--bars", type=Path, required=True, help="the frozen read's cached bars")
    p.add_argument("--facts", type=Path, required=True, help="the frozen read's cached EDGAR ratios")
    p.add_argument("--candidates", type=Path, required=True)
    p.add_argument("--frozen", type=Path, required=True)
    p.add_argument("--db", type=Path, default=None)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    if args.out.resolve().parent == args.frozen.resolve().parent:
        print("--out may not sit beside the frozen reads", file=sys.stderr)
        return 1
    db_path = Path(args.db or lb.default_db_path())
    # Checked before the long part, so a bad path neither loses the result nor replaces an input.
    if args.out.exists() or not args.out.resolve().parent.is_dir():
        print("--out must be a new file in an existing folder", file=sys.stderr)
        return 1
    frozen = json.loads(args.frozen.read_text(encoding="utf-8"))
    data = pd.read_pickle(args.bars)["data"]  # nosec B301 - this repo's own cache file
    edgar = pd.read_pickle(args.facts)["facts"]  # nosec B301 - this repo's own cache file
    exclusions, ex_sha = lb.read_exclusions(lb.DEFAULT_EXCLUDE_FILE)
    symbols = sorted((set(lb.read_candidates_file(args.candidates)) - exclusions) | {lb.CALENDAR_SYMBOL})
    conn = lb.connect_readonly(db_path)
    try:
        fundamentals = lb.read_fundamentals(conn, symbols)
    finally:
        conn.close()
    from execution.cost_model import TieredCostModel

    u = lb.l3_universe(data, exclusions, ex_sha)
    logger.info("universe built: %d names", len(u["members"]))
    result = run_check(data, u, edgar, fundamentals, lb.default_sector_map(), lb.l2_sector_map(), frozen,
                       TieredCostModel())
    result["inputs_sha256"] = {k: _sha(getattr(args, k)) for k in ("bars", "facts", "candidates", "frozen")}
    args.out.write_text(json.dumps(lb._jsonable(result), indent=1, allow_nan=False), encoding="utf-8")
    print(json.dumps({"status": result["status"], "reproduction": result["reproduction"], "out": str(args.out)}))
    return 0 if result["status"] == "ok" else 1


if __name__ == "__main__":
    from scripts._bootstrap import bootstrap

    bootstrap()
    sys.exit(main())
