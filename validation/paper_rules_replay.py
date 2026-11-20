"""
InvestYo Quant Platform - Position-level replay of the main_pipeline paper rules
================================================================================
A day-by-day simulator of what ``main_orchestrator._execute_broker_orders``
does for ``strategy_id == "main_pipeline"`` on the FMP paper ledger, driven by
the real ``SignalAggregator`` score panel that
``scripts/refresh_validations.py::_compute_signal_replay_panel`` replays and by
a regime series (``validation/pit_hmm_regime.py`` for the HMM variants).
Validation only: nothing in the live pipeline imports this module.

THE RULES (what is mirrored, and from where)
--------------------------------------------
* **Signals** (``strategy_engine.StrategyEngine.evaluate_security``): score
  >= 55 is BUY (>= 75 STRONG BUY; both enter), 35 <= score < 55 HOLD, score
  < 35 RISK REDUCE. A kill switch (``MacroEconomicDTO.killSwitch``) turns a
  BUY into HOLD. Constants: ``BUY_SCORE_THRESHOLD``, ``RISK_REDUCE_THRESHOLD``.
* **Entries** (``_execute_broker_orders``): BUY, not already held, final
  weight > 0. Fill quantity = weight x account equity / price. The paper
  ledger (``data/paper_account_store.py::apply_fill``) rejects a buy whose cost
  exceeds cash (no margin); so does this replay.
* **Exits**: RISK REDUCE closes the whole position (the only exit today);
  V3 adds the ATR stop below.
* **Weight**: ``sizing.vol_target.volatility_target_weight(vol, VOL_TARGET,
  MAX_LEVERAGE)`` x the regime multiplier, clamped to MAX_POSITION_WEIGHT,
  then the cycle-wide uniform gross cap (``MAX_PORTFOLIO_GROSS``, sum of
  |weight| over every universe name with a weight that day, as
  ``pipeline/production_steps.py::_apply_portfolio_gross_cap`` does).
  GARCH IS APPROXIMATED: the vol input is the replay panel's RiskMetrics EWMA
  vol (the same causal proxy every replay adapter in
  ``scripts/refresh_validations.py`` uses for ``GARCH_Vol``), not the live
  GJR-GARCH fit. The live Kelly path (which needs >= MIN_TRADES_REQUIRED closed
  trades) and the cold-start probe weight are not modelled: every weight is
  the vol-target fallback weight, as stated in the PR C brief.
* **Regime**: the multiplier scales the weight (NaN -> size 0, as
  ``sizing/position_sizer.py`` does); the risk gate's ``hmm_regime`` check
  blocks new entries when risk-off > ``HMM_RISK_OFF_BLOCK_THRESHOLD`` (a None
  reading passes the gate, as live); the kill switch uses the same reading for
  its RECESSION agreement. NOT MODELLED: the RISK ON -> NEUTRAL downgrade
  changes ``market_regime`` and hence ``macro_regime``'s score; the panel is
  scored once with ``hmm_risk_on_probability=None``, so the replay's scores are
  the rules-only scores for every variant (live V0/V1 would score some RISK ON
  days a little lower).
* **Timing**: decisions use data <= close of day t and fill at the OPEN of the
  next session (t+1); a position is marked at each close. No same-bar
  lookahead.
* **Costs**: ``execution.cost_model.TieredCostModel.calculate_cost`` per fill,
  deducted from cash, exactly as ``execution/fmp_paper_broker.py`` charges the
  paper ledger (market orders; ``market_cap=None``, i.e. the large-cap tier:
  the universe is S&P 500 names). Returns handed to the harness are therefore
  already NET, and every trial declares ``turnover=0.0`` so the harness's flat
  ``_apply_cost_model`` adds nothing (never both).
* **Order**: production drains BUYs in arbitrary ``set()`` order; the replay
  uses the neutral ``sha256("<fill date>|<SYMBOL>")`` order for determinism.
  Capped variants rank by weight descending, then that hash, then symbol (PR
  B's ``execution/paper_entry_rules.py`` ranks by Kelly Target the same way).

VARIANTS (pre-registered; one family -- see ``VARIANTS``)
---------------------------------------------------------
V0 raw HMM P(bull) multiplier + gate (today's live rules); V1 calibrated
measure; V2 = V1 + at most 3 new entries per day + at most 2 open positions
per sector (unknown sector is its own capped bucket); V3 = V2 + 2.5 x ATR14
stop (entry ATR, current ATR as fallback; skipped when price/entry is outside
0.5-2.0) with a 5-calendar-day re-entry cooldown after a stop; N = naive gate
(SPY > SMA200 and VIX < 25, multiplier 1.0); NONE = no regime input at all.
The entry-cap, sector-cap and stop mechanics mirror PR B
(``paper-entry-discipline-atr-stop``), whose module is not on this branch, so
its constants are restated here.
"""

