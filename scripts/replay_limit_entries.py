"""Replay main_pipeline's past BUY decisions: ATR-offset LIMIT entries vs market (read-only).

A GATING PRE-READ for the proposed limit-price study (draft "S7", review
verdict REDESIGN). It is not a registered study and never stands in for one
(``docs/experiments/README.md``). Measurement only: it places no order, reads
no setting that trades, and writes nothing to any database. Method, biases
and how to run it: ``docs/experiments/limit_entry_replay.md``.

The policy replayed, per signal (one past main_pipeline BUY decision at time
``t`` with decision-time price ``P0``):

* **control**: buy at market at ``P0`` and pay the cost model's market cost
  (half-spread + market-order slippage + fees);
* **limit arm k**: rest a buy limit at ``P0 - k x ATR0``. ``ATR0`` is ATR(14)
  from stored daily bars dated strictly before the ET decision date. The
  limit lives for the rest of the decision session plus the next
  ``--expiry-sessions`` sessions. A session fills when its daily ``Low <=
  limit``, at ``min(limit, Open)`` (a gap-down open fills at the open). A fill
  pays fees only. **Expiry:** if nothing filled, the arm buys at market at
  the CLOSE of the expiry (last) session, with the market cost: the
  pipeline re-deciding the BUY.

The decision session's own daily low is never fill evidence for a regular or
post-market decision: it may have printed before the order existed. The
store keeps no intraday bars (``price_bars`` is daily; checked at run time),
so the rest of the decision session is unobservable and is skipped (a bias
AGAINST the limit arms, disclosed). A pre-market decision's own regular
session starts after the decision, so its bar counts.

Primary metric: implementation shortfall per signal, in bps of ``P0``:
``(price_paid x (1 + cost_bps / 1e4) / P0 - 1) x 1e4`` (positive = cost).
Per arm: mean, median, a bootstrap CI clustered by ET ISO week of the
decision, fill rate, mean shortfall on fills and on expiries, the
decomposition ``mean = f x mean_filled + (1 - f) x mean_expired``, the paired
difference vs control (with CI), and forward 5/20-session returns of the
filled vs unfilled signals (adverse selection).

Usage: python scripts/replay_limit_entries.py [--since YYYY-MM-DD] [--k 0.25 0.75]
           [--grid 0.1 0.25 0.5 0.75 1.0] [--expiry-sessions 1]
           [--source auto|entry_decisions|paper_orders|entry_snapshots|candidates]
           [--sessions regular|all] [--offline | --no-offline] [--bootstrap 2000]
           [--seed 20261130] [--json] [--no-write]
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts._bootstrap import bootstrap  # noqa: E402

bootstrap()

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

logger = logging.getLogger(__name__)

_ET = ZoneInfo("America/New_York")
PIPELINE_STRATEGY_ID = "main_pipeline"
ATR_LENGTH = 14
DEFAULT_KS = (0.25, 0.75)
DEFAULT_GRID = (0.1, 0.25, 0.5, 0.75, 1.0)
DEFAULT_EXPIRY_SESSIONS = 1
DEFAULT_BOOTSTRAP = 2000
DEFAULT_SEED = 20261130
FWD_HORIZONS = (5, 20)
#: A regular-session decision price outside its own session's stored
#: [Low, High] by more than this fraction means the stored (adjusted) bars and
#: the raw decision price are on different scales (a split, a large dividend
#: adjustment): the signal is dropped as ``level_mismatch``, never rescaled.
LEVEL_TOLERANCE = 0.005
#: Calendar days of bars read before the earliest decision (ATR warm-up).
BARS_WARMUP_DAYS = 250

TAKEN_SOURCES = ("entry_decisions", "paper_orders", "entry_snapshots")
CANDIDATE_SOURCE = "candidates"
ALL_SOURCES = TAKEN_SOURCES + (CANDIDATE_SOURCE,)
OUT_SUBDIR = ("research", "limit_entry_replay")

CAVEATS = (
    "Gating pre-read, not a registered study: exploratory, never a verdict on a study.",
    "Daily bars only: a next-session fill cannot be ordered against other moves inside that session "
    "(the low may come before or after the high); a touch at exactly the limit counts as a fill "
    "(queue priority not modelled).",
    "The rest of the decision session is unobservable (no stored intraday bars): a regular or post "
    "decision can first fill in the next session. This biases fill rates DOWN for the limit arms.",
    "Stored price_bars are dividend-adjusted; P0 is a raw quote. An ex-dividend date after the "
    "decision scales the later bars down by the dividend yield, which makes limits look easier to fill "
    "and expiry closes look cheaper (a bias FOR the limit arms of up to the dividend yield). Splits "
    "and large offsets are caught by the level check and dropped.",
    "Expiry assumes the pipeline re-decides the BUY at the expiry session's close; the real pipeline "
    "might no longer show a BUY then.",
    "Survivorship: only symbols with stored bars can be replayed; a symbol whose bars stopped (delisted, "
    "dropped from the universe) is a reported gap, not a zero.",
    "Market cap for the cost tier is the latest stored fundamentals_history value dated before the "
    "decision; unknown caps use the paper broker's unknown-cap tier.",
)


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def _finite(v: Any) -> Optional[float]:
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _utc(ts: Any) -> Optional[datetime]:
    """A UTC-aware datetime (naive values are UTC, as every ledger stores them)."""
    if ts is None:
        return None
    try:
        t = pd.Timestamp(ts)
    except (TypeError, ValueError):
        return None
    if pd.isna(t):
        return None
    t = t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")
    return t.to_pydatetime()


def _et_date(ts: datetime) -> date:
    return ts.astimezone(_ET).date()


def _week_key(d: date) -> str:
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def _is_option_symbol(symbol: str) -> bool:
    try:
        from data.option_symbols import parse_option_symbol

        return parse_option_symbol(symbol) is not None
    except Exception:  # noqa: BLE001 -- unparseable reads as a plain equity symbol
        return False


def derive_session(ts: datetime) -> Optional[str]:
    """The paper session clock (``regular``/``pre``/``post``/None) for a past
    timestamp, offline (``shared.market_hours.paper_session`` with the
    no-network regular-session reading)."""
    from shared.market_hours import offline_us_market_open, paper_session

    try:
        return paper_session(ts, regular_open=offline_us_market_open(ts))
    except Exception as exc:  # noqa: BLE001
        logger.debug("session unknown for %s: %s", ts, exc)
        return None


def normalize_bars(df: Optional[pd.DataFrame]) -> pd.DataFrame:
    """Daily OHLC frame indexed by normalized tz-naive date, sorted, no duplicates."""
    cols = ["Open", "High", "Low", "Close"]
    if df is None or len(df) == 0:
        return pd.DataFrame(columns=cols)
    out = df.copy()
    idx = pd.to_datetime(out.index)
    if getattr(idx, "tz", None) is not None:
        idx = idx.tz_convert(_ET).tz_localize(None)
    out.index = idx.normalize()
    out = out[[c for c in cols if c in out.columns]].apply(pd.to_numeric, errors="coerce")
    return out[~out.index.duplicated(keep="last")].sort_index()


def _bar(bars: pd.DataFrame, d: date) -> Optional[pd.Series]:
    key = pd.Timestamp(d)
    if key not in bars.index:
        return None
    row = bars.loc[key]
    if any(_finite(row.get(c)) is None for c in ("Open", "High", "Low", "Close")):
        return None
    return row


# --------------------------------------------------------------------------
# pure replay core
# --------------------------------------------------------------------------

def atr_before(bars: pd.DataFrame, day: date, length: int = ATR_LENGTH) -> Optional[float]:
    """ATR(length) at the last session before ``day``, from bars dated
    strictly before it (``validation.paper_rules_replay.compute_atr``, the
    indicator library processing_engine uses). None when unmeasurable."""
    pre = bars[bars.index < pd.Timestamp(day)].dropna(subset=["High", "Low", "Close"])
    if len(pre) < length + 1:
        return None
    from validation.paper_rules_replay import compute_atr

    try:
        atr = compute_atr({"X": pre}, pd.DatetimeIndex(pre.index), ["X"], length=length)["X"]
    except Exception as exc:  # noqa: BLE001 -- unmeasurable is None, never a guess
        logger.debug("ATR failed: %s", exc)
        return None
    v = _finite(atr.iloc[-1]) if len(atr) else None
    return v if v is not None and v > 0 else None


def limit_price(p0: float, atr0: float, k: float) -> Optional[float]:
    """``P0 - k x ATR0``; None when it is not a positive finite price."""
    lim = _finite(p0 - k * atr0)
    return lim if lim is not None and lim > 0 else None


def fill_sessions(decision_day: date, session: str, expiry_sessions: int) -> Optional[List[date]]:
    """The ET session dates whose WHOLE daily bar is after the decision and
    inside the order's life: a ``pre`` decision's own session, then the next
    ``expiry_sessions`` sessions. None when the NYSE calendar is unknown."""
    from shared.market_hours import is_nyse_trading_day, nyse_session_after

    out: List[date] = []
    if session == "pre":
        own = is_nyse_trading_day(decision_day)
        if own is None:
            return None
        if own:
            out.append(decision_day)
    for n in range(1, int(expiry_sessions) + 1):
        d = nyse_session_after(decision_day, n)
        if d is None:
            return None
        out.append(d)
    return out


def simulate_limit(bars: pd.DataFrame, sessions: Sequence[date], limit: float) -> Dict[str, Any]:
    """Walk the fill sessions in order. First session with ``Low <= limit``
    fills at ``min(limit, Open)``; none: expiry at the last session's close.
    A missing bar inside the window is a gap (``status="gap"``), never a
    "no fill"."""
    for d in sessions:
        row = _bar(bars, d)
        if row is None:
            return {"status": "gap", "reason": f"missing_bar:{d.isoformat()}"}
        low, opn = float(row["Low"]), float(row["Open"])
        if low <= limit:
            gap = opn < limit
            return {"status": "filled", "session": d.isoformat(), "price": opn if gap else float(limit),
                    "fill_kind": "gap_open" if gap else "at_limit"}
    last = sessions[-1]
    return {"status": "expired", "session": last.isoformat(), "price": float(_bar(bars, last)["Close"]),
            "fill_kind": "expiry_market_close"}


def shortfall_bps(price: float, p0: float, cost_bps: float) -> float:
    """Implementation shortfall vs ``P0`` in bps, costs included (positive = paid more)."""
    return (price * (1.0 + cost_bps / 1e4) / p0 - 1.0) * 1e4


@dataclass
class CostContext:
    """Per-signal cost inputs: buy-side bps for each order style at ``price``."""
    model: Any
    market_cap: Optional[float]
    unknown_cap_tier: str

    def bps(self, price: float, *, style: str) -> float:
        """``market``: half-spread + slippage + fees; ``limit``: fees only
        (the limit is the traded price); ``limit_half_spread``: the
        sensitivity where a limit fill also pays the half-spread."""
        order_type = "market" if style == "market" else "limit"
        spread_paid = style == "limit"
        c = self.model.calculate_cost("buy", 1.0, float(price), order_type, market_cap=self.market_cap,
                                      spread_paid=spread_paid, unknown_cap_tier=self.unknown_cap_tier)
        return float(c["total_bps"])


@dataclass
class Signal:
    source: str
    ref: str
    symbol: str
    decided_at: datetime  # UTC-aware
    session: str
    p0: float

    @property
    def decision_day(self) -> date:
        return _et_date(self.decided_at)


def forward_returns(bars: pd.DataFrame, base_day: Optional[date], today: date,
                    horizons: Sequence[int] = FWD_HORIZONS) -> Dict[str, Any]:
    """``Close(base + h sessions) / Close(base) - 1`` per horizon, from the
    last close before the fill window. None with a reason when unmeasurable
    (never 0)."""
    from shared.market_hours import nyse_session_after

    out: Dict[str, Any] = {}
    base = _bar(bars, base_day) if base_day is not None else None
    for h in horizons:
        key = f"fwd_{h}"
        if base is None:
            out[key], out[f"{key}_reason"] = None, "no_base_bar"
            continue
        end = nyse_session_after(base_day, int(h))
        if end is None or end >= today:
            out[key], out[f"{key}_reason"] = None, "horizon_not_complete"
            continue
        row = _bar(bars, end)
        if row is None:
            out[key], out[f"{key}_reason"] = None, f"missing_bar:{end.isoformat()}"
            continue
        out[key] = float(row["Close"]) / float(base["Close"]) - 1.0
    return out


def _session_before(d: date) -> Optional[date]:
    from shared.market_hours import is_nyse_trading_day

    for k in range(1, 15):
        day = d - timedelta(days=k)
        t = is_nyse_trading_day(day)
        if t is None:
            return None
        if t:
            return day
    return None


def replay_signal(sig: Signal, bars: pd.DataFrame, *, ks: Sequence[float], expiry_sessions: int,
                  cost: CostContext, today: date) -> Dict[str, Any]:
    """One signal through every arm. ``status`` is ``ok`` or ``excluded`` (with
    ``reason``); an excluded signal is in no arm (the arms stay paired)."""
    d = sig.decision_day
    rec: Dict[str, Any] = {
        "source": sig.source, "ref": sig.ref, "symbol": sig.symbol, "decided_at": sig.decided_at.isoformat(),
        "decision_date": d.isoformat(), "session": sig.session, "week": _week_key(d), "p0": sig.p0,
        "market_cap": cost.market_cap,
    }
    if bars is None or bars.empty:
        return {**rec, "status": "excluded", "reason": "no_stored_bars"}
    atr0 = atr_before(bars, d)
    rec["atr0"] = atr0
    if atr0 is None:
        return {**rec, "status": "excluded", "reason": "atr_unmeasurable"}
    if sig.session == "regular":
        own = _bar(bars, d)
        if own is None:
            rec["level_check"] = "decision_bar_missing"
        elif not (float(own["Low"]) * (1 - LEVEL_TOLERANCE) <= sig.p0 <= float(own["High"]) * (1 + LEVEL_TOLERANCE)):
            return {**rec, "status": "excluded", "reason": "level_mismatch",
                    "detail": f"P0 {sig.p0:.4f} outside stored [{float(own['Low']):.4f}, {float(own['High']):.4f}]"}
        else:
            rec["level_check"] = "ok"
    sessions = fill_sessions(d, sig.session, expiry_sessions)
    if not sessions:
        return {**rec, "status": "excluded", "reason": "calendar_unavailable"}
    if sessions[-1] >= today:
        return {**rec, "status": "excluded", "reason": "window_not_complete"}
    for s in sessions:
        if _bar(bars, s) is None:
            return {**rec, "status": "excluded", "reason": "missing_bar", "detail": s.isoformat()}
    rec["fill_sessions"] = [s.isoformat() for s in sessions]
    mkt0 = cost.bps(sig.p0, style="market")
    rec["control"] = {"price": sig.p0, "cost_bps": mkt0, "shortfall_bps": shortfall_bps(sig.p0, sig.p0, mkt0),
                      "shortfall_bps_half_spread": shortfall_bps(sig.p0, sig.p0, mkt0)}
    arms: Dict[str, Any] = {}
    for k in ks:
        key = _k_key(k)
        lim = limit_price(sig.p0, atr0, float(k))
        if lim is None:
            arms[key] = {"k": float(k), "status": "gap", "reason": "limit_not_positive"}
            continue
        r = simulate_limit(bars, sessions, lim)
        r.update({"k": float(k), "limit": lim})
        if r["status"] in ("filled", "expired"):
            style = "limit" if r["status"] == "filled" else "market"
            c = cost.bps(r["price"], style=style)
            c_half = cost.bps(r["price"], style="limit_half_spread") if r["status"] == "filled" else c
            r.update({"cost_bps": c, "shortfall_bps": shortfall_bps(r["price"], sig.p0, c),
                      "shortfall_bps_half_spread": shortfall_bps(r["price"], sig.p0, c_half)})
        arms[key] = r
    rec["arms"] = arms
    base_day = _session_before(sessions[0])
    rec["fwd"] = forward_returns(bars, base_day, today)
    rec["fwd_base_date"] = base_day.isoformat() if base_day else None
    rec["status"] = "ok"
    return rec


def _k_key(k: float) -> str:
    return f"k={float(k):g}"


# --------------------------------------------------------------------------
# statistics
# --------------------------------------------------------------------------

def cluster_bootstrap_ci(values: Sequence[float], clusters: Sequence[str], *, n_boot: int, seed: int,
                         level: float = 0.95) -> Dict[str, Any]:
    """Percentile CI of the mean, resampling whole clusters (ET ISO weeks)
    with replacement. Fewer than 2 clusters: no CI, with the reason."""
    v = np.asarray(values, dtype=float)
    if v.size == 0:
        return {"lo": None, "hi": None, "clusters": 0, "reason": "no values"}
    keys = sorted(set(clusters))
    if len(keys) < 2:
        return {"lo": None, "hi": None, "clusters": len(keys), "reason": "fewer than 2 week clusters"}
    pos = {k: i for i, k in enumerate(keys)}
    ci = np.fromiter((pos[c] for c in clusters), dtype=int, count=len(clusters))
    sums = np.bincount(ci, weights=v, minlength=len(keys))
    counts = np.bincount(ci, minlength=len(keys)).astype(float)
    rng = np.random.default_rng(int(seed))
    idx = rng.integers(0, len(keys), size=(int(n_boot), len(keys)))
    means = sums[idx].sum(axis=1) / counts[idx].sum(axis=1)
    a = (1.0 - level) / 2.0
    return {"lo": float(np.quantile(means, a)), "hi": float(np.quantile(means, 1 - a)),
            "clusters": len(keys), "reason": None}


def _mean(xs: Sequence[float]) -> Optional[float]:
    return float(np.mean(xs)) if len(xs) else None


def summarize_arm(ok: List[Dict[str, Any]], key: str, *, n_boot: int, seed: int) -> Dict[str, Any]:
    """Stats for one limit arm over the ok signals that have a measured
    shortfall for it, paired with the control on the same signals."""
    rows = [r for r in ok if r["arms"].get(key, {}).get("status") in ("filled", "expired")]
    gaps = Counter(r["arms"].get(key, {}).get("reason", "missing") for r in ok
                   if r["arms"].get(key, {}).get("status") not in ("filled", "expired"))
    if not rows:
        return {"n": 0, "gaps": dict(gaps), "reason": "no signal with a measured shortfall"}
    sf = [r["arms"][key]["shortfall_bps"] for r in rows]
    sf_half = [r["arms"][key]["shortfall_bps_half_spread"] for r in rows]
    ctl = [r["control"]["shortfall_bps"] for r in rows]
    wk = [r["week"] for r in rows]
    filled = [r for r in rows if r["arms"][key]["status"] == "filled"]
    expired = [r for r in rows if r["arms"][key]["status"] == "expired"]
    f = len(filled) / len(rows)
    m_fill = _mean([r["arms"][key]["shortfall_bps"] for r in filled])
    m_exp = _mean([r["arms"][key]["shortfall_bps"] for r in expired])
    diff = [a - b for a, b in zip(sf, ctl)]
    diff_half = [a - b for a, b in zip(sf_half, ctl)]
    out: Dict[str, Any] = {
        "n": len(rows), "weeks": len(set(wk)), "gaps": dict(gaps),
        "mean_bps": _mean(sf), "median_bps": float(np.median(sf)),
        "ci95_bps": cluster_bootstrap_ci(sf, wk, n_boot=n_boot, seed=seed),
        "fill_rate": f, "n_filled": len(filled), "n_expired": len(expired),
        "n_gap_open_fills": sum(1 for r in filled if r["arms"][key].get("fill_kind") == "gap_open"),
        "mean_bps_filled": m_fill, "mean_bps_expired": m_exp,
        "decomposition": {
            "filled_part_bps": f * m_fill if m_fill is not None else 0.0 if f == 0 else None,
            "expired_part_bps": (1 - f) * m_exp if m_exp is not None else 0.0 if f == 1 else None,
        },
        "control_mean_bps": _mean(ctl),
        "diff_vs_control_mean_bps": _mean(diff),
        "diff_vs_control_ci95_bps": cluster_bootstrap_ci(diff, wk, n_boot=n_boot, seed=seed),
        "sensitivity_limit_pays_half_spread": {
            "mean_bps": _mean(sf_half),
            "diff_vs_control_mean_bps": _mean(diff_half),
            "diff_vs_control_ci95_bps": cluster_bootstrap_ci(diff_half, wk, n_boot=n_boot, seed=seed),
        },
        "forward_returns": {},
    }
    for h in FWD_HORIZONS:
        k = f"fwd_{h}"
        out["forward_returns"][k] = {
            grp: {"n": len(v := [r["fwd"].get(k) for r in g if r["fwd"].get(k) is not None]),
                  "mean": _mean(v), "n_unmeasured": len(g) - len(v)}
            for grp, g in (("filled", filled), ("unfilled", expired))
        }
    return out


def summarize(records: List[Dict[str, Any]], *, ks: Sequence[float], grid: Sequence[float],
              n_boot: int, seed: int) -> Dict[str, Any]:
    ok = [r for r in records if r.get("status") == "ok"]
    excluded = Counter(r.get("reason") for r in records if r.get("status") != "ok")
    out: Dict[str, Any] = {"n_signals": len(records), "n_replayed": len(ok), "excluded": dict(excluded)}
    if not ok:
        out["reason"] = ("no signals" if not records
                         else "every signal was excluded (see 'excluded')")
        return out
    ds = sorted(r["decision_date"] for r in ok)
    out["date_range"] = [ds[0], ds[-1]]
    ctl = [r["control"]["shortfall_bps"] for r in ok]
    out["control"] = {"n": len(ok), "mean_bps": _mean(ctl), "median_bps": float(np.median(ctl)),
                      "ci95_bps": cluster_bootstrap_ci(ctl, [r["week"] for r in ok], n_boot=n_boot, seed=seed)}
    out["arms"] = {_k_key(k): summarize_arm(ok, _k_key(k), n_boot=n_boot, seed=seed) for k in ks}
    out["grid"] = {}
    for k in grid:
        s = summarize_arm(ok, _k_key(k), n_boot=n_boot, seed=seed)
        out["grid"][_k_key(k)] = {key: s.get(key) for key in (
            "n", "fill_rate", "mean_bps", "diff_vs_control_mean_bps", "diff_vs_control_ci95_bps")}
    return out


# --------------------------------------------------------------------------
# reading the stores (read-only)
# --------------------------------------------------------------------------

@dataclass
class SourceRead:
    name: str
    signals: List[Signal]
    rows: int
    drops: Dict[str, int]
    unavailable: Optional[str] = None
    note: str = ""

    def coverage(self) -> Dict[str, Any]:
        days = sorted(s.decision_day.isoformat() for s in self.signals)
        return {"source": self.name, "rows_read": self.rows, "usable_signals": len(self.signals),
                "dropped": dict(self.drops), "date_range": [days[0], days[-1]] if days else None,
                "unavailable": self.unavailable, "note": self.note}


def _has_table(engine: Any, name: str) -> bool:
    try:
        from sqlalchemy import inspect

        return bool(inspect(engine).has_table(name))
    except Exception:  # noqa: BLE001
        return False


def _query(engine: Any, sql: str, params: Optional[Mapping[str, Any]] = None) -> List[Any]:
    from sqlalchemy import text

    with engine.connect() as conn:
        return list(conn.execute(text(sql), dict(params or {})).fetchall())


def _finish(name: str, raw: List[Tuple[str, str, Any, Any, Optional[str]]], *, since: Optional[date],
            sessions: str, note: str) -> SourceRead:
    """Common filtering: ``raw`` rows are ``(ref, symbol, ts, p0, session)``.
    Drops are counted by reason; one signal per (symbol, ET decision date),
    the earliest."""
    drops: Counter = Counter()
    seen: set = set()
    out: List[Signal] = []
    for ref, symbol, ts, p0, sess in sorted(raw, key=lambda r: (_utc(r[2]) or datetime.max.replace(tzinfo=timezone.utc))):
        sym = str(symbol or "").strip().upper()
        t = _utc(ts)
        if not sym:
            drops["no_symbol"] += 1
            continue
        if t is None:
            drops["no_timestamp"] += 1
            continue
        if since is not None and _et_date(t) < since:
            drops["before_since"] += 1
            continue
        if _is_option_symbol(sym):
            drops["option_contract"] += 1
            continue
        px = _finite(p0)
        if px is None or px <= 0:
            drops["no_decision_price"] += 1
            continue
        s = sess if sess in ("regular", "pre", "post") else derive_session(t)
        if s is None:
            drops["session_unknown"] += 1
            continue
        if sessions == "regular" and s != "regular":
            drops[f"session_{s}"] += 1
            continue
        key = (sym, _et_date(t))
        if key in seen:
            drops["repeat_same_symbol_day"] += 1
            continue
        seen.add(key)
        out.append(Signal(source=name, ref=str(ref), symbol=sym, decided_at=t, session=s, p0=px))
    return SourceRead(name=name, signals=out, rows=len(raw), drops=dict(drops), note=note)


def read_entry_decisions(db_url: str, engine: Any, *, taken: bool, since: Optional[date],
                         sessions: str) -> SourceRead:
    name = "entry_decisions" if taken else CANDIDATE_SOURCE
    note = ("taken main_pipeline rows; P0 = fill_price (the market fill's raw quote, before costs)" if taken
            else "skipped main_pipeline BUY candidates; P0 = decision_price (dashboard price in the regular "
                 "session, which can be the previous close; the ext ask in pre/post)")
    if not _has_table(engine, "entry_decisions"):
        return SourceRead(name, [], 0, {}, unavailable="no entry_decisions table", note=note)
    try:
        from data.entry_decision_store import EntryDecisionStore

        df = EntryDecisionStore(db_url=db_url, readonly=True).read_frame(strategy_id=PIPELINE_STRATEGY_ID,
                                                                         strict=True)
    except Exception as exc:  # noqa: BLE001 -- an unreadable source is reported, never fatal
        return SourceRead(name, [], 0, {}, unavailable=f"entry_decisions unreadable: {type(exc).__name__}",
                          note=note)
    if df.empty:
        return SourceRead(name, [], 0, {}, note=note)
    df = df[df["outcome"] == ("taken" if taken else "skipped")]
    col = "fill_price" if taken else "decision_price"
    sess = df["session"] if "session" in df.columns else pd.Series([None] * len(df), index=df.index)
    raw = list(zip(df["id"], df["symbol"], df["decided_at"], df[col], sess))
    return _finish(name, raw, since=since, sessions=sessions, note=note)


def read_paper_orders(engine: Any, *, since: Optional[date], sessions: str) -> SourceRead:
    name = "paper_orders"
    note = ("filled main_pipeline BUY orders; P0 = filled_avg_price (raw quote before costs); may include "
            "adds to an existing position (first order per symbol and day kept)")
    if not _has_table(engine, "paper_orders"):
        return SourceRead(name, [], 0, {}, unavailable="no paper_orders table", note=note)
    try:
        rows = _query(engine, "SELECT client_order_id, symbol, side, status, filled_avg_price, order_kind, "
                              "timestamp FROM paper_orders WHERE strategy_id = :s", {"s": PIPELINE_STRATEGY_ID})
    except Exception as exc:  # noqa: BLE001
        return SourceRead(name, [], 0, {}, unavailable=f"paper_orders unreadable: {type(exc).__name__}", note=note)
    raw = []
    pre_drops: Counter = Counter()
    for cid, sym, side, status, px, kind, ts in rows:
        if str(side or "").lower() != "buy":
            pre_drops["not_buy"] += 1
            continue
        if str(status or "").lower() not in ("filled", "partially_filled"):
            pre_drops["not_filled"] += 1
            continue
        sess = {"ext_pre": "pre", "ext_post": "post"}.get(str(kind or ""))
        raw.append((cid, sym, ts, px, sess))
    res = _finish(name, raw, since=since, sessions=sessions, note=note)
    res.rows = len(rows)
    res.drops = {**dict(pre_drops), **res.drops}
    return res


def read_entry_snapshots(engine: Any, *, since: Optional[date], sessions: str) -> SourceRead:
    name = "entry_snapshots"
    note = "main_pipeline paper_entry_snapshots (one per opened position); P0 = entry_price"
    if not _has_table(engine, "paper_entry_snapshots"):
        return SourceRead(name, [], 0, {}, unavailable="no paper_entry_snapshots table", note=note)
    try:
        rows = _query(engine, "SELECT snapshot_id, symbol, side, entry_ts, entry_price, key_indicators_json "
                              "FROM paper_entry_snapshots WHERE strategy_id = :s", {"s": PIPELINE_STRATEGY_ID})
    except Exception as exc:  # noqa: BLE001
        return SourceRead(name, [], 0, {}, unavailable=f"paper_entry_snapshots unreadable: {type(exc).__name__}",
                          note=note)
    raw = []
    pre_drops: Counter = Counter()
    for sid, sym, side, ts, px, kij in rows:
        if str(side or "").lower() not in ("buy", "long"):
            pre_drops["not_buy"] += 1
            continue
        sess = None
        try:
            sess = (json.loads(kij) or {}).get("session") if kij else None
        except (TypeError, ValueError):
            sess = None
        raw.append((sid, sym, ts, px, sess if isinstance(sess, str) else None))
    res = _finish(name, raw, since=since, sessions=sessions, note=note)
    res.rows = len(rows)
    res.drops = {**dict(pre_drops), **res.drops}
    return res


def shadow_leg_coverage(engine: Any) -> Dict[str, Any]:
    """Coverage only: distinct main_pipeline entries the rule-study shadow
    ledger anchored a leg on. It copies the ledger's entries, so it is never
    wider than ``paper_orders``; not a selectable source."""
    if not _has_table(engine, "rule_shadow_legs"):
        return {"source": "rule_shadow_legs", "unavailable": "no rule_shadow_legs table"}
    try:
        rows = _query(engine, "SELECT COUNT(*), MIN(source_entry_ts), MAX(source_entry_ts) FROM "
                              "(SELECT DISTINCT symbol, source_entry_ts FROM rule_shadow_legs) AS t")
        n, lo, hi = rows[0]
        return {"source": "rule_shadow_legs", "distinct_entries": int(n or 0),
                "date_range": [str(lo)[:10], str(hi)[:10]] if n else None,
                "note": "coverage only (copies main_pipeline entries since the first study started)"}
    except Exception as exc:  # noqa: BLE001
        return {"source": "rule_shadow_legs", "unavailable": f"unreadable: {type(exc).__name__}"}


def intraday_store_check(engine: Any) -> Dict[str, Any]:
    """Does the store hold intraday bars? (It does not today: price_bars is
    daily and FMP intraday reads are never persisted.) Any table named like
    ``intraday`` is listed; this version never reads one."""
    try:
        from sqlalchemy import inspect

        names = [n for n in inspect(engine).get_table_names() if "intraday" in n.lower()]
    except Exception as exc:  # noqa: BLE001
        return {"stored": None, "tables": [], "note": f"could not list tables: {type(exc).__name__}"}
    return {"stored": bool(names), "tables": names,
            "note": ("no intraday bar table: the rest of the decision session is not observable"
                     if not names else "intraday-like tables exist but this replay does not read them")}


def read_market_cap(engine: Any, symbol: str, before: date) -> Optional[float]:
    if not _has_table(engine, "fundamentals_history"):
        return None
    try:
        rows = _query(engine, "SELECT market_cap FROM fundamentals_history WHERE symbol = :s AND as_of < :d "
                              "AND market_cap IS NOT NULL ORDER BY as_of DESC LIMIT 1",
                      {"s": symbol, "d": before.isoformat()})
    except Exception:  # noqa: BLE001
        return None
    v = _finite(rows[0][0]) if rows else None
    return v if v is not None and v > 0 else None


def read_bars(db_url: str, symbols: Iterable[str], since: date, today: date) -> Dict[str, pd.DataFrame]:
    """Stored daily bars per symbol (``HistoricalStore(readonly=True).read_stored_bars``:
    no top-up, no provider, no write)."""
    from data.historical_store import HistoricalStore

    store = HistoricalStore(db_url, readonly=True)
    lookback = max(1, (today - since).days + 1)
    return {s: normalize_bars(store.read_stored_bars(s, lookback_days=lookback)) for s in sorted(set(symbols))}


def fetch_missing_bars(bars: Dict[str, pd.DataFrame], need: Mapping[str, Tuple[date, date]],
                       today: date) -> Dict[str, str]:
    """``--no-offline`` only: for a symbol whose stored bars do not cover its
    window, fetch daily bars through the composite provider (FMP first) IN
    MEMORY and fill only the dates the store lacks. Never writes a store.
    A deliberate one-shot (this is a read-only replay tool): the same bars are
    downloaded again on every ``--no-offline`` run; to keep them, let the
    daemon's own top-up store them (``price_bars``) before replaying offline.
    Returns ``{symbol: note}``."""
    notes: Dict[str, str] = {}
    try:
        from data.market_data import get_provider

        provider = get_provider()
    except Exception as exc:  # noqa: BLE001
        return {s: f"provider unavailable: {type(exc).__name__}" for s in need}
    from shared.market_hours import is_nyse_trading_day

    for sym, (lo, hi) in need.items():
        have = bars.get(sym)
        stored = set(have.index) if have is not None else set()
        end = min(hi, today - timedelta(days=1))
        days = (lo + timedelta(days=i) for i in range(max(0, (end - lo).days + 1)))
        if not any(is_nyse_trading_day(d) is not False and pd.Timestamp(d) not in stored for d in days):
            continue
        try:
            df = normalize_bars(provider.get_intraday_bars(sym, lookback_days=int((today - lo).days * 0.75) + 30))
        except Exception as exc:  # noqa: BLE001 -- one symbol never aborts the replay
            notes[sym] = f"fetch failed: {type(exc).__name__}"
            continue
        if df.empty:
            notes[sym] = "fetch returned no bars"
            continue
        base = have if have is not None else pd.DataFrame(columns=df.columns)
        merged = pd.concat([base, df[~df.index.isin(base.index)]]).sort_index()
        bars[sym] = merged
        notes[sym] = f"fetched {int((~df.index.isin(base.index)).sum())} missing bars in memory"
    return notes


# --------------------------------------------------------------------------
# orchestration
# --------------------------------------------------------------------------

def read_sources(db_url: str, engine: Any, *, since: Optional[date], sessions: str) -> Dict[str, SourceRead]:
    return {
        "entry_decisions": read_entry_decisions(db_url, engine, taken=True, since=since, sessions=sessions),
        "paper_orders": read_paper_orders(engine, since=since, sessions=sessions),
        "entry_snapshots": read_entry_snapshots(engine, since=since, sessions=sessions),
        CANDIDATE_SOURCE: read_entry_decisions(db_url, engine, taken=False, since=since, sessions=sessions),
    }


def choose_source(reads: Mapping[str, SourceRead], requested: str) -> Tuple[Optional[str], str]:
    """``auto``: the taken source with the most usable signals (ties in
    ``TAKEN_SOURCES`` order: the decision log first, it records the session
    and the decision time exactly). Never the candidate source."""
    if requested != "auto":
        return requested, f"requested with --source {requested}"
    best = max(TAKEN_SOURCES, key=lambda n: (len(reads[n].signals), -TAKEN_SOURCES.index(n)))
    if not reads[best].signals:
        return None, "no taken source has a usable signal"
    counts = ", ".join(f"{n} {len(reads[n].signals)}" for n in TAKEN_SOURCES)
    return best, f"auto: most usable signals ({counts})"


def replay(signals: List[Signal], *, bars: Mapping[str, pd.DataFrame], ks: Sequence[float],
           expiry_sessions: int, today: date, market_cap_fn: Callable[[str, date], Optional[float]],
           cost_model: Any = None, unknown_cap_tier: Optional[str] = None) -> List[Dict[str, Any]]:
    from execution.cost_model import TieredCostModel

    if unknown_cap_tier is None:
        from execution.fmp_paper_broker import PAPER_UNKNOWN_CAP_TIER as unknown_cap_tier
    model = cost_model or TieredCostModel()
    out = []
    for sig in signals:
        try:
            cost = CostContext(model, market_cap_fn(sig.symbol, sig.decision_day), unknown_cap_tier)
            out.append(replay_signal(sig, bars.get(sig.symbol, pd.DataFrame()), ks=ks,
                                     expiry_sessions=expiry_sessions, cost=cost, today=today))
        except Exception as exc:  # noqa: BLE001 -- one bad signal is a gap, never an abort
            logger.warning("replay failed for %s %s: %s", sig.symbol, sig.decided_at, exc)
            out.append({"source": sig.source, "ref": sig.ref, "symbol": sig.symbol, "status": "excluded",
                        "reason": f"error:{type(exc).__name__}"})
    return out


def run(*, db_url: Optional[str] = None, source: str = "auto", since: Optional[date] = None,
        ks: Sequence[float] = DEFAULT_KS, grid: Sequence[float] = DEFAULT_GRID,
        expiry_sessions: int = DEFAULT_EXPIRY_SESSIONS, sessions: str = "regular", offline: bool = True,
        n_boot: int = DEFAULT_BOOTSTRAP, seed: int = DEFAULT_SEED, today: Optional[date] = None) -> Dict[str, Any]:
    """Read every store read-only, replay, summarize. Never writes a DB."""
    from db_config import create_readonly_db_engine, resolve_database_url

    db_url = db_url or resolve_database_url()
    today = today or datetime.now(_ET).date()
    all_ks = sorted({float(k) for k in (*ks, *grid)})
    report: Dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "params": {"source": source, "since": since.isoformat() if since else None, "k": list(ks),
                   "grid": list(grid), "expiry_sessions": int(expiry_sessions), "sessions": sessions,
                   "offline": bool(offline), "bootstrap": int(n_boot), "seed": int(seed),
                   "today": today.isoformat(), "atr_length": ATR_LENGTH, "level_tolerance": LEVEL_TOLERANCE,
                   "expiry_rule": "market at the expiry session's close",
                   "fill_rule": "Low <= limit in a session wholly after the decision; price min(limit, Open)"},
        "caveats": list(CAVEATS),
    }
    try:
        engine = create_readonly_db_engine(db_url)
        report["database_backend"] = engine.url.get_backend_name()
        from db_config import sqlite_file_path

        # The file only (a server URL can embed credentials: never logged).
        report["database_file"] = sqlite_file_path(db_url) if report["database_backend"] == "sqlite" else None
    except Exception as exc:  # noqa: BLE001
        report.update({"status": "no_signals", "reason": f"database not readable: {type(exc).__name__}"})
        return report
    report["intraday_bars"] = intraday_store_check(engine)
    reads = read_sources(db_url, engine, since=since, sessions=sessions)
    report["coverage"] = [r.coverage() for r in reads.values()] + [shadow_leg_coverage(engine)]
    chosen, why = choose_source(reads, source)
    report["chosen_source"], report["chosen_reason"] = chosen, why
    groups = [g for g in ([chosen] if chosen else []) + ([CANDIDATE_SOURCE] if chosen != CANDIDATE_SOURCE else [])]
    all_signals = [s for g in groups for s in reads[g].signals]
    if not all_signals:
        report.update({"status": "no_signals",
                       "reason": why if chosen is None else f"{chosen}: no usable signal"})
        return report
    since_bars = min(s.decision_day for s in all_signals) - timedelta(days=BARS_WARMUP_DAYS)
    bars = read_bars(db_url, {s.symbol for s in all_signals}, since_bars, today)
    if not offline:
        need: Dict[str, Tuple[date, date]] = {}
        for s in all_signals:
            lo = s.decision_day - timedelta(days=BARS_WARMUP_DAYS)
            hi = s.decision_day + timedelta(days=45)
            a, b = need.get(s.symbol, (lo, hi))
            need[s.symbol] = (min(a, lo), max(b, hi))
        report["network_fetch"] = fetch_missing_bars(bars, need, today)
    report["symbols_without_stored_bars"] = sorted(s for s, df in bars.items() if df.empty)
    mcap_cache: Dict[Tuple[str, date], Optional[float]] = {}

    def _mcap(sym: str, d: date) -> Optional[float]:
        if (sym, d) not in mcap_cache:
            mcap_cache[(sym, d)] = read_market_cap(engine, sym, d)
        return mcap_cache[(sym, d)]

    report["results"] = {}
    report["signals"] = {}
    for g in groups:
        recs = replay(reads[g].signals, bars=bars, ks=all_ks, expiry_sessions=expiry_sessions, today=today,
                      market_cap_fn=_mcap)
        report["results"][g] = summarize(recs, ks=ks, grid=grid, n_boot=n_boot, seed=seed)
        report["signals"][g] = recs
    primary = report["results"].get(chosen, {}) if chosen else {}
    if chosen and primary.get("n_replayed"):
        report["status"] = "ok"
    else:
        report["status"] = "no_signals"
        report["reason"] = (f"{chosen}: {primary.get('reason', 'no replayable signal')}" if chosen
                            else why)
    return report


# --------------------------------------------------------------------------
# output
# --------------------------------------------------------------------------

def _f(v: Any, nd: int = 1) -> str:
    v = _finite(v)
    return "n/a" if v is None else f"{v:.{nd}f}"


def _ci(c: Optional[Mapping[str, Any]]) -> str:
    if not c or c.get("lo") is None:
        return f"n/a ({(c or {}).get('reason') or 'unavailable'})"
    return f"[{_f(c['lo'])}, {_f(c['hi'])}] ({c.get('clusters')} weeks)"


def _pct(v: Any) -> str:
    v = _finite(v)
    return "n/a" if v is None else f"{v * 100:.1f}%"


def _group_md(name: str, res: Mapping[str, Any]) -> List[str]:
    lines = [f"### {name}", "", f"Signals {res.get('n_signals', 0)}, replayed {res.get('n_replayed', 0)}."]
    if res.get("excluded"):
        lines.append("Excluded: " + ", ".join(f"{k} {v}" for k, v in sorted(res["excluded"].items())) + ".")
    if not res.get("n_replayed"):
        lines += ["", f"No result: {res.get('reason', 'no replayable signal')}.", ""]
        return lines
    c = res["control"]
    lines += ["", f"Decision dates {res['date_range'][0]} .. {res['date_range'][1]}.", "",
              f"Control (market at P0 + market cost): mean {_f(c['mean_bps'])} bps, median "
              f"{_f(c['median_bps'])} bps, 95% CI {_ci(c['ci95_bps'])}.", "",
              "| Arm | n | Fill rate | Mean bps | Median bps | 95% CI | Filled mean | Expired mean "
              "| Arm - control | 95% CI | Gap-open fills |",
              "|---|---|---|---|---|---|---|---|---|---|---|"]
    for key, a in res["arms"].items():
        if not a.get("n"):
            lines.append(f"| {key} | 0 | | | | | | | | {a.get('reason')} | |")
            continue
        lines.append(f"| {key} | {a['n']} | {_pct(a['fill_rate'])} | {_f(a['mean_bps'])} | {_f(a['median_bps'])} "
                     f"| {_ci(a['ci95_bps'])} | {_f(a['mean_bps_filled'])} | {_f(a['mean_bps_expired'])} "
                     f"| {_f(a['diff_vs_control_mean_bps'])} | {_ci(a['diff_vs_control_ci95_bps'])} "
                     f"| {a['n_gap_open_fills']} |")
    lines += ["", "Decomposition (mean = fill rate x filled mean + (1 - fill rate) x expired mean):", ""]
    for key, a in res["arms"].items():
        if a.get("n"):
            d = a["decomposition"]
            lines.append(f"- {key}: {_f(d['filled_part_bps'])} + {_f(d['expired_part_bps'])} = {_f(a['mean_bps'])} bps")
    lines += ["", "Sensitivity, limit fills also pay the half-spread:", ""]
    for key, a in res["arms"].items():
        if a.get("n"):
            s = a["sensitivity_limit_pays_half_spread"]
            lines.append(f"- {key}: mean {_f(s['mean_bps'])} bps; arm - control {_f(s['diff_vs_control_mean_bps'])} "
                         f"bps, 95% CI {_ci(s['diff_vs_control_ci95_bps'])}")
    lines += ["", "Forward returns from the last close before the fill window (adverse selection):", "",
              "| Arm | Horizon | Filled n | Filled mean | Unfilled n | Unfilled mean |", "|---|---|---|---|---|---|"]
    for key, a in res["arms"].items():
        for h, g in (a.get("forward_returns") or {}).items():
            lines.append(f"| {key} | {h} | {g['filled']['n']} | {_pct(g['filled']['mean'])} | {g['unfilled']['n']} "
                         f"| {_pct(g['unfilled']['mean'])} |")
    lines += ["", "Grid:", "", "| k | n | Fill rate | Mean bps | Arm - control | 95% CI |", "|---|---|---|---|---|---|"]
    for key, a in res.get("grid", {}).items():
        lines.append(f"| {key} | {a.get('n') or 0} | {_pct(a.get('fill_rate'))} | {_f(a.get('mean_bps'))} "
                     f"| {_f(a.get('diff_vs_control_mean_bps'))} | {_ci(a.get('diff_vs_control_ci95_bps'))} |")
    lines.append("")
    return lines


def format_markdown(rep: Mapping[str, Any]) -> str:
    p = rep.get("params", {})
    lines = ["# Limit-entry replay (gating pre-read)", "",
             f"Generated {rep.get('generated_at')}. Status: **{rep.get('status')}**"
             + (f" ({rep.get('reason')})" if rep.get("reason") else "") + ".", "",
             f"Parameters: k {p.get('k')}, grid {p.get('grid')}, expiry sessions {p.get('expiry_sessions')}, "
             f"sessions {p.get('sessions')}, since {p.get('since')}, offline {p.get('offline')}, "
             f"bootstrap {p.get('bootstrap')} (seed {p.get('seed')}).", "",
             f"Fill rule: {p.get('fill_rule')}. Expiry: {p.get('expiry_rule')}. Shortfall in bps of P0, "
             "costs included; positive = paid more than P0.", ""]
    lines += [f"Database: {rep.get('database_file') or rep.get('database_backend') or 'unknown'} (read-only).", ""]
    intr = rep.get("intraday_bars") or {}
    if intr:
        lines += [f"Intraday bars: {intr.get('note')}.", ""]
    lines += ["## Signal sources", "", "| Source | Rows read | Usable | Date range | Dropped | Note |",
              "|---|---|---|---|---|---|"]
    for c in rep.get("coverage", []):
        if "usable_signals" in c:
            dr = " .. ".join(c["date_range"]) if c.get("date_range") else "n/a"
            dropped = ", ".join(f"{k} {v}" for k, v in sorted((c.get("dropped") or {}).items())) or "none"
            lines.append(f"| {c['source']} | {c['rows_read']} | {c['usable_signals']} | {dr} | {dropped} | "
                         f"{c.get('unavailable') or c.get('note', '')} |")
        else:
            dr = " .. ".join(c["date_range"]) if c.get("date_range") else "n/a"
            lines.append(f"| {c['source']} | | {c.get('distinct_entries', 'n/a')} | {dr} | | "
                         f"{c.get('unavailable') or c.get('note', '')} |")
    lines += ["", f"Chosen source: **{rep.get('chosen_source')}** ({rep.get('chosen_reason')}). "
              "Candidates are reported separately and never pooled.", ""]
    if rep.get("symbols_without_stored_bars"):
        lines += [f"Symbols with no stored bars: {', '.join(rep['symbols_without_stored_bars'])}.", ""]
    if rep.get("network_fetch"):
        lines += ["Network fetch (in memory, never stored): "
                  + "; ".join(f"{k}: {v}" for k, v in sorted(rep["network_fetch"].items())) + ".", ""]
    lines += ["## Results", ""]
    results = rep.get("results") or {}
    if not results:
        lines += [f"No signals: {rep.get('reason')}.", ""]
    for name, res in results.items():
        label = f"{name} (taken BUYs, primary)" if name == rep.get("chosen_source") else \
            f"{name} (skipped BUY candidates, separate)"
        lines += _group_md(label, res)
    lines += ["## Caveats", ""] + [f"- {c}" for c in rep.get("caveats", [])] + [""]
    return "\n".join(lines)


def _json_default(o: Any) -> Any:
    if isinstance(o, (date, datetime)):
        return o.isoformat()
    if isinstance(o, (np.floating, np.integer)):
        return o.item()
    return str(o)


def _clean(o: Any) -> Any:
    if isinstance(o, float) and not math.isfinite(o):
        return None
    if isinstance(o, dict):
        return {k: _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    return o


def write_outputs(rep: Mapping[str, Any], out_dir: Optional[Path] = None) -> Tuple[Path, Path]:
    from settings import settings

    out_dir = out_dir or Path(settings.OUTPUT_DIR).joinpath(*OUT_SUBDIR)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    md, js = out_dir / f"limit_entry_replay_{stamp}.md", out_dir / f"limit_entry_replay_{stamp}.json"
    md.write_text(format_markdown(rep), encoding="utf-8")
    js.write_text(json.dumps(_clean(rep), indent=2, default=_json_default), encoding="utf-8")
    return md, js


def _date_arg(s: str) -> date:
    try:
        return date.fromisoformat(s)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD, got {s!r}") from exc


def _k_arg(s: str) -> float:
    try:
        v = float(s)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected a number, got {s!r}") from exc
    if not math.isfinite(v) or v <= 0:
        raise argparse.ArgumentTypeError(f"k must be a positive finite number, got {s!r}")
    return v


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--since", type=_date_arg, default=None, help="first ET decision date (YYYY-MM-DD)")
    ap.add_argument("--k", type=_k_arg, nargs="+", default=list(DEFAULT_KS), help="primary ATR offsets")
    ap.add_argument("--grid", type=_k_arg, nargs="+", default=list(DEFAULT_GRID), help="ATR offsets in the grid table")
    ap.add_argument("--expiry-sessions", type=int, default=DEFAULT_EXPIRY_SESSIONS,
                    help="sessions after the decision session the limit lives (default 1)")
    ap.add_argument("--source", choices=("auto",) + ALL_SOURCES, default="auto")
    ap.add_argument("--sessions", choices=("regular", "all"), default="regular",
                    help="decision sessions replayed (default: regular only)")
    ap.add_argument("--offline", dest="offline", action="store_true", default=True,
                    help="no network: a missing bar is reported, never fetched (default)")
    ap.add_argument("--no-offline", dest="offline", action="store_false",
                    help="fetch bars the store lacks through the composite provider, in memory only: a "
                         "one-shot, nothing is stored, so every such run downloads them again")
    ap.add_argument("--bootstrap", type=int, default=DEFAULT_BOOTSTRAP)
    ap.add_argument("--seed", type=int, default=DEFAULT_SEED)
    ap.add_argument("--json", action="store_true", help="print the JSON results instead of the markdown")
    ap.add_argument("--no-write", action="store_true", help="do not write the report files")
    args = ap.parse_args(argv)
    if args.expiry_sessions < 1:
        ap.error("--expiry-sessions must be >= 1")
    if args.bootstrap < 100:
        ap.error("--bootstrap must be >= 100")
    rep = run(source=args.source, since=args.since, ks=args.k, grid=args.grid,
              expiry_sessions=args.expiry_sessions, sessions=args.sessions, offline=args.offline,
              n_boot=args.bootstrap, seed=args.seed)
    if not args.no_write:
        md, js = write_outputs(rep)
        rep = {**rep, "written": [str(md), str(js)]}
    if args.json:
        print(json.dumps(_clean(rep), indent=2, default=_json_default))
    else:
        print(format_markdown(rep))
        if rep.get("written"):
            print("Written: " + ", ".join(rep["written"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
