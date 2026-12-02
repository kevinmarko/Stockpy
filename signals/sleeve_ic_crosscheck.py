"""signals/sleeve_ic_crosscheck.py -- module paper sleeves vs the live IC panel, same window.

Read-only weekly cross-check (backlog F6, ``.claude/improvement_backlog_2026_11.md``).
Two independent measurements say how good each signal module is:

* **Sleeve return** -- ``ModuleSleeveStep`` (``execution/module_sleeves.py``) paper-trades
  each module's top-``MODULE_SLEEVE_TOP_K`` names by raw score as sleeve
  ``module/<name>``. Here: mean ``realized_pnl_pct`` (expectancy) of the sleeve's trades
  CLOSED in the window, and its excess over the random control ``module/control_random``.
* **Panel IC** -- the dynamic weights' own
  :func:`signals.dynamic_weights.module_ic_stats` (daily cross-sectional Spearman of the
  raw score in ``signal_module_scores_daily`` with the forward
  ``DYNAMIC_SIGNAL_WEIGHTS_IC_HORIZON_DAYS`` close-to-close return from ``price_bars``),
  restricted to panel dates in the same window whose horizon has matured by its end.

If the two disagree strongly, one of them is measuring something else -- e.g. a sleeve
contaminated by fills/marks (the A2 class) or a panel that no longer reflects the score
the pipeline trades -- and the dynamic weights, which read both, deserve a look.

Output per module: ``n`` of each side, both values, and ``flags``:

* ``ic_positive_sleeve_losing`` -- mean IC >= ``IC_FLAG`` but sleeve expectancy < 0;
* ``ic_negative_sleeve_winning`` -- mean IC <= -``IC_FLAG`` but sleeve expectancy > 0;
* ``rank_gap`` -- among the comparable modules, the module's percentile rank by IC and by
  sleeve expectancy differ by >= ``RANK_GAP_FLAG`` (needs ``MIN_MODULES_FOR_RANK``).

Across modules: the Spearman rank correlation of mean IC vs sleeve expectancy
(``rank_correlation``; None with a reason below ``MIN_MODULES_FOR_RANK`` comparable modules
or with no dispersion). Ranking by excess-vs-control gives the same order (it subtracts one
constant), so it is not computed twice.

Honesty (CONSTRAINT #4): a sleeve with fewer than ``MIN_SLEEVE_N`` measurable closes in the
window, or an IC with fewer than ``MIN_IC_DAYS`` defined days, is ``None`` with a reason and
never enters the correlation or a flag. Read-only: nothing here writes, and nothing changes
weights or sleeve trading. Never raises from :func:`collect_crosscheck` (CONSTRAINT #6).

Scope limits: the sleeve holds only the top-K names, while the IC ranks the whole
cross-section, so a module can have a real IC and a flat top-K; a short window gives a small
``n_eff`` (days / horizon), so read the flags as prompts to investigate, not verdicts.
"""
from __future__ import annotations

import logging
import math
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)

__all__ = [
    "build_crosscheck",
    "collect_crosscheck",
    "spearman",
    "MIN_SLEEVE_N",
    "MIN_IC_DAYS",
    "IC_FLAG",
    "RANK_GAP_FLAG",
    "MIN_MODULES_FOR_RANK",
    "DEFAULT_WEEKS",
]

MODULE_SLEEVE_PREFIX = "module/"
CONTROL_STRATEGY_ID = "module/control_random"

try:  # the paper-outcomes stats minimum, so both reports agree on "enough closes"
    from pilots.paper_outcomes import MIN_N as _PAPER_MIN_N

    MIN_SLEEVE_N: int = int(_PAPER_MIN_N["stats"])
except Exception:  # noqa: BLE001 -- the documented value of that constant
    MIN_SLEEVE_N = 5