from __future__ import annotations

import copy
import hashlib
import logging
import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

# strategy_engine.StrategyEngine.evaluate_security (PHASE 5).
BUY_SCORE_THRESHOLD = 55.0
RISK_REDUCE_THRESHOLD = 35.0

# PR B (execution/paper_entry_rules.py on paper-entry-discipline-atr-stop).
ATR_STOP_MULTIPLE = 2.5
STOP_REENTRY_COOLDOWN_DAYS = 5
STOP_MIN_PRICE_RATIO = 0.5
STOP_MAX_PRICE_RATIO = 2.0
MAX_NEW_ENTRIES_PER_DAY = 3
MAX_POSITIONS_PER_SECTOR = 2
UNKNOWN_SECTOR = "UNKNOWN"
_UNKNOWN_SECTOR_NAMES = {"", "n/a", "na", "none", "unknown", "nan", "null", "-"}

# Naive reference gate (variant N): Faber (2007) SMA-200 plus a VIX ceiling.
NAIVE_SMA_WINDOW = 200
NAIVE_VIX_MAX = 25.0

ATR_LENGTH = 14

# Window diagnostics requested by the PR C brief.
DIAGNOSTIC_WINDOWS: Tuple[Tuple[str, str, str], ...] = (
    ("2018Q4", "2018-10-01", "2018-12-31"),
    ("2020-02..2020-06", "2020-02-01", "2020-06-30"),
    ("2022", "2022-01-01", "2022-12-31"),
    ("2025", "2025-01-01", "2025-12-31"),
)

# V1's (T, k) selection: calibration on data before this date only.
CALIBRATION_CUTOFF = "2025-01-01"
CALIBRATION_HORIZON_SESSIONS = 20
CALIBRATION_BUCKET_EDGES: Tuple[float, ...] = (0.0, 0.2, 0.4, 0.6, 0.8, 1.0)
CALIBRATION_MIN_BUCKET_OBS = 20


@dataclass(frozen=True)
class VariantSpec:
    key: str
    strategy_id: str
    regime: str  # "raw" | "calibrated" | "naive" | "none"
    entry_cap: int = 0
    sector_cap: int = 0
    atr_stop_multiple: float = 0.0
    cooldown_days: int = 0
    description: str = ""


VARIANTS: Dict[str, VariantSpec] = {
    "V0": VariantSpec("V0", "paper_rules_v0_hmm_raw", "raw",
                      description="Raw HMM P(bull) multiplier + gate (today's live rules)"),
    "V1": VariantSpec("V1", "paper_rules_v1_hmm_calibrated", "calibrated",
                      description="Calibrated HMM measure (T, k chosen on pre-2025 calibration)"),
    "V2": VariantSpec("V2", "paper_rules_v2_caps", "calibrated",
                      entry_cap=MAX_NEW_ENTRIES_PER_DAY, sector_cap=MAX_POSITIONS_PER_SECTOR,
                      description="V1 + 3 new entries/day + 2 positions/sector"),
    "V3": VariantSpec("V3", "paper_rules_v3_caps_stop", "calibrated",
                      entry_cap=MAX_NEW_ENTRIES_PER_DAY, sector_cap=MAX_POSITIONS_PER_SECTOR,
                      atr_stop_multiple=ATR_STOP_MULTIPLE, cooldown_days=STOP_REENTRY_COOLDOWN_DAYS,
                      description="V2 + 2.5x ATR14 stop, 5-day re-entry cooldown"),
    "N": VariantSpec("N", "paper_rules_naive_sma200_vix", "naive",
                     description="Naive gate: SPY > SMA200 and VIX < 25; multiplier 1.0"),
    "NONE": VariantSpec("NONE", "paper_rules_no_regime", "none",
                        description="No regime gate; multiplier 1.0 (reference)"),
}
FAMILY_STRATEGY_ID = "paper_rules_family"


def normalize_sector(raw: Any) -> str:
    """Sector bucket; missing/blank/NaN is the capped ``UNKNOWN`` bucket."""
    if raw is None or isinstance(raw, bool):
        return UNKNOWN_SECTOR
    if isinstance(raw, float) and not math.isfinite(raw):
        return UNKNOWN_SECTOR
    text = str(raw).strip()
    return UNKNOWN_SECTOR if text.lower() in _UNKNOWN_SECTOR_NAMES else text


