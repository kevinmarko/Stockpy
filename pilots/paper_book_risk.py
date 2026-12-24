"""What the paper book is really betting on (``GET /pilots/paper-broker/risk``).

Descriptive only: nothing here blocks, sizes or places an order, and nothing
that does reads it. It covers the ``main_pipeline`` positions of the MAIN paper
account (the sleeves, lab and agent ledgers are separate experiments):

* sector shares of the invested money;
* sensitivities ("betas") to stocks (SPY), Treasury prices (IEF) and credit
  (HYG minus IEF), fitted together on TODAY's weights over the last
  :data:`WINDOW` finished sessions. That is what this book would have done, not
  what the account earned;
* how many independent bets the book holds (the squared diversification ratio,
  Choueifaty & Coignard 2008) and which holdings move as a group;
* how many recent entries a working ``MAX_CORRELATION`` limit would have
  stopped. The limit exists in ``execution/risk_gate.py`` but the paper pipeline
  gives it no return history, so it passes every order today.

Every unmeasurable figure is ``None`` with a reason, never 0 (CONSTRAINT #4),
and no function here raises (CONSTRAINT #6). Bars of held names are the stored
ones (no network); only the two bond ETFs go through ``get_bars``, which stores
them, so a session costs at most one small top-up each.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from pilots.paper_portfolio import _as_utc, _base_symbol, _err, _iso, _now, _pct, _position_rows

logger = logging.getLogger(__name__)

__all__ = ["compute_book_risk", "book_risk_fallback"]

#: Finished sessions of daily returns behind every figure (about six months).
WINDOW = 120
#: Fewer than this many usable sessions and a figure is unavailable.
MIN_SESSIONS = 60
#: A name must have this share of the window's sessions to join the fits.
MIN_NAME_COVERAGE = 0.9
#: Below this share of the book's value covered, book-level figures are unavailable.
MIN_VALUE_COVERAGE = 0.8
#: Entries this many calendar days back are put to the correlation limit.
ENTRY_LOOKBACK_DAYS = 60
#: The limit's own minimum overlap (``PreTradeRiskGate.max_correlation_check``).
MIN_PAIR_OBS = 20
#: |t| at or above this is a sensitivity the data can tell from zero.
CLEAR_T = 2.0
_DEGENERATE = 1e-12
_ALL_ROWS = 100_000
_SNAPSHOT = "state_snapshot.json"
UNKNOWN = "Unknown"

FACTORS = (
    ("stocks", "Stock market (SPY)"),
    ("rates", "Treasury prices (IEF)"),
    ("credit", "Credit (HYG minus IEF)"),
)

#: ``(symbol, may_fetch) -> closes indexed by date`` (empty when there are none).
ClosesFn = Callable[[str, bool], Any]


def _default_closes(symbol: str, may_fetch: bool) -> Any:
    import pandas as pd

    from data.historical_store import HistoricalStore

    days = int(WINDOW * 1.6) + ENTRY_LOOKBACK_DAYS + 30
    bars = (HistoricalStore().get_bars(symbol, lookback_days=days) if may_fetch
            else HistoricalStore(readonly=True).read_stored_bars(symbol, lookback_days=days))
    if bars is None or bars.empty or "Close" not in bars.columns:
        return pd.Series(dtype=float)
    return bars["Close"]


def _returns(symbols: List[str], closes: ClosesFn, today: Any, *, may_fetch: bool = False) -> Any:
    """Daily returns of finished sessions (before the ET date ``today``), one
    column per symbol that has bars. A gap stays a gap: never filled."""
    import pandas as pd

    cols: Dict[str, Any] = {}
    for sym in symbols:
        try:
            s = closes(sym, may_fetch)
            if s is None or len(s) == 0:
                continue
            idx = pd.DatetimeIndex(s.index)
            if idx.tz is not None:
                idx = idx.tz_localize(None)
            s = pd.Series(pd.to_numeric(pd.Series(list(s)), errors="coerce").to_numpy(), index=idx.normalize())
            s = s[~s.index.duplicated(keep="last")].sort_index()
            s = s.where(s > 0)
            s = s[s.index < pd.Timestamp(today)]
            if len(s):
                cols[sym] = s
        except Exception as exc:  # noqa: BLE001 -- one symbol never stops the panel
            logger.debug("paper book risk: bars of %s unreadable: %s", sym, exc)
    if not cols:
        return pd.DataFrame()
    return pd.DataFrame(cols).sort_index().pct_change(fill_method=None)


def _sectors(symbols: List[str], store: Any) -> Dict[str, str]:
    """Sector per symbol: the latest state snapshot, then the stored fundamentals."""
    out: Dict[str, str] = {}
    try:
        from execution.paper_entry_rules import UNKNOWN_SECTOR, row_sector
        from settings import settings

        data = json.loads((Path(settings.OUTPUT_DIR) / _SNAPSHOT).read_text(encoding="utf-8"))
        for row in (data.get("signals") if isinstance(data, dict) else None) or []:
            if isinstance(row, dict) and str(row.get("symbol", "")).upper() in symbols:
                sec = row_sector(row)
                if sec != UNKNOWN_SECTOR:
                    out[str(row["symbol"]).upper()] = sec
    except Exception as exc:  # noqa: BLE001 -- the fundamentals below may still know
        logger.debug("paper book risk: snapshot sectors unreadable: %s", exc)
    missing = [s for s in symbols if s not in out]
    if missing:
        try:
            from scripts.feature_freeze_status import _read_sectors

            out.update(_read_sectors(store.engine, missing))
        except Exception as exc:  # noqa: BLE001 -- shown as Unknown
            logger.debug("paper book risk: stored sectors unreadable: %s", exc)
    return out


def _sector_rows(values: Dict[str, float], gross: float, sectors: Dict[str, str]) -> List[Dict[str, Any]]:
    by: Dict[str, List[float]] = {}
    for sym, v in values.items():
        by.setdefault(sectors.get(sym) or UNKNOWN, []).append(v)
    rows = [{"sector": k, "positions": len(vs), "net_value": float(sum(vs)),
             "share": sum(abs(v) for v in vs) / gross} for k, vs in by.items()]
    return sorted(rows, key=lambda r: (r["sector"] == UNKNOWN, -r["share"], r["sector"]))


def _sensitivities(book: Any, bench: Any, gross: float) -> Tuple[List[Dict[str, Any]], Optional[float], int]:
    """One joint least-squares fit of the book's daily return on the factors
    that have data. ``(rows, r_squared, sessions)``."""
    import numpy as np
    import pandas as pd

    factors: Dict[str, Any] = {}
    why = {"stocks": "no SPY bars", "rates": "no IEF bars", "credit": "no HYG or IEF bars"}
    if "SPY" in bench.columns:
        factors["stocks"] = bench["SPY"]
    if "IEF" in bench.columns:
        factors["rates"] = bench["IEF"]
        if "HYG" in bench.columns:
            factors["credit"] = bench["HYG"] - bench["IEF"]
    enough = {k: v for k, v in factors.items() if int(v.reindex(book.index).count()) >= MIN_SESSIONS}
    why.update({k: f"fewer than {MIN_SESSIONS} sessions of bars" for k in factors if k not in enough})
    fit: Dict[str, Tuple[float, float]] = {}
    r2: Optional[float] = None
    n = 0
    if "stocks" not in enough:
        # Without the market in the fit, rates and credit would absorb its effect.
        why.update({k: f"needs the stock market in the fit ({why['stocks']})" for k in enough})
    else:
        frame = pd.DataFrame({"book": book, **enough}).dropna()
        n = len(frame)
        names = list(enough)
        if n < MIN_SESSIONS:
            why.update({k: f"only {n} sessions shared with the book" for k in names})
        else:
            y = frame["book"].to_numpy()
            x = np.column_stack([np.ones(n), frame[names].to_numpy()])
            coef, _, rank, _ = np.linalg.lstsq(x, y, rcond=None)
            total = float(((y - y.mean()) ** 2).sum())
            if rank < x.shape[1] or total < _DEGENERATE:
                why.update({k: "the returns do not vary enough to fit" for k in names})
            else:
                resid = y - x @ coef
                sse = float(resid @ resid)
                se = np.sqrt(np.diag(np.linalg.inv(x.T @ x)) * sse / (n - x.shape[1]))
                r2 = 1.0 - sse / total
                fit = {k: (float(coef[i + 1]), float(se[i + 1])) for i, k in enumerate(names)}
    rows = []
    for key, label in FACTORS:
        beta, se_k = fit.get(key, (None, None))
        rows.append({
            "key": key, "label": label, "beta": beta, "std_error": se_k,
            # Dollars the book moves when the factor falls 1%.
            "usd_per_1pct_fall": (-0.01 * beta * gross) if beta is not None else None,
            "clear": (abs(beta) >= CLEAR_T * se_k) if beta is not None and se_k is not None else None,
            "reason": None if beta is not None else why[key],
        })
    return rows, r2, n


def _independent_bets(weights: Any, rets: Any) -> Optional[float]:
    """Squared diversification ratio: 1 when every holding moves as one, the
    number of holdings when they are equal-risk and unrelated."""
    import numpy as np

    cov = np.atleast_2d(np.cov(rets.to_numpy(), rowvar=False))
    w = weights.to_numpy()
    var = float(w @ cov @ w)
    if var < _DEGENERATE:
        return None
    return float((np.abs(w) @ np.sqrt(np.diag(cov))) ** 2 / var)


def _groups(rets: Any, values: Dict[str, float]) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    from pilots.attribution import portfolio_correlation_clusters

    res = portfolio_correlation_clusters(rets, {s: abs(v) for s, v in values.items()}, min_obs=MIN_SESSIONS)
    groups = [{"symbols": c["symbols"], "share": c["weight_pct"], "avg_correlation": c["avg_intra_corr"]}
              for c in res["clusters"] if not c["insufficient_history"] and c["n_symbols"] >= 2]
    return groups, res["reason"]


def _correlation_limit(opened: List[Dict[str, Any]], closed: Optional[List[Dict[str, Any]]],
                       closes: ClosesFn, now: datetime, today: Any) -> Dict[str, Any]:
    """Each main_pipeline entry of the last :data:`ENTRY_LOOKBACK_DAYS` days put
    to the limit as it stood then: the holdings of that moment, returns of the
    sessions before that day. Entries are judged one by one, so an entry that
    would have been stopped still counts as held for the next one."""
    from settings import settings
    from shared.market_hours import et_session_date

    limit = float(settings.MAX_CORRELATION)
    out: Dict[str, Any] = {"limit": limit, "lookback_days": ENTRY_LOOKBACK_DAYS, "entries": None,
                           "checked": None, "would_block": None, "examples": [], "active": False, "reason": None}
    if closed is None:
        out["reason"] = "closed trades unreadable"
        return out
    spans: Dict[Tuple[str, datetime], Optional[datetime]] = {}
    for r in closed:
        ent, ex = _as_utc(r.get("entry_ts")), _as_utc(r.get("exit_ts"))
        if r.get("strategy_id") != "main_pipeline" or ent is None or ex is None:
            continue
        key = (str(r["symbol"]).upper(), ent)      # partial closes share one entry: keep the last exit
        spans[key] = max(ex, spans.get(key) or ex)
    unknown = 0
    for r in opened:
        ent = _as_utc(r.get("entry_ts"))
        if ent is None:
            unknown += 1
        elif r["side"] == "long":
            spans[(r["symbol"], ent)] = None       # still open, whatever part of it was closed
    since = now - timedelta(days=ENTRY_LOOKBACK_DAYS)
    entries = sorted((k for k in spans if k[1] >= since), key=lambda k: (k[1], k[0]))
    relevant = sorted({s for (s, _), ex in spans.items() if ex is None or ex >= since} | {s for s, _ in entries})
    rets = _returns(relevant, closes, today)
    checked = blocked = 0
    examples: List[Dict[str, Any]] = []
    import pandas as pd

    for sym, ent in entries:
        others = sorted({s for (s, e), ex in spans.items()
                         if s != sym and (e, s) < (ent, sym) and (ex is None or ex > ent)})
        if sym not in rets.columns:
            continue
        past = rets[rets.index < pd.Timestamp(et_session_date(ent))].tail(WINDOW)
        have = [s for s in others if s in past.columns]
        if others and not have:
            continue
        corr = past[have].corrwith(past[sym]) if have else pd.Series(dtype=float)
        shared = past[have].notna().mul(past[sym].notna(), axis=0).sum() if have else pd.Series(dtype=float)
        corr = corr[(shared >= MIN_PAIR_OBS)].dropna()
        if others and corr.empty:
            continue
        checked += 1
        hits = corr[corr.abs() > limit]
        if len(hits):
            blocked += 1
            other = str(hits.abs().idxmax())
            examples.append({"symbol": sym, "held": other, "correlation": float(hits[other]),
                             "entry_ts": _iso(ent)})
    out.update(entries=len(entries), checked=checked, would_block=blocked if checked else None,
               examples=examples[::-1][:5])
    if entries and not checked:
        out["reason"] = "no return history for these entries"
    elif not entries:
        out["reason"] = f"no entries in the last {ENTRY_LOOKBACK_DAYS} days"
    if unknown:
        note = f"{unknown} open position(s) have no entry time and are not counted"
        out["reason"] = f"{out['reason']}; {note}" if out["reason"] else note
    return out


def _empty(error: Optional[str], now: datetime) -> Dict[str, Any]:
    return {
        "generated_at": _iso(now), "error": error, "positions": 0, "unpriced_positions": 0,
        "gross_value": None, "pct_of_equity": None, "sectors": [], "sensitivities": [], "r_squared": None,
        "sessions": None, "window_sessions": WINDOW, "covered_share": None, "independent_bets": None,
        "groups": [], "reason": error, "correlation_limit": None,
    }


def book_risk_fallback(exc: BaseException) -> Dict[str, Any]:
    """The honest empty shape for an endpoint-level failure."""
    return _empty(f"paper book risk unavailable: {_err(exc)}", _now())


def compute_book_risk(*, store: Any = None, now: Optional[datetime] = None,
                      closes: Optional[ClosesFn] = None) -> Dict[str, Any]:
    """``PaperBookRiskResponse``. Never raises."""
    now = now or _now()
    closes = closes or _default_closes
    try:
        if store is None:
            from data.paper_account_store import PaperAccountStore

            store = PaperAccountStore(readonly=True, shared_engine=True)
        rows, equity, _, _ = _position_rows(store, now)
        rows = [r for r in rows if r["owner_kind"] == "main_pipeline" and _base_symbol(r["symbol"]) == r["symbol"]]
    except Exception as exc:  # noqa: BLE001
        logger.warning("paper book risk: positions unreadable: %s", exc)
        return _empty(f"paper positions unreadable: {_err(exc)}", now)
    try:
        from shared.market_hours import et_session_date

        today = et_session_date(now)
        out = _empty(None, now)
        values: Dict[str, float] = {}
        for r in rows:
            if r["market_value"] is not None:
                values[r["symbol"]] = values.get(r["symbol"], 0.0) + r["market_value"]
        out.update(positions=len(rows), unpriced_positions=sum(1 for r in rows if r["market_value"] is None))

        try:
            closed = store.get_full_closed_trades(limit=_ALL_ROWS)
        except Exception as exc:  # noqa: BLE001 -- only the limit's count needs them
            logger.warning("paper book risk: closed trades unreadable: %s", exc)
            closed = None
        try:
            out["correlation_limit"] = _correlation_limit(rows, closed, closes, now, today)
        except Exception as exc:  # noqa: BLE001
            logger.warning("paper book risk: correlation limit failed: %s", exc)

        gross = sum(abs(v) for v in values.values())
        if gross <= _DEGENERATE:
            out["reason"] = "no priced main_pipeline position" if rows else "no open main_pipeline position"
            return out
        out.update(gross_value=gross, pct_of_equity=_pct(gross, equity),
                   sectors=_sector_rows(values, gross, _sectors(list(values), store)))

        rets = _returns(sorted(values), closes, today).tail(WINDOW)
        need = max(MIN_SESSIONS, int(MIN_NAME_COVERAGE * len(rets)))
        names = [s for s in rets.columns if int(rets[s].count()) >= need]
        rets = rets[names].dropna() if names else rets.iloc[0:0]
        covered = sum(abs(values[s]) for s in names) / gross
        out.update(covered_share=covered, sessions=len(rets))
        if covered < MIN_VALUE_COVERAGE or len(rets) < MIN_SESSIONS:
            out["reason"] = (f"only {covered:.0%} of the invested money has {MIN_SESSIONS}+ sessions of stored prices"
                             if covered < MIN_VALUE_COVERAGE else f"only {len(rets)} shared sessions of prices")
            return out
        import pandas as pd

        weights = pd.Series({s: values[s] for s in names}) / sum(abs(values[s]) for s in names)
        book = (rets * weights).sum(axis=1)
        bench = _returns(["SPY"], closes, today).join(
            _returns(["IEF", "HYG"], closes, today, may_fetch=True), how="outer")
        sens, r2, n = _sensitivities(book, bench, gross)
        groups, group_reason = _groups(rets, {s: values[s] for s in names})
        out.update(sensitivities=sens, r_squared=r2, sessions=n or len(rets),
                   independent_bets=_independent_bets(weights, rets), groups=groups,
                   reason=group_reason if len(names) > 1 else None)
        return out
    except Exception as exc:  # noqa: BLE001
        logger.warning("paper book risk: summary failed: %s", exc)
        return _empty(f"paper book risk failed: {_err(exc)}", now)