#: Defined daily ICs needed in the window before a mean IC is reported.
MIN_IC_DAYS = 5
#: |mean IC| at or above which a sign disagreement with the sleeve is flagged.
IC_FLAG = 0.03
#: Percentile-rank gap (0..1) at or above which a ranking disagreement is flagged.
RANK_GAP_FLAG = 0.5
#: Comparable modules needed for the rank correlation and the rank-gap flag.
MIN_MODULES_FOR_RANK = 4
#: Default window (weeks).
DEFAULT_WEEKS = 4
_DEGENERATE = 1e-12


def _fin(v: Any) -> Optional[float]:
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _utc(v: Any) -> Optional[datetime]:
    if v is None:
        return None
    try:
        if hasattr(v, "to_pydatetime"):
            v = v.to_pydatetime()
        dt = v if isinstance(v, datetime) else datetime.fromisoformat(str(v))
    except (TypeError, ValueError):
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _average_ranks(xs: List[float]) -> List[float]:
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    ranks = [0.0] * len(xs)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2.0 + 1.0
        i = j + 1
    return ranks


def spearman(x: List[float], y: List[float]) -> Optional[float]:
    """Spearman rank correlation (Pearson of average ranks); None when n < 2 or a
    series has no dispersion."""
    if len(x) != len(y) or len(x) < 2:
        return None
    rx, ry = _average_ranks(x), _average_ranks(y)
    n = len(rx)
    mx, my = sum(rx) / n, sum(ry) / n
    vx = sum((a - mx) ** 2 for a in rx)
    vy = sum((b - my) ** 2 for b in ry)
    if vx < _DEGENERATE or vy < _DEGENERATE:
        return None
    return sum((a - mx) * (b - my) for a, b in zip(rx, ry)) / math.sqrt(vx * vy)


def _percentile_ranks(xs: List[float]) -> List[float]:
    """Average ranks mapped to 0..1 (lowest 0, highest 1); needs len >= 2."""
    r = _average_ranks(xs)
    n = len(xs)
    return [(v - 1.0) / (n - 1.0) for v in r]


def _sleeve_stats(rows: List[Mapping[str, Any]], min_n: int) -> Dict[str, Any]:
    pcts = [p for p in (_fin(r.get("realized_pnl_pct")) for r in rows) if p is not None]
    out: Dict[str, Any] = {"n_closed": len(rows), "n_measured": len(pcts),
                           "expectancy_pct": None, "win_rate": None, "reason": None}
    if len(pcts) < min_n:
        out["reason"] = f"unavailable: {len(pcts)} measurable closes in the window (< {min_n})"
        return out
    out["expectancy_pct"] = sum(pcts) / len(pcts)
    out["win_rate"] = sum(1 for p in pcts if p > 0) / len(pcts)
    return out