def neutral_tiebreak(day: pd.Timestamp, symbol: str) -> str:
    """``sha256("<YYYY-MM-DD>|<SYMBOL>")``: a symbol-neutral, deterministic order."""
    key = f"{pd.Timestamp(day).date().isoformat()}|{str(symbol).upper()}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Regime inputs
# ---------------------------------------------------------------------------

@dataclass
class RegimeInputs:
    """Per decision date: ``multiplier`` (NaN = unmeasured -> size 0),
    ``block`` (True = the regime gate blocks new entries) and ``kill`` (True =
    the kill switch turns BUY into HOLD). All indexed like the score panel."""

    multiplier: pd.Series
    block: pd.Series
    kill: pd.Series
    reading: Optional[pd.Series] = None  # the risk-on value fed to the DTO (or None)
    label: Optional[pd.Series] = None


def _kill_with_hmm(dto: Any, p: Optional[float]) -> bool:
    if dto is None:
        return True  # no macro snapshot: fail closed
    d = copy.copy(dto)
    d.hmm_risk_on_probability = None if p is None or not math.isfinite(p) else float(p)
    return bool(d.killSwitch)


def regime_inputs(
    spec: VariantSpec,
    dates: pd.DatetimeIndex,
    *,
    macro_dtos: Mapping[pd.Timestamp, Any],
    block_threshold: float,
    pit: Optional[pd.DataFrame] = None,
    cell: Optional[Tuple[float, int]] = None,
    spy_close: Optional[pd.Series] = None,
    vix: Optional[pd.Series] = None,
) -> RegimeInputs:
    """Build the variant's regime inputs on ``dates`` (decision dates).

    ``raw``: multiplier = P(bull), block when 1 - P(bull) > threshold.
    ``calibrated``: multiplier = calibrated risk-on (None -> NaN), block when
    the risk score > threshold. A date with no reading: multiplier NaN, gate
    passes (as ``risk_gate.hmm_regime_check`` passes on None). The kill switch
    is the DTO's own property with the variant's reading as
    ``hmm_risk_on_probability``. ``naive``/``none``: multiplier 1.0 and the
    rules-only kill switch; ``naive`` blocks unless SPY > SMA200 and VIX < 25
    (missing data blocks).
    """
    from validation.pit_hmm_regime import cal_column

    dates = pd.DatetimeIndex(dates)
    kill_rules = pd.Series([_kill_with_hmm(macro_dtos.get(d), None) for d in dates], index=dates)
    if spec.regime in ("raw", "calibrated"):
        if pit is None:
            raise ValueError(f"{spec.key}: an HMM variant needs the point-in-time HMM series")
        pit_al = pit.reindex(dates)
        if spec.regime == "raw":
            p = pd.to_numeric(pit_al["raw_risk_on"], errors="coerce")
            risk_off = 1.0 - p
            label = pit_al["raw_label"]
        else:
            if cell is None:
                raise ValueError(f"{spec.key}: the calibrated variant needs a (T, k) cell")
            t, k = cell
            p = pd.to_numeric(pit_al[cal_column(t, k, "risk_on")], errors="coerce")
            risk_off = pd.to_numeric(pit_al[cal_column(t, k, "risk_score")], errors="coerce")
            label = pit_al[cal_column(t, k, "label")]
        p = p.astype(float)
        block = (risk_off > float(block_threshold)).fillna(False).astype(bool)
        kill = pd.Series([_kill_with_hmm(macro_dtos.get(d), p.get(d)) for d in dates], index=dates)
        return RegimeInputs(multiplier=p, block=block, kill=kill, reading=p, label=label)
    if spec.regime == "naive":
        if spy_close is None or vix is None:
            raise ValueError("N: the naive gate needs SPY closes and VIX")
        spy = pd.Series(spy_close).astype(float)
        sma = spy.rolling(NAIVE_SMA_WINDOW).mean()
        ok = (spy > sma) & (_asof(vix, spy.index) < NAIVE_VIX_MAX)
        ok = ok.reindex(dates).fillna(False).astype(bool)
        return RegimeInputs(multiplier=pd.Series(1.0, index=dates), block=~ok, kill=kill_rules)
    if spec.regime == "none":
        return RegimeInputs(multiplier=pd.Series(1.0, index=dates),
                            block=pd.Series(False, index=dates), kill=kill_rules)
    raise ValueError(f"unknown regime kind {spec.regime!r}")


def _asof(series: pd.Series, index: pd.DatetimeIndex) -> pd.Series:
    """Last observation dated <= each index date (no forward fill past a gap
    longer than the series itself has)."""
    s = pd.Series(series).dropna().sort_index()
    if s.empty:
        return pd.Series(np.nan, index=index)
    pos = s.index.searchsorted(index, side="right") - 1
    vals = np.where(pos >= 0, s.to_numpy(dtype=float)[np.clip(pos, 0, None)], np.nan)
    return pd.Series(vals, index=index)


# ---------------------------------------------------------------------------
# V1 calibration choice (data before CALIBRATION_CUTOFF only)
# ---------------------------------------------------------------------------

def forward_max_drawdown(close: pd.Series, horizon: int = CALIBRATION_HORIZON_SESSIONS) -> pd.Series:
    """Max drawdown (positive magnitude) of the path close[t] .. close[t+h],
    with the running peak starting at close[t]. NaN where the path is
    incomplete. A LABEL for calibration: it looks forward by construction and
    is never a trading input."""
    c = pd.Series(close).astype(float)
    arr = c.to_numpy()
    n = len(arr)
    out = np.full(n, np.nan)
    if n > horizon:
        paths = np.stack([arr[j: n - horizon + j] for j in range(horizon + 1)], axis=1)
        peaks = np.maximum.accumulate(paths, axis=1)
        dd = 1.0 - paths / peaks
        valid = np.isfinite(paths).all(axis=1)
        res = dd.max(axis=1)
        res[~valid] = np.nan
        out[: n - horizon] = res
    return pd.Series(out, index=c.index)


def _kendall_tau(x: Sequence[float], y: Sequence[float]) -> float:
    x = list(x)
    y = list(y)
    conc = disc = 0
    for i in range(len(x)):
        for j in range(i + 1, len(x)):
            s = np.sign(x[j] - x[i]) * np.sign(y[j] - y[i])
            conc += s > 0
            disc += s < 0
    pairs = len(x) * (len(x) - 1) / 2
    return float((conc - disc) / pairs) if pairs else float("nan")


def select_calibration_cell(
    pit: pd.DataFrame,
    spy_close: pd.Series,
    cells: Sequence[Tuple[float, int]],
    *,
    cutoff: str = CALIBRATION_CUTOFF,
    horizon: int = CALIBRATION_HORIZON_SESSIONS,
    edges: Sequence[float] = CALIBRATION_BUCKET_EDGES,
    min_bucket_obs: int = CALIBRATION_MIN_BUCKET_OBS,
) -> Dict[str, Any]:
    """Pre-registered (T, k) choice for V1.

    For each cell: bucket every reading dated t (whose forward window ends
    before ``cutoff``) by its calibrated risk score into ``edges`` (the last
    bucket closed on the right), take the mean forward ``horizon``-session SPY
    max drawdown per bucket with at least ``min_bucket_obs`` readings, and
    score monotonicity as Kendall's tau between bucket order and that mean
    (1.0 = strictly rising risk -> rising drawdown). A cell is ``monotone``
    when the populated buckets' means never fall and at least two buckets are
    populated. The choice is the monotone cell with the highest tau, ties to
    the smallest T then k. No monotone cell -> ``selected`` None (V1/V2/V3
    are then not built: fail closed, never a fallback cell).
    """
    from validation.pit_hmm_regime import cal_column

    spy = pd.Series(spy_close).astype(float).sort_index()
    fwd = forward_max_drawdown(spy, horizon)
    cutoff_ts = pd.Timestamp(cutoff)
    # Forward window end date for each t (the session h steps later).
    end_dates = pd.Series(spy.index, index=spy.index).shift(-horizon)
    usable = end_dates.notna() & (end_dates < cutoff_ts)
    usable_dates = spy.index[usable.to_numpy()]
    edges = list(edges)
    grid: List[Dict[str, Any]] = []
    for t, k in sorted(((float(a), int(b)) for a, b in cells)):
        col = cal_column(t, k, "risk_score")
        stats: Dict[str, Any] = {"T": t, "k": k, "n_readings": 0, "ambiguous_rate": None,
                                 "buckets": [], "kendall_tau": None, "monotone": False}
        if col not in pit.columns:
            stats["reason"] = "cell_missing"
            grid.append(stats)
            continue
        sub = pit.reindex(usable_dates)
        ok = sub["status"] == "ok" if "status" in sub.columns else pd.Series(True, index=sub.index)
        amb = sub.get(cal_column(t, k, "ambiguous"))
        rs = pd.to_numeric(sub[col], errors="coerce")
        n_ok = int(ok.sum())
        if n_ok:
            stats["ambiguous_rate"] = float((amb[ok] == True).mean()) if amb is not None else None  # noqa: E712
        frame = pd.DataFrame({"rs": rs, "fwd": fwd.reindex(usable_dates)}).dropna()
        stats["n_readings"] = int(len(frame))
        means: List[float] = []
        orders: List[int] = []
        for b in range(len(edges) - 1):
            lo, hi = edges[b], edges[b + 1]
            last = b == len(edges) - 2
            m = (frame["rs"] >= lo) & ((frame["rs"] <= hi) if last else (frame["rs"] < hi))
            n_b = int(m.sum())
            mean_b = float(frame.loc[m, "fwd"].mean()) if n_b else None
            stats["buckets"].append({"lo": lo, "hi": hi, "n": n_b, "mean_fwd_max_dd": mean_b,
                                     "used": n_b >= min_bucket_obs})
            if n_b >= min_bucket_obs:
                means.append(mean_b)
                orders.append(b)
        if len(means) >= 2:
            stats["kendall_tau"] = _kendall_tau(orders, means)
            stats["monotone"] = bool(all(np.diff(means) >= 0.0))
        else:
            stats["reason"] = "fewer_than_two_populated_buckets"
        grid.append(stats)
    eligible = [g for g in grid if g["monotone"] and g["kendall_tau"] is not None]
    selected = None
    if eligible:
        best = max(g["kendall_tau"] for g in eligible)
        winners = sorted((g for g in eligible if g["kendall_tau"] == best), key=lambda g: (g["T"], g["k"]))
        selected = (winners[0]["T"], winners[0]["k"])
    return {
        "cutoff": cutoff, "horizon_sessions": horizon, "bucket_edges": edges,
        "min_bucket_obs": min_bucket_obs, "n_usable_dates": int(len(usable_dates)),
        "grid": grid, "selected": None if selected is None else {"T": selected[0], "k": selected[1]},
        "reason": None if selected is not None else "no_monotone_cell",
    }