def build_crosscheck(
    sleeve_trades: Iterable[Mapping[str, Any]],
    ic_stats: Mapping[str, Mapping[str, Any]],
    *,
    window_start: datetime,
    window_end: datetime,
    horizon_days: Optional[int] = None,
    min_sleeve_n: int = MIN_SLEEVE_N,
    min_ic_days: int = MIN_IC_DAYS,
    ic_flag: float = IC_FLAG,
    rank_gap_flag: float = RANK_GAP_FLAG,
    min_modules_for_rank: int = MIN_MODULES_FOR_RANK,
) -> Dict[str, Any]:
    """Pure cross-check (see the module docstring).

    ``sleeve_trades``: paper closed-trade rows ``{strategy_id, realized_pnl_pct, exit_ts}``;
    only ``module/*`` rows whose exit is inside ``[window_start, window_end]`` count.
    ``ic_stats``: :func:`signals.dynamic_weights.module_ic_stats` output for the window.
    """
    start, end = _utc(window_start), _utc(window_end)
    by_sid: Dict[str, List[Mapping[str, Any]]] = {}
    for r in sleeve_trades:
        sid = str(r.get("strategy_id") or "")
        if not sid.startswith(MODULE_SLEEVE_PREFIX):
            continue
        t = _utc(r.get("exit_ts"))
        if t is None or (start is not None and t < start) or (end is not None and t > end):
            continue
        by_sid.setdefault(sid, []).append(r)

    control = _sleeve_stats(by_sid.get(CONTROL_STRATEGY_ID, []), min_sleeve_n)
    sleeve_modules = {s[len(MODULE_SLEEVE_PREFIX):] for s in by_sid if s != CONTROL_STRATEGY_ID}
    modules = sorted(sleeve_modules | {str(m) for m in ic_stats})

    rows: List[Dict[str, Any]] = []
    for m in modules:
        sl = _sleeve_stats(by_sid.get(MODULE_SLEEVE_PREFIX + m, []), min_sleeve_n)
        excess = None
        if sl["expectancy_pct"] is not None and control["expectancy_pct"] is not None:
            excess = sl["expectancy_pct"] - control["expectancy_pct"]
        rec = dict(ic_stats.get(m) or {})
        n_days = rec.get("n_days")
        mean_ic = _fin(rec.get("mean_ic"))
        ic_reason = None
        if not rec:
            ic_reason = "unavailable: no IC panel rows for this module in the window"
            mean_ic = None
        elif mean_ic is None or not isinstance(n_days, int) or n_days < min_ic_days:
            ic_reason = (f"unavailable: IC status {rec.get('status')!r}, {n_days or 0} defined "
                         f"days in the window (< {min_ic_days})")
            mean_ic = None
        rows.append({
            "module": m,
            "sleeve_strategy_id": MODULE_SLEEVE_PREFIX + m,
            "sleeve_n_closed": sl["n_closed"],
            "sleeve_n_measured": sl["n_measured"],
            "sleeve_expectancy_pct": sl["expectancy_pct"],
            "sleeve_win_rate": sl["win_rate"],
            "sleeve_excess_vs_control_pct": excess,
            "sleeve_reason": sl["reason"],
            "ic_mean": mean_ic,
            "ic_n_days": n_days,
            "ic_n_eff": _fin(rec.get("n_eff")),
            "ic_t_nw": _fin(rec.get("t_nw")),
            "ic_status": rec.get("status") if rec else "unavailable",
            "ic_reason": ic_reason,
            "comparable": mean_ic is not None and sl["expectancy_pct"] is not None,
            "ic_pct_rank": None,
            "sleeve_pct_rank": None,
            "rank_gap": None,
            "flags": [],
        })

    comp = [r for r in rows if r["comparable"]]
    ics = [r["ic_mean"] for r in comp]
    rets = [r["sleeve_expectancy_pct"] for r in comp]
    rank_corr = None
    rank_reason = None
    if len(comp) < min_modules_for_rank:
        rank_reason = (f"unavailable: {len(comp)} module(s) with both a sleeve and an IC "
                       f"(< {min_modules_for_rank})")
    else:
        rank_corr = spearman(ics, rets)
        if rank_corr is None:
            rank_reason = "unavailable: no dispersion in IC or sleeve return across modules"
        pic, pret = _percentile_ranks(ics), _percentile_ranks(rets)
        for r, a, b in zip(comp, pic, pret):
            r["ic_pct_rank"], r["sleeve_pct_rank"] = a, b
            r["rank_gap"] = abs(a - b)
            if r["rank_gap"] >= rank_gap_flag:
                r["flags"].append("rank_gap")
    for r in comp:
        if r["ic_mean"] >= ic_flag and r["sleeve_expectancy_pct"] < 0:
            r["flags"].insert(0, "ic_positive_sleeve_losing")
        elif r["ic_mean"] <= -ic_flag and r["sleeve_expectancy_pct"] > 0:
            r["flags"].insert(0, "ic_negative_sleeve_winning")

    return {
        "window_start": None if start is None else start.isoformat(),
        "window_end": None if end is None else end.isoformat(),
        "ic_horizon_days": horizon_days,
        "thresholds": {"min_sleeve_n": min_sleeve_n, "min_ic_days": min_ic_days, "ic_flag": ic_flag,
                       "rank_gap_flag": rank_gap_flag, "min_modules_for_rank": min_modules_for_rank},
        "control": {"strategy_id": CONTROL_STRATEGY_ID, **control},
        "n_modules": len(rows),
        "n_comparable": len(comp),
        "rank_correlation": rank_corr,
        "rank_correlation_reason": rank_reason,
        "flagged": [r["module"] for r in rows if r["flags"]],
        "modules": rows,
    }