# ---------------------------------------------------------------------------
# Simulator
# ---------------------------------------------------------------------------

@dataclass
class ReplayMarket:
    """Aligned market inputs on the decision-date index (dates x tickers)."""

    scores: pd.DataFrame
    open: pd.DataFrame
    close: pd.DataFrame
    vol: pd.DataFrame
    atr: pd.DataFrame
    sectors: Dict[str, str] = field(default_factory=dict)


def compute_atr(ohlcv: Mapping[str, pd.DataFrame], index: pd.DatetimeIndex, tickers: Sequence[str],
                length: int = ATR_LENGTH) -> pd.DataFrame:
    """ATR(14) per ticker with the indicator library processing_engine.py uses
    (``ta.atr``), computed on each ticker's own OHLC rows (causal), then
    aligned to ``index``. A ticker without OHLCV gets NaN (no stop, never a
    guessed ATR)."""
    try:
        import pandas_ta as ta  # type: ignore
    except ImportError:  # pragma: no cover - same fallback as processing_engine
        import pandas_ta_classic as ta  # type: ignore
    out = {}
    for t in tickers:
        df = ohlcv.get(t)
        if df is None or df.empty or not {"High", "Low", "Close"}.issubset(df.columns):
            out[t] = pd.Series(np.nan, index=index)
            continue
        df = df.sort_index()
        atr = ta.atr(df["High"], df["Low"], df["Close"], length=length)
        out[t] = (atr if atr is not None else pd.Series(np.nan, index=df.index)).reindex(index)
    return pd.DataFrame(out, index=index)


@dataclass
class SimResult:
    returns: pd.Series
    daily: pd.DataFrame
    trades: List[Dict[str, Any]]
    counters: Dict[str, int]


def simulate_paper_rules(
    market: ReplayMarket,
    regime: RegimeInputs,
    spec: VariantSpec,
    *,
    vol_target: float,
    max_leverage: float,
    max_position_weight: float,
    max_portfolio_gross: float,
    starting_equity: float = 100_000.0,
    cost_model: Any = None,
) -> SimResult:
    """Day-by-day replay. Decisions at close of day i fill at the open of day
    i+1; equity is marked at each close; ``returns`` is close-to-close equity
    return net of TieredCostModel fill costs (0.0 on the first date)."""
    from execution.cost_model import TieredCostModel
    from sizing.vol_target import volatility_target_weight

    cm = cost_model or TieredCostModel()
    dates = pd.DatetimeIndex(market.scores.index)
    tickers = list(market.scores.columns)
    S = market.scores.reindex(index=dates, columns=tickers).to_numpy(dtype=float)
    O = market.open.reindex(index=dates, columns=tickers).to_numpy(dtype=float)
    C = market.close.reindex(index=dates, columns=tickers).to_numpy(dtype=float)
    V = market.vol.reindex(index=dates, columns=tickers).to_numpy(dtype=float)
    A = market.atr.reindex(index=dates, columns=tickers).to_numpy(dtype=float)
    mult = regime.multiplier.reindex(dates).to_numpy(dtype=float)
    block = regime.block.reindex(dates).fillna(True).to_numpy(dtype=bool)
    kill = regime.kill.reindex(dates).fillna(True).to_numpy(dtype=bool)
    sector_of = {t: normalize_sector(market.sectors.get(t)) for t in tickers}

    def _fin(x: float) -> bool:
        return x is not None and math.isfinite(x)

    cash = float(starting_equity)
    pos: Dict[int, Dict[str, Any]] = {}
    last_close: Dict[int, float] = {}
    cooldown_until: Dict[int, pd.Timestamp] = {}
    pending_sells: Dict[int, str] = {}
    pending_buys: List[Tuple[int, float, float]] = []  # (ticker idx, weight, atr at decision)
    counters = {k: 0 for k in ("entries", "exits_risk_reduce", "exits_stop_atr", "rejected_cash",
                               "skipped_entry_cap", "skipped_sector_cap", "missed_open_buy",
                               "missed_open_sell", "skipped_cooldown", "blocked_regime_days",
                               "blocked_kill_days", "stop_skipped_price_ratio", "stop_skipped_no_atr")}
    trades: List[Dict[str, Any]] = []
    rec: List[Dict[str, Any]] = []
    equity_prev = cash

    for i, d in enumerate(dates):
        entries_today = 0
        exits_today = 0
        traded_notional = 0.0
        if i > 0:
            # ---- fills at today's open: sells (URGENT) first, then buys ----
            for j, reason in list(pending_sells.items()):
                o = O[i, j]
                if not (_fin(o) and o > 0):
                    counters["missed_open_sell"] += 1
                    continue  # retried next session
                p = pos.pop(j)
                sh = p["shares"]
                fee = cm.calculate_cost("sell", sh, o)["total_dollars"]
                cash += sh * o - fee
                traded_notional += sh * o
                exits_today += 1
                counters["exits_stop_atr" if reason == "stop_atr" else "exits_risk_reduce"] += 1
                trades.append({"symbol": tickers[j], "entry_date": p["entry_date"], "entry_price": p["entry_price"],
                               "exit_date": d, "exit_price": o, "reason": reason, "shares": sh,
                               "pnl": sh * (o - p["entry_price"]) - fee - p["entry_fee"]})
                if reason == "stop_atr" and spec.cooldown_days > 0:
                    cooldown_until[j] = d + pd.Timedelta(days=int(spec.cooldown_days))
                del pending_sells[j]
                last_close.pop(j, None)
            mark = cash
            for j, p in pos.items():
                px = O[i, j] if _fin(O[i, j]) and O[i, j] > 0 else last_close.get(j, p["entry_price"])
                mark += p["shares"] * px
            equity_open = mark
            sector_count: Dict[str, int] = {}
            for j in pos:
                sector_count[sector_of[tickers[j]]] = sector_count.get(sector_of[tickers[j]], 0) + 1
            for j, w, atr_entry in pending_buys:
                if j in pos:
                    continue
                if spec.entry_cap and entries_today >= spec.entry_cap:
                    counters["skipped_entry_cap"] += 1
                    continue
                sec = sector_of[tickers[j]]
                if spec.sector_cap and sector_count.get(sec, 0) >= spec.sector_cap:
                    counters["skipped_sector_cap"] += 1
                    continue
                o = O[i, j]
                if not (_fin(o) and o > 0):
                    counters["missed_open_buy"] += 1
                    continue
                qty = w * equity_open / o
                if not (qty > 0):
                    continue
                fee = cm.calculate_cost("buy", qty, o)["total_dollars"]
                if not (cash >= qty * o + fee):
                    counters["rejected_cash"] += 1
                    continue
                cash -= qty * o + fee
                traded_notional += qty * o
                pos[j] = {"shares": qty, "entry_price": o, "entry_atr": atr_entry, "entry_date": d,
                          "entry_fee": fee}
                entries_today += 1
                counters["entries"] += 1
                sector_count[sec] = sector_count.get(sec, 0) + 1
            pending_buys = []

        # ---- mark at today's close ----
        for j in pos:
            if _fin(C[i, j]) and C[i, j] > 0:
                last_close[j] = C[i, j]
        invested = sum(p["shares"] * last_close.get(j, p["entry_price"]) for j, p in pos.items())
        equity = cash + invested
        ret = 0.0 if i == 0 else (equity / equity_prev - 1.0 if equity_prev > 0 else float("nan"))
        rec.append({"date": d, "equity": equity, "cash": cash, "invested": invested,
                    "exposure": invested / equity if equity > 0 else float("nan"),
                    "n_positions": len(pos), "entries": entries_today, "exits": exits_today,
                    "turnover": traded_notional / equity_prev if equity_prev > 0 else float("nan"),
                    "return": ret, "blocked": bool(block[i]), "kill": bool(kill[i])})
        equity_prev = equity
        if i == len(dates) - 1:
            break

        # ---- decisions at today's close, for tomorrow's open ----
        for j, p in pos.items():
            if j in pending_sells:
                continue
            s = S[i, j]
            if _fin(s) and s < RISK_REDUCE_THRESHOLD:
                pending_sells[j] = "risk_reduce"
                continue
            if spec.atr_stop_multiple > 0:
                c = C[i, j]
                if not (_fin(c) and c > 0):
                    continue
                ratio = c / p["entry_price"]
                if ratio < STOP_MIN_PRICE_RATIO or ratio > STOP_MAX_PRICE_RATIO:
                    counters["stop_skipped_price_ratio"] += 1
                    continue
                atr = p["entry_atr"] if _fin(p["entry_atr"]) and p["entry_atr"] > 0 else A[i, j]
                if not (_fin(atr) and atr > 0):
                    counters["stop_skipped_no_atr"] += 1
                    continue
                if c <= p["entry_price"] - spec.atr_stop_multiple * atr:
                    pending_sells[j] = "stop_atr"

        if block[i]:
            counters["blocked_regime_days"] += 1
        if kill[i]:
            counters["blocked_kill_days"] += 1
        m = mult[i]
        # Weights for every universe name priced today (production sizes and
        # gross-caps the whole dashboard, whatever its signal).
        raw_w = np.full(len(tickers), np.nan)
        for j in range(len(tickers)):
            if not (_fin(C[i, j]) and C[i, j] > 0):
                continue
            vt = volatility_target_weight(V[i, j] if _fin(V[i, j]) else float("nan"),
                                          target_vol=vol_target, max_leverage=max_leverage)
            w = vt * m
            if _fin(w):
                raw_w[j] = min(max(w, 0.0), max_position_weight)
        gross = float(np.nansum(np.abs(raw_w)))
        scale = min(1.0, max_portfolio_gross / gross) if gross >= 1e-12 else 1.0
        weights = raw_w * scale
        if block[i] or kill[i]:
            continue
        next_day = dates[i + 1]
        cands = []
        for j in range(len(tickers)):
            s = S[i, j]
            if not (_fin(s) and s >= BUY_SCORE_THRESHOLD) or j in pos or j in pending_sells:
                continue
            w = weights[j]
            if not (_fin(w) and w > 0):
                continue
            until = cooldown_until.get(j)
            if until is not None and next_day <= until:
                counters["skipped_cooldown"] += 1
                continue
            cands.append((j, float(w), float(A[i, j]) if _fin(A[i, j]) else float("nan")))
        if spec.entry_cap or spec.sector_cap:
            cands.sort(key=lambda c: (-c[1], neutral_tiebreak(next_day, tickers[c[0]]), tickers[c[0]]))
        else:
            cands.sort(key=lambda c: (neutral_tiebreak(next_day, tickers[c[0]]), tickers[c[0]]))
        pending_buys = cands

    daily = pd.DataFrame(rec).set_index("date")
    return SimResult(returns=daily["return"].astype(float), daily=daily, trades=trades, counters=counters)


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------