# ---------------------------------------------------------------------------
# loaders (read-only) and the one entry point
# ---------------------------------------------------------------------------
def _naive(dt: datetime) -> str:
    """The paper ledger stores naive UTC ``YYYY-MM-DD HH:MM:SS[.ffffff]`` strings."""
    return dt.astimezone(timezone.utc).replace(tzinfo=None).isoformat(sep=" ")


def _read_sleeve_trades(engine: Any, start: datetime, end: datetime) -> List[Dict[str, Any]]:
    from sqlalchemy import inspect, text

    if not inspect(engine).has_table("paper_closed_trades"):
        return []
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(
            "SELECT strategy_id, symbol, realized_pnl_pct, exit_ts FROM paper_closed_trades "
            "WHERE strategy_id LIKE 'module/%' AND exit_ts >= :a AND exit_ts <= :b"),
            {"a": _naive(start), "b": _naive(end)})]


def _read_sleeve_trades_pooled(engine: Any, start: datetime, end: datetime,
                               db_url: Optional[str]) -> List[Dict[str, Any]]:
    """:func:`_read_sleeve_trades` on the main ledger plus, for the default
    database, the paper-sleeves ledger (module sleeves trade there from the
    switch; ``execution/paper_sleeves_ledger.py``). Raises when the switch is
    in effect and the sleeves ledger cannot be read (no undercount)."""
    rows = _read_sleeve_trades(engine, start, end)
    from execution.paper_sleeves_ledger import is_main_database

    if not is_main_database(db_url):
        return rows
    from db_config import create_readonly_db_engine
    from execution.paper_sleeves_ledger import sleeves_reader_url

    url = sleeves_reader_url()
    if url is None:
        return rows
    s_engine = create_readonly_db_engine(url)
    try:
        return rows + _read_sleeve_trades(s_engine, start, end)
    finally:
        s_engine.dispose()


def _read_closes(engine: Any, symbols: List[str], start: date, end: date):
    """Wide ``price_bars.close`` frame (index = session date, columns = symbols)."""
    import pandas as pd
    from sqlalchemy import inspect, text

    if not symbols or not inspect(engine).has_table("price_bars"):
        return pd.DataFrame()
    rows: List[Tuple[str, str, Any]] = []
    with engine.connect() as conn:
        for i in range(0, len(symbols), 400):
            chunk = symbols[i:i + 400]
            names = ", ".join(f":s{j}" for j in range(len(chunk)))
            params: Dict[str, Any] = {f"s{j}": s for j, s in enumerate(chunk)}
            params.update(a=start.isoformat(), b=end.isoformat())
            rows.extend(tuple(r) for r in conn.execute(text(
                f"SELECT symbol, substr(date, 1, 10), close FROM price_bars WHERE symbol IN ({names}) "
                "AND substr(date, 1, 10) >= :a AND substr(date, 1, 10) <= :b AND close IS NOT NULL"),
                params))
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows, columns=["symbol", "date", "close"])
    df["date"] = pd.to_datetime(df["date"])
    return df.pivot_table(index="date", columns="symbol", values="close", aggfunc="last").sort_index()