def _max_drawdown(returns: pd.Series) -> float:
    r = pd.Series(returns).fillna(0.0)
    if r.empty:
        return float("nan")
    eq = (1.0 + r).cumprod()
    peak = eq.cummax()
    return float((1.0 - eq / peak).max())


def window_results(sim: SimResult, windows=DIAGNOSTIC_WINDOWS) -> Dict[str, Any]:
    """Per requested window: covered / partial / not covered, and on the
    covered dates the compounded return, max drawdown, mean exposure and
    entry count. Coverage is stated, never padded."""
    daily = sim.daily
    out: Dict[str, Any] = {}
    if daily.empty:
        return {name: {"coverage": "not covered"} for name, _, _ in windows}
    first, last = daily.index[0], daily.index[-1]
    for name, a, b in windows:
        a_ts, b_ts = pd.Timestamp(a), pd.Timestamp(b)
        sub = daily[(daily.index >= a_ts) & (daily.index <= b_ts)]
        if sub.empty:
            out[name] = {"coverage": "not covered", "data_span": [str(first.date()), str(last.date())]}
            continue
        full = first <= a_ts + pd.Timedelta(days=5) and last >= b_ts - pd.Timedelta(days=5)
        out[name] = {
            "coverage": "covered" if full else f"partial ({sub.index[0].date()}..{sub.index[-1].date()})",
            "total_return": float((1.0 + sub["return"].fillna(0.0)).prod() - 1.0),
            "max_drawdown": _max_drawdown(sub["return"]),
            "mean_exposure": float(sub["exposure"].mean()),
            "entries": int(sub["entries"].sum()),
        }
    return out


def trading_diagnostics(sim: SimResult) -> Dict[str, Any]:
    daily = sim.daily
    entries = daily["entries"] if not daily.empty else pd.Series(dtype=float)
    total = int(entries.sum()) if len(entries) else 0
    entry_days = entries[entries > 0]
    pnl = [t["pnl"] for t in sim.trades]
    return {
        "n_days": int(len(daily)),
        "exposure_pct_mean": float(daily["exposure"].mean() * 100.0) if len(daily) else None,
        "days_with_positions_pct": float((daily["n_positions"] > 0).mean() * 100.0) if len(daily) else None,
        "entries_total": total,
        "entries_per_day_mean": float(entries.mean()) if len(entries) else None,
        "entries_per_entry_day_mean": float(entry_days.mean()) if len(entry_days) else None,
        "entries_per_day_max": int(entries.max()) if len(entries) else None,
        "top_day_entry_share": float(entries.max() / total) if total else None,
        "mean_daily_turnover": float(daily["turnover"].mean()) if len(daily) else None,
        "closed_trades": len(sim.trades),
        "closed_trade_win_rate": float(np.mean([p > 0 for p in pnl])) if pnl else None,
        "counters": dict(sim.counters),
    }


def regime_diagnostics(regime: RegimeInputs, pit: Optional[pd.DataFrame], spec: VariantSpec,
                       cell: Optional[Tuple[float, int]]) -> Dict[str, Any]:
    """Flips per year (dominant-label changes and gate open/close changes),
    the labels_ambiguous rate, and the relabel rate: the share of refits after
    which the same date's dominant label differs from the outgoing fit's."""
    from validation.pit_hmm_regime import cal_column

    out: Dict[str, Any] = {}
    idx = regime.block.index
    years = (idx[-1] - idx[0]).days / 365.25 if len(idx) > 1 else float("nan")
    gate = regime.block.astype(bool)
    gate_flips = int((gate != gate.shift()).iloc[1:].sum()) if len(gate) > 1 else 0
    out["gate_flips_per_year"] = gate_flips / years if years and years > 0 else None
    out["gate_blocked_pct"] = float(gate.mean() * 100.0) if len(gate) else None
    if regime.label is not None and spec.regime in ("raw", "calibrated"):
        lab = regime.label.dropna().astype(str)
        flips = int((lab != lab.shift()).iloc[1:].sum()) if len(lab) > 1 else 0
        out["label_flips_per_year"] = flips / years if years and years > 0 else None
    if pit is not None and spec.regime in ("raw", "calibrated"):
        sub = pit.reindex(idx)
        ok = sub["status"] == "ok"
        out["reading_available_pct"] = float(ok.mean() * 100.0)
        refits = sub[(sub["refit"] == True) & ok]  # noqa: E712
        if spec.regime == "raw":
            pre, post = refits["raw_label_pre_refit"], refits["raw_label"]
        else:
            t, k = cell
            pre, post = refits[cal_column(t, k, "label_pre_refit")], refits[cal_column(t, k, "label")]
            amb = sub.loc[ok, cal_column(t, k, "ambiguous")]
            out["labels_ambiguous_rate"] = float((amb == True).mean()) if len(amb) else None  # noqa: E712
        both = pre.notna() & post.notna()
        out["refits"] = int(len(refits))
        out["relabel_rate"] = float((pre[both] != post[both]).mean()) if both.any() else None
    return out