def collect_crosscheck(
    *,
    weeks: int = DEFAULT_WEEKS,
    end: Optional[datetime] = None,
    db_url: Optional[str] = None,
    sleeve_loader=None,
    panel_loader=None,
    closes_loader=None,
) -> Dict[str, Any]:
    """Read the paper ledger, the score panel and ``price_bars`` (read-only) and return
    :func:`build_crosscheck` for the trailing ``weeks``. Loaders are injectable for tests.
    Never raises: a failure returns ``{"error": ...}`` with the window."""
    end_dt = _utc(end) or datetime.now(timezone.utc)
    start_dt = end_dt - timedelta(weeks=max(1, int(weeks)))
    base = {"window_start": start_dt.isoformat(), "window_end": end_dt.isoformat()}
    engine = None
    try:
        from settings import settings
        from signals.dynamic_weights import _default_panel_loader, module_ic_stats

        horizon = int(settings.DYNAMIC_SIGNAL_WEIGHTS_IC_HORIZON_DAYS)
        if sleeve_loader is None or closes_loader is None:
            from db_config import create_readonly_db_engine

            engine = create_readonly_db_engine(db_url)
        trades = (sleeve_loader or (lambda a, b: _read_sleeve_trades_pooled(engine, a, b, db_url)))(
            start_dt, end_dt)
        panel = (panel_loader or _default_panel_loader)(start_dt.date(), end_dt.date(), [])
        symbols = sorted({str(s).upper() for s in panel["symbol"].dropna()}) if len(panel) else []
        closes = (closes_loader or (lambda s, a, b: _read_closes(engine, s, a, b)))(
            symbols, start_dt.date(), end_dt.date())
        modules = sorted({str(m) for m in panel["module"].dropna()}) if len(panel) else []
        ic = module_ic_stats(panel, closes, horizon=horizon, window=100_000,
                             as_of=end_dt.date(), modules=modules) if modules else {}
        out = build_crosscheck(trades, ic, window_start=start_dt, window_end=end_dt,
                               horizon_days=horizon)
        out["weeks"] = int(weeks)
        return out
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.warning("sleeve/IC cross-check unavailable: %s", exc)
        return {**base, "weeks": int(weeks), "error": f"{type(exc).__name__}: {exc}"[:300]}
    finally:
        if engine is not None:
            engine.dispose()


def _pct(v: Optional[float]) -> str:
    return "-" if v is None else f"{v * 100:+.2f}%"


def _num(v: Optional[float], nd: int = 3) -> str:
    return "-" if v is None else f"{v:+.{nd}f}"


def render(out: Mapping[str, Any]) -> List[str]:
    """Plain-text table lines (shared by the CLI and ``scripts/paper_outcome_report.py``)."""
    lines = [f"SLEEVE vs IC CROSS-CHECK  {str(out.get('window_start'))[:10]} .. "
             f"{str(out.get('window_end'))[:10]}  (IC horizon {out.get('ic_horizon_days', '-')}d)"]
    if out.get("error"):
        return lines + [f"  unavailable: {out['error']}"]
    rc = out.get("rank_correlation")
    lines.append(f"  rank correlation (IC vs sleeve expectancy, {out['n_comparable']} modules): "
                 + (f"{rc:+.2f}" if rc is not None else str(out.get("rank_correlation_reason"))))
    c = out["control"]
    lines.append(f"  control {c['strategy_id']}: n={c['n_measured']} expectancy {_pct(c['expectancy_pct'])}"
                 + (f" ({c['reason']})" if c.get("reason") else ""))
    hdr = ["module", "sl_n", "sl_expect", "excess", "ic_days", "mean_ic", "flags"]
    body = [[r["module"], str(r["sleeve_n_measured"]), _pct(r["sleeve_expectancy_pct"]),
             _pct(r["sleeve_excess_vs_control_pct"]), str(r["ic_n_days"] if r["ic_n_days"] is not None else "-"),
             _num(r["ic_mean"]), ",".join(r["flags"]) or "-"] for r in out["modules"]]
    if not body:
        return lines + ["  (no module sleeves or IC panel rows in the window)"]
    widths = [max(len(x[i]) for x in [hdr] + body) for i in range(len(hdr))]
    for row in [hdr, ["-" * w for w in widths]] + body:
        lines.append("  " + "  ".join(v.ljust(w) for v, w in zip(row, widths)))
    for r in out["modules"]:
        for k in ("sleeve_reason", "ic_reason"):
            if r.get(k):
                lines.append(f"  {r['module']} {k.split('_')[0]}: {r[k]}")
    return lines
