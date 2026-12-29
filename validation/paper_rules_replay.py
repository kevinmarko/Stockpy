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
  Scores are rounded first, as live does (``int(round(raw))``;
  ``rounded_scores``), so 54.51 is a BUY and 34.99 a HOLD.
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
  the vol-target fallback weight, as stated in the PR C brief. Since
  2026-11-23 the live fallback is also capped at ``KELLY_CAP`` and ramped by
  ``n / MIN_TRADES_REQUIRED`` (``sizing/vol_target.py::
  cold_start_vol_target_weight``); this replay models neither, so its
  per-name weights (and the recorded variant results) overstate live
  cold-start sizing for names with vol below ``VOL_TARGET / KELLY_CAP``.
* **Regime**: the multiplier scales the weight (NaN -> size 0, as
  ``sizing/position_sizer.py`` does); the risk gate's ``hmm_regime`` check
  blocks new entries when risk-off > ``HMM_RISK_OFF_BLOCK_THRESHOLD`` (a None
  reading passes the gate, as live); the kill switch uses the same reading for
  its RECESSION agreement. The macro DTO behind the kill switch and N's VIX
  are taken one session back (``macro_lag_sessions``, FRED publication lag,
  the same lag the PIT HMM series applies). The risk gate's
  ``portfolio_heat`` (adverse unrealized P&L / equity > MAX_PORTFOLIO_HEAT)
  and ``daily_loss_limit`` (day's P&L < -DAILY_LOSS_LIMIT_PCT) BUY blocks are
  modelled at the daily decision; the correlation check is inert live (no
  returns frame) and is skipped. NOT MODELLED: the RISK ON -> NEUTRAL downgrade
  changes ``market_regime`` and hence ``macro_regime``'s score; the panel is
  scored once with ``hmm_risk_on_probability=None``, so the replay's scores are
  the rules-only scores for every variant (live V0/V1 would score some RISK ON
  days a little lower).
* **Timing**: decisions use data <= close of day t and fill at the OPEN of the
  next session (t+1); a position is marked at each close. No same-bar
  lookahead. RISK REDUCE and the stop are checked on daily closes (live: hourly
  cycles on quotes).
* **Sector cap counting** follows live: positions open at cycle start count,
  including one whose exit is queued that cycle.
* **Dividends**: prices are dividend-adjusted, but the paper ledger credits no
  dividends (``PaperAccountStore`` / ``FMPPaperBroker`` have no dividend
  handling), so the replay overstates ledger returns by about the dividend
  yield. Survivorship: ``SURVIVORSHIP_NOTE``. Full list: ``FIDELITY_NOTES``.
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
per sector (unknown sector is its own capped bucket); V3R = V0's raw HMM +
the same caps and stop as V3 (PR B's controls without the calibration flag,
which the operator can enable separately); V3 = V2 + 2.5 x ATR14
stop (entry ATR, current ATR as fallback; skipped when price/entry is outside
0.5-2.0) with a 5-calendar-day re-entry cooldown after a stop; N = naive gate
(SPY > SMA200 and VIX < 25, multiplier 1.0); NONE = no regime input at all.
V0X = V0 + the 20-day run-up filter and V3RX = V3R + the same filter (added
2026-11-20, after the first 7-variant result (#1233) was published, so NOT
pre-registered in the strict sense; the 0.10 ceiling was fixed in the plan before
that result was seen, and the 7-trial PASS stays the published verdict):
a BUY is skipped when its 20-trading-day run-up (``RUNUP_LOOKBACK_SESSIONS``,
the live dashboard's ``ROC_20``; ``compute_runup_20d``) is above
``MAX_RUNUP_20D`` = 0.10; an equal value passes; a NaN / infinite run-up skips
the BUY as unavailable (never read as 0). 0.10 is a round convention declared
up front, NOT fitted to the 23 live trades the known-issue write-up studied
(``docs/known_issues/paper_pipeline_losses_regime_flip_entries_2026_11.md``);
the live flag is ``PAPER_PIPELINE_MAX_RUNUP_20D`` (on at 0.10 since #1249).
V3X = V3 + the same filter (added 2026-11-21, after the 9-variant result
(#1251), so NOT pre-registered either): it is the combination the live
defaults have run since #1249 (calibrated HMM + 3/day + 2/sector + 2.5 x ATR
stop + 0.10 run-up), added so the configuration that trades has its own
replay. Every input was fixed before any result -- the 0.10 ceiling on
2026-11-20, the caps / stop / calibration grid unchanged -- and it was chosen
because it ships, not for how it performed; it counts as a tenth trial.
The entry-cap, sector-cap and stop mechanics mirror PR B (#1224,
``execution/paper_entry_rules.py``): the sector buckets and the stop's
price-ratio guard are imported from it; the cap sizes (3, 2), the 2.5 multiple
and the 5-day cooldown are this study's pre-registered values (PR B's settings
default to off). ``neutral_tiebreak`` builds PR B's exact key
(``"<date>|<SYMBOL>"``) from a session date instead of a wall-clock time.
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

# PR B's live mechanics (execution/paper_entry_rules.py): one definition.
from execution.paper_entry_rules import (  # noqa: E402,F401 -- UNKNOWN_SECTOR re-exported
    STOP_MAX_PRICE_RATIO,
    STOP_MIN_PRICE_RATIO,
    UNKNOWN_SECTOR,
    normalize_sector,
)

# This study's pre-registered values (the PR C brief; PR B's settings default off).
ATR_STOP_MULTIPLE = 2.5
STOP_REENTRY_COOLDOWN_DAYS = 5
MAX_NEW_ENTRIES_PER_DAY = 3
MAX_POSITIONS_PER_SECTOR = 2
# V0X / V3RX: the 20-day run-up ceiling. A pre-declared round convention
# (2026-11-20, fixed in the plan before the first family result was seen,
# but added to the family after it), NOT fitted to the 23 live
# trades whose run-up correlated -0.66 with their result.
MAX_RUNUP_20D = 0.10
RUNUP_LOOKBACK_SESSIONS = 20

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
CALIBRATION_MIN_BUCKET_OBS = 30
CALIBRATION_MIN_POPULATED_BUCKETS = 3
CALIBRATION_MIN_KENDALL_TAU = 0.8
# Trials behind the family's selection: the nine variants plus the five grid
# cells V1's calibration searched but did not use (a researcher degree of
# freedom, counted even though the search used no returns and even when V1
# falls back to the shipped default). V0X and V3RX (the run-up filter, added
# 2026-11-20, after the 7-variant result) took the variants from 7 to 9 and the
# effective trials from 12 to 14; V3X (the live defaults since #1249, added
# 2026-11-21 after the 9-variant result) takes them to 10 and 15. Every
# variant's DSR deflates for all of them.
GRID_EXTRA_TRIALS = 5
N_VARIANTS = 10
EFFECTIVE_TRIALS = N_VARIANTS + GRID_EXTRA_TRIALS
OOS_START = CALIBRATION_CUTOFF  # V1-V3 out-of-sample relative to the (T, k) choice


@dataclass(frozen=True)
class VariantSpec:
    key: str
    strategy_id: str
    regime: str  # "raw" | "calibrated" | "naive" | "none"
    entry_cap: int = 0
    sector_cap: int = 0
    atr_stop_multiple: float = 0.0
    cooldown_days: int = 0
    # 20-day run-up ceiling for new BUYs (0 = off). See ``compute_runup_20d``.
    max_runup_20d: float = 0.0
    description: str = ""


VARIANTS: Dict[str, VariantSpec] = {
    "V0": VariantSpec("V0", "paper_rules_v0_hmm_raw", "raw",
                      description="Raw HMM P(bull) multiplier + gate (today's live rules)"),
    "V0X": VariantSpec("V0X", "paper_rules_v0x_hmm_raw_runup", "raw",
                       max_runup_20d=MAX_RUNUP_20D,
                       description="V0 + skip BUYs whose 20-day run-up (ROC_20) is above 0.10"),
    "V1": VariantSpec("V1", "paper_rules_v1_hmm_calibrated", "calibrated",
                      description="Calibrated HMM measure (T, k chosen on pre-2025 calibration)"),
    "V2": VariantSpec("V2", "paper_rules_v2_caps", "calibrated",
                      entry_cap=MAX_NEW_ENTRIES_PER_DAY, sector_cap=MAX_POSITIONS_PER_SECTOR,
                      description="V1 + 3 new entries/day + 2 positions/sector"),
    "V3": VariantSpec("V3", "paper_rules_v3_caps_stop", "calibrated",
                      entry_cap=MAX_NEW_ENTRIES_PER_DAY, sector_cap=MAX_POSITIONS_PER_SECTOR,
                      atr_stop_multiple=ATR_STOP_MULTIPLE, cooldown_days=STOP_REENTRY_COOLDOWN_DAYS,
                      description="V2 + 2.5x ATR14 stop, 5-day re-entry cooldown"),
    "V3X": VariantSpec("V3X", "paper_rules_v3x_caps_stop_runup", "calibrated",
                       entry_cap=MAX_NEW_ENTRIES_PER_DAY, sector_cap=MAX_POSITIONS_PER_SECTOR,
                       atr_stop_multiple=ATR_STOP_MULTIPLE, cooldown_days=STOP_REENTRY_COOLDOWN_DAYS,
                       max_runup_20d=MAX_RUNUP_20D,
                       description="V3 + skip BUYs whose 20-day run-up (ROC_20) is above 0.10 "
                                   "(the live defaults since #1249)"),
    "V3R": VariantSpec("V3R", "paper_rules_v3r_raw_caps_stop", "raw",
                       entry_cap=MAX_NEW_ENTRIES_PER_DAY, sector_cap=MAX_POSITIONS_PER_SECTOR,
                       atr_stop_multiple=ATR_STOP_MULTIPLE, cooldown_days=STOP_REENTRY_COOLDOWN_DAYS,
                       description="V0 (raw HMM) + 3 entries/day + 2/sector + 2.5x ATR14 stop, 5-day cooldown"),
    "V3RX": VariantSpec("V3RX", "paper_rules_v3rx_raw_caps_stop_runup", "raw",
                        entry_cap=MAX_NEW_ENTRIES_PER_DAY, sector_cap=MAX_POSITIONS_PER_SECTOR,
                        atr_stop_multiple=ATR_STOP_MULTIPLE, cooldown_days=STOP_REENTRY_COOLDOWN_DAYS,
                        max_runup_20d=MAX_RUNUP_20D,
                        description="V3R + skip BUYs whose 20-day run-up (ROC_20) is above 0.10"),
    "N": VariantSpec("N", "paper_rules_naive_sma200_vix", "naive",
                     description="Naive gate: SPY > SMA200 and VIX < 25; multiplier 1.0"),
    "NONE": VariantSpec("NONE", "paper_rules_no_regime", "none",
                        description="No regime gate; multiplier 1.0 (reference)"),
}
FAMILY_STRATEGY_ID = "paper_rules_family"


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
    macro_lag_sessions: Optional[int] = None,
    calendar: Optional[pd.DatetimeIndex] = None,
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

    FRED publication lag: the macro DTO behind the kill switch and N's VIX are
    taken as of the session ``macro_lag_sessions`` sessions before each date
    on ``calendar`` (default: the DTO dates), the same lag the PIT HMM series
    applies (``pit_hmm_regime.DEFAULT_MACRO_LAG_SESSIONS`` when None). SPY's
    own close (the SMA200 test) is known at t's close and is not lagged.
    """
    from validation.pit_hmm_regime import DEFAULT_MACRO_LAG_SESSIONS, cal_column

    dates = pd.DatetimeIndex(dates)
    lag = DEFAULT_MACRO_LAG_SESSIONS if macro_lag_sessions is None else int(macro_lag_sessions)
    cal = pd.DatetimeIndex(sorted(macro_dtos)) if calendar is None else pd.DatetimeIndex(calendar)
    macro_asof = lagged_sessions(dates, cal, lag)
    dto_at = {d: (macro_dtos.get(m) if not pd.isna(m) else None) for d, m in zip(dates, macro_asof)}
    kill_rules = pd.Series([_kill_with_hmm(dto_at[d], None) for d in dates], index=dates)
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
        kill = pd.Series([_kill_with_hmm(dto_at[d], p.get(d)) for d in dates], index=dates)
        return RegimeInputs(multiplier=p, block=block, kill=kill, reading=p, label=label)
    if spec.regime == "naive":
        if spy_close is None or vix is None:
            raise ValueError("N: the naive gate needs SPY closes and VIX")
        spy = pd.Series(spy_close).astype(float)
        sma = spy.rolling(NAIVE_SMA_WINDOW).mean()
        trend = (spy > sma).reindex(dates).fillna(False).astype(bool)
        vix_lagged = _asof(vix, pd.DatetimeIndex(macro_asof))
        vix_ok = pd.Series((vix_lagged < NAIVE_VIX_MAX).to_numpy(), index=dates)
        ok = (trend & vix_ok).astype(bool)
        return RegimeInputs(multiplier=pd.Series(1.0, index=dates), block=~ok, kill=kill_rules)
    if spec.regime == "none":
        return RegimeInputs(multiplier=pd.Series(1.0, index=dates),
                            block=pd.Series(False, index=dates), kill=kill_rules)
    raise ValueError(f"unknown regime kind {spec.regime!r}")


def lagged_sessions(dates: pd.DatetimeIndex, calendar: pd.DatetimeIndex, lag: int) -> pd.DatetimeIndex:
    """For each date, the ``calendar`` session ``lag`` sessions before the last
    calendar session <= that date (NaT when the calendar does not reach back
    that far)."""
    if lag < 0:
        raise ValueError("lag must be >= 0")
    cal = pd.DatetimeIndex(calendar).sort_values()
    pos = cal.searchsorted(pd.DatetimeIndex(dates), side="right") - 1 - int(lag)
    vals = [cal[p] if p >= 0 else pd.NaT for p in pos]
    return pd.DatetimeIndex(vals)


def _asof(series: pd.Series, index: pd.DatetimeIndex) -> pd.Series:
    """Last observation dated <= each index date (no forward fill past a gap
    longer than the series itself has)."""
    s = pd.Series(series).dropna().sort_index()
    if s.empty:
        return pd.Series(np.nan, index=index)
    index = pd.DatetimeIndex(index)
    pos = s.index.searchsorted(index, side="right") - 1
    vals = np.where(pos >= 0, s.to_numpy(dtype=float)[np.clip(pos, 0, None)], np.nan)
    vals = np.where(pd.isna(index), np.nan, vals)
    return pd.Series(vals, index=index)


# ---------------------------------------------------------------------------
# V1 calibration choice (data before CALIBRATION_CUTOFF only)
# ---------------------------------------------------------------------------

def resolve_calibration_cell(calibration: Mapping[str, Any],
                             shipped: Tuple[float, int]) -> Dict[str, Any]:
    """V1's cell: the grid cell that passed :func:`select_calibration_cell`, or,
    when none passed, the flag's SHIPPED defaults (``HMM_CALIBRATION_TEMPERATURE``,
    ``HMM_CALIBRATION_SMOOTHING_SESSIONS``), so V1 measures the flag as it would
    actually be turned on. The returned ``calibration_test`` record says which
    happened; a failed test means the calibrated risk score was NOT shown to be
    monotone with forward SPY drawdowns, and the docs must say so."""
    sel = calibration.get("selected")
    if sel is not None:
        cell = (float(sel["T"]), int(sel["k"]))
        return {"cell": cell, "calibration_test": {
            "passed": True, "reason": None, "cell_used": "grid_selected",
            "cell": {"T": cell[0], "k": cell[1]}}}
    cell = (float(shipped[0]), int(shipped[1]))
    return {"cell": cell, "calibration_test": {
        "passed": False, "reason": calibration.get("reason"), "cell_used": "shipped_default",
        "cell": {"T": cell[0], "k": cell[1]},
        "statement": ("No grid cell passed the pre-registered calibration test, so V1/V2/V3 use the "
                      "flag's shipped defaults. The calibrated risk score was NOT shown to be "
                      "monotone with forward 20-session SPY drawdowns on pre-2025 data.")}}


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
    min_populated_buckets: int = CALIBRATION_MIN_POPULATED_BUCKETS,
    min_tau: float = CALIBRATION_MIN_KENDALL_TAU,
) -> Dict[str, Any]:
    """Pre-registered (T, k) choice for V1.

    For each cell: bucket every reading dated t (whose forward window ends
    before ``cutoff``) by its calibrated risk score into ``edges`` (the last
    bucket closed on the right), take the mean forward ``horizon``-session SPY
    max drawdown per bucket with at least ``min_bucket_obs`` readings, and
    score monotonicity as Kendall's tau between bucket order and that mean
    (1.0 = strictly rising risk -> rising drawdown). A cell is ``monotone``
    only when at least ``min_populated_buckets`` (3) buckets each hold
    ``min_bucket_obs`` (30) readings, their means never fall, AND tau >=
    ``min_tau`` (0.8). Two populated buckets are not enough: with saturated
    posteriors (only the end buckets populated) any 2-point comparison would
    pass. The choice is the monotone cell with the highest tau, ties to
    the smallest T then k. No monotone cell -> ``selected`` None; then
    :func:`resolve_calibration_cell` makes V1/V2/V3 use the flag's SHIPPED
    defaults (never a hand-picked grid cell) and records the failed test.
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
        stats["populated_buckets"] = len(means)
        if len(means) >= 2:
            stats["kendall_tau"] = _kendall_tau(orders, means)
        if len(means) < min_populated_buckets:
            stats["reason"] = f"fewer_than_{min_populated_buckets}_populated_buckets"
        elif not all(np.diff(means) >= 0.0):
            stats["reason"] = "bucket_means_fall"
        elif stats["kendall_tau"] < min_tau:
            stats["reason"] = f"kendall_tau_below_{min_tau}"
        else:
            stats["monotone"] = True
        grid.append(stats)
    eligible = [g for g in grid if g["monotone"] and g["kendall_tau"] is not None]
    selected = None
    if eligible:
        best = max(g["kendall_tau"] for g in eligible)
        winners = sorted((g for g in eligible if g["kendall_tau"] == best), key=lambda g: (g["T"], g["k"]))
        selected = (winners[0]["T"], winners[0]["k"])
    return {
        "cutoff": cutoff, "horizon_sessions": horizon, "bucket_edges": edges,
        "min_bucket_obs": min_bucket_obs, "min_populated_buckets": min_populated_buckets,
        "min_kendall_tau": min_tau, "n_usable_dates": int(len(usable_dates)),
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
    # 20-day run-up per (decision date, ticker); ``compute_runup_20d``. None
    # derives it from ``close`` (callers whose ``close`` starts after a
    # warm-up should pass it computed on the full history, as
    # scripts/refresh_validations.py does, or the first 21 rows are NaN and
    # those BUYs are skipped as unavailable).
    runup_20d: Optional[pd.DataFrame] = None
    # True where a name may be BOUGHT, per (decision date, ticker): the
    # dollar-volume floor (validation/liquidity_floor.py). None = no floor. A
    # missing ticker or date is False. Exits never read it.
    eligible: Optional[pd.DataFrame] = None

    def __post_init__(self) -> None:
        if self.runup_20d is None:
            self.runup_20d = compute_runup_20d(self.close)


def compute_runup_20d(close: pd.DataFrame, index: Optional[pd.DatetimeIndex] = None,
                      lookback: int = RUNUP_LOOKBACK_SESSIONS) -> pd.DataFrame:
    """The live dashboard's ``ROC_20`` (``processing_engine.py``:
    ``Close.shift(1) / Close.shift(21) - 1``) per ticker, computed on each
    ticker's own non-missing close rows (live computes it on the symbol's own
    bars), then aligned to ``index`` (default: ``close``'s index).

    Alignment: the replay's decision row is day i (the score panel's row i
    uses data through the close of day i; the fill is at the open of i+1),
    and the live filter reads ``ROC_20`` from the SAME dashboard row as the
    score. So the value at row i is that formula on row i,
    ``C[i-1] / C[i-21] - 1``: closes up to day i-1 only, exactly what live
    reads beside the score, and therefore causal (a close after day i can
    never change it; ``tests/test_paper_rules_replay.py`` perturbs the future
    to prove it). The un-shifted ``C[i] / C[i-20] - 1`` would also be causal
    but would NOT equal the live dashboard's number on that row.

    Fewer than 21 earlier rows, or a non-positive / missing close, gives NaN
    (the BUY is then skipped as unavailable, never treated as 0).
    """
    close = pd.DataFrame(close)
    idx = pd.DatetimeIndex(close.index if index is None else index)
    out: Dict[Any, pd.Series] = {}
    for t in close.columns:
        c = pd.to_numeric(close[t], errors="coerce").astype(float)
        c = c[np.isfinite(c.to_numpy()) & (c.to_numpy() > 0)].sort_index()
        roc = c.shift(1) / c.shift(lookback + 1) - 1.0
        out[t] = roc.reindex(idx)
    return pd.DataFrame(out, index=idx, columns=list(close.columns))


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


def rounded_scores(scores: np.ndarray) -> np.ndarray:
    """Live rounding (``final_score = int(round(final_score_raw))``): Python's
    ``round`` and ``np.rint`` both round half to even on the exact double, so
    they agree; NaN stays NaN (no score)."""
    a = np.asarray(scores, dtype=float)
    return np.where(np.isfinite(a), np.rint(a), np.nan)


@dataclass
class SimResult:
    returns: pd.Series
    daily: pd.DataFrame
    trades: List[Dict[str, Any]]
    counters: Dict[str, int]
    # Positions still open on the last replay date (not in ``trades``): symbol,
    # entry date / price / ATR / fee, shares and the last close used to mark
    # them. Disclosure for ``validation/paper_rules_tail_attribution.py``; no
    # metric reads it, and it never changes ``returns`` / ``trades``.
    open_at_end: List[Dict[str, Any]] = field(default_factory=list)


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
    max_portfolio_heat: Optional[float] = None,
    daily_loss_limit_pct: Optional[float] = None,
) -> SimResult:
    """Day-by-day replay. Decisions at close of day i fill at the open of day
    i+1; equity is marked at each close; ``returns`` is close-to-close equity
    return net of TieredCostModel fill costs (0.0 on the first date).

    Scores are rounded like live (``int(round(score))``,
    ``strategy_engine.py``) before the 55 / 35 comparisons.

    Risk-gate BUY blocks that bind for main_pipeline (``execution/risk_gate.py``),
    evaluated with the decision (close of day i) marks:
    * ``max_portfolio_heat`` -- sum of open positions' adverse unrealized P&L
      / equity above it blocks new entries (``portfolio_heat_check``);
    * ``daily_loss_limit_pct`` -- equity at day i's close vs. its start-of-day
      equity (marked at day i's open, before that day's fills) below
      ``-limit`` blocks new entries (``daily_loss_limit_check``). Live checks
      both hourly, so a loss blocks that day's later cycles; here it blocks the
      entries decided at that day's close.
    None turns a check off (tests). The correlation check is inert live (no
    returns frame is passed) and is not modelled.
    """
    from execution.cost_model import TieredCostModel
    from sizing.vol_target import volatility_target_weight

    cm = cost_model or TieredCostModel()
    dates = pd.DatetimeIndex(market.scores.index)
    tickers = list(market.scores.columns)
    S = rounded_scores(market.scores.reindex(index=dates, columns=tickers).to_numpy(dtype=float))
    O = market.open.reindex(index=dates, columns=tickers).to_numpy(dtype=float)
    C = market.close.reindex(index=dates, columns=tickers).to_numpy(dtype=float)
    V = market.vol.reindex(index=dates, columns=tickers).to_numpy(dtype=float)
    A = market.atr.reindex(index=dates, columns=tickers).to_numpy(dtype=float)
    max_runup = float(spec.max_runup_20d)
    if not (math.isfinite(max_runup) and max_runup >= 0.0):
        raise ValueError(f"max_runup_20d must be finite and >= 0 (0 = off), got {spec.max_runup_20d!r}")
    if max_runup > 0.0:
        if market.runup_20d is None:  # pragma: no cover - __post_init__ always sets it
            raise ValueError("max_runup_20d is set but the market has no runup_20d frame")
        R = market.runup_20d.reindex(index=dates, columns=tickers).to_numpy(dtype=float)
    else:
        R = None  # filter off: the run-up is never read (V0 stays byte-identical)
    mult = regime.multiplier.reindex(dates).to_numpy(dtype=float)
    block = regime.block.reindex(dates).fillna(True).to_numpy(dtype=bool)
    kill = regime.kill.reindex(dates).fillna(True).to_numpy(dtype=bool)
    sector_of = {t: normalize_sector(market.sectors.get(t)) for t in tickers}
    E = (None if market.eligible is None else
         market.eligible.reindex(index=dates, columns=tickers, fill_value=False).to_numpy(dtype=bool))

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
                               "blocked_kill_days", "blocked_heat_days", "blocked_daily_loss_days",
                               "stop_skipped_price_ratio", "stop_skipped_no_atr",
                               # Disclosure (backlog F3, after #1439): the subset of the guard's
                               # skips where the low side blocked a stop the multiple would have
                               # fired. The position is still held; nothing else changes.
                               "stop_guard_blocked_days", "stop_guard_blocked_positions",
                               "skipped_runup", "skipped_runup_unavailable", "skipped_thin",
                               "held_score_missing_position_days", "held_at_end_score_missing")}
    trades: List[Dict[str, Any]] = []
    rec: List[Dict[str, Any]] = []
    equity_prev = cash

    sod_equity = cash
    open_at_end: List[Dict[str, Any]] = []
    for i, d in enumerate(dates):
        entries_today = 0
        exits_today = 0
        traded_notional = 0.0
        if i > 0:
            # Start-of-day equity: today's open marks, before today's fills.
            sod_equity = cash + sum(
                p["shares"] * (O[i, j] if _fin(O[i, j]) and O[i, j] > 0 else last_close.get(j, p["entry_price"]))
                for j, p in pos.items()
            )
            # Sector counts as live builds them: open positions at cycle start,
            # INCLUDING ones whose exit is queued this cycle.
            sector_count: Dict[str, int] = {}
            for j in pos:
                sector_count[sector_of[tickers[j]]] = sector_count.get(sector_of[tickers[j]], 0) + 1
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
                               "pnl": sh * (o - p["entry_price"]) - fee - p["entry_fee"],
                               # Disclosure (tail attribution); pnl already nets both.
                               "entry_fee": p["entry_fee"], "exit_fee": fee,
                               # Disclosure: days the 50% guard blocked a stop that would have fired.
                               "guard_blocked_days": p.get("guard_blocked_days", 0),
                               "guard_min_price_ratio": p.get("guard_min_price_ratio")})
                if reason == "stop_atr" and spec.cooldown_days > 0:
                    cooldown_until[j] = d + pd.Timedelta(days=int(spec.cooldown_days))
                del pending_sells[j]
                last_close.pop(j, None)
            mark = cash
            for j, p in pos.items():
                px = O[i, j] if _fin(O[i, j]) and O[i, j] > 0 else last_close.get(j, p["entry_price"])
                mark += p["shares"] * px
            equity_open = mark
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
        adverse = sum(max(0.0, p["shares"] * (p["entry_price"] - last_close.get(j, p["entry_price"])))
                      for j, p in pos.items())
        heat = adverse / equity if equity > 0 else float("nan")
        day_pnl = equity / sod_equity - 1.0 if sod_equity > 0 else float("nan")
        finite_scores = S[i][np.isfinite(S[i])]
        buy_signals = int((finite_scores >= BUY_SCORE_THRESHOLD).sum())
        ret = 0.0 if i == 0 else (equity / equity_prev - 1.0 if equity_prev > 0 else float("nan"))
        rec.append({"date": d, "equity": equity, "cash": cash, "invested": invested,
                    "exposure": invested / equity if equity > 0 else float("nan"),
                    "n_positions": len(pos), "entries": entries_today, "exits": exits_today,
                    "turnover": traded_notional / equity_prev if equity_prev > 0 else float("nan"),
                    "return": ret, "blocked": bool(block[i]), "kill": bool(kill[i]),
                    "heat": heat, "day_pnl": day_pnl, "buy_signals": buy_signals,
                    "scored": int(len(finite_scores))})
        equity_prev = equity
        if i == len(dates) - 1:
            counters["held_at_end_score_missing"] = int(sum(1 for j in pos if not _fin(S[i, j])))
            open_at_end = [
                {"symbol": tickers[j], "entry_date": p["entry_date"], "entry_price": p["entry_price"],
                 "entry_atr": p["entry_atr"], "entry_fee": p["entry_fee"], "shares": p["shares"],
                 "last_close": last_close.get(j, p["entry_price"]), "last_date": d,
                 "guard_blocked_days": p.get("guard_blocked_days", 0),
                 "guard_min_price_ratio": p.get("guard_min_price_ratio")}
                for j, p in pos.items()
            ]
            break

        # ---- decisions at today's close, for tomorrow's open ----
        for j, p in pos.items():
            if j in pending_sells:
                continue
            s = S[i, j]
            if not _fin(s):
                # Data ended (or a gap): no score, so no RISK REDUCE exit fires.
                counters["held_score_missing_position_days"] += 1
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
                    if ratio < STOP_MIN_PRICE_RATIO:
                        g_atr = p["entry_atr"] if _fin(p["entry_atr"]) and p["entry_atr"] > 0 else A[i, j]
                        if (_fin(g_atr) and g_atr > 0
                                and c <= p["entry_price"] - spec.atr_stop_multiple * g_atr):
                            counters["stop_guard_blocked_days"] += 1
                            if not p.get("guard_blocked_days"):
                                counters["stop_guard_blocked_positions"] += 1
                            p["guard_blocked_days"] = p.get("guard_blocked_days", 0) + 1
                            prev = p.get("guard_min_price_ratio")
                            p["guard_min_price_ratio"] = ratio if prev is None else min(prev, ratio)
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
        heat_block = max_portfolio_heat is not None and _fin(heat) and heat > max_portfolio_heat
        loss_block = daily_loss_limit_pct is not None and (not _fin(day_pnl) or day_pnl < -daily_loss_limit_pct)
        if heat_block:
            counters["blocked_heat_days"] += 1
        if loss_block:
            counters["blocked_daily_loss_days"] += 1
        if block[i] or kill[i] or heat_block or loss_block:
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
            if E is not None and not E[i, j]:
                counters["skipped_thin"] += 1
                continue
            until = cooldown_until.get(j)
            if until is not None and next_day <= until:
                counters["skipped_cooldown"] += 1
                continue
            if R is not None:
                # V0X / V3RX: a hard skip before the ranking (it never takes a
                # cap slot). Above the ceiling -> skipped; equal passes; a
                # NaN / infinite run-up is unmeasured -> skipped as
                # unavailable, never read as 0 (the live rule's semantics).
                ru = R[i, j]
                if not _fin(ru):
                    counters["skipped_runup_unavailable"] += 1
                    continue
                if ru > max_runup:
                    counters["skipped_runup"] += 1
                    continue
            cands.append((j, float(w), float(A[i, j]) if _fin(A[i, j]) else float("nan")))
        if spec.entry_cap or spec.sector_cap:
            cands.sort(key=lambda c: (-c[1], neutral_tiebreak(next_day, tickers[c[0]]), tickers[c[0]]))
        else:
            cands.sort(key=lambda c: (neutral_tiebreak(next_day, tickers[c[0]]), tickers[c[0]]))
        pending_buys = cands

    daily = pd.DataFrame(rec).set_index("date")
    return SimResult(returns=daily["return"].astype(float), daily=daily, trades=trades, counters=counters,
                     open_at_end=open_at_end)


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------

def _max_drawdown(returns: pd.Series) -> float:
    r = pd.Series(returns).fillna(0.0)
    if r.empty:
        return float("nan")
    eq = (1.0 + r).cumprod()
    # The peak starts at the initial equity 1.0: a loss on the very first bar is a
    # drawdown from the starting capital (anchoring at eq[0] hid it).
    peak = eq.cummax().clip(lower=1.0)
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
        # Raw BUY-signal rate (rounded score >= 55, before the kill switch and
        # the gates), to compare with live dashboards (~15-29 BUYs per cycle
        # on the 2026-11 live universe; the replay scores 14 of 18 modules on
        # a different universe, so the scale can differ).
        "buy_signals_per_day_mean": float(daily["buy_signals"].mean()) if len(daily) else None,
        "buy_signals_per_day_median": float(daily["buy_signals"].median()) if len(daily) else None,
        "buy_signals_per_day_max": int(daily["buy_signals"].max()) if len(daily) else None,
        "buy_signal_share_of_scored_mean": (
            float((daily["buy_signals"] / daily["scored"].where(daily["scored"] > 0)).mean())
            if len(daily) else None
        ),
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


# ---------------------------------------------------------------------------
# Headline metrics and the family's selection / trial count
# ---------------------------------------------------------------------------

def headline_metrics(returns: pd.Series, start: Optional[str] = None) -> Dict[str, Any]:
    """Annualized Sharpe (``validation.metrics.sharpe_ratio``, freq 252), max
    drawdown and total return of a NET daily return series, optionally from
    ``start``. A diagnostic, not the harness's gate numbers."""
    from validation.metrics import sharpe_ratio

    r = pd.Series(returns).astype(float)
    if start is not None:
        r = r[r.index >= pd.Timestamp(start)]
    if r.empty:
        return {"n_days": 0, "sharpe": None, "max_drawdown": None, "total_return": None,
                "span": None}
    return {
        "n_days": int(len(r)),
        "span": [str(r.index[0].date()), str(r.index[-1].date())],
        "sharpe": float(sharpe_ratio(r, freq=252)),
        "max_drawdown": _max_drawdown(r),
        "total_return": float((1.0 + r.fillna(0.0)).prod() - 1.0),
    }


def active_span_metrics(returns: pd.Series) -> Dict[str, Any]:
    """How much of a replay's history the variant actually traded, and its Sharpe there.

    ``headline_metrics`` averages over the whole replay, and a variant that cannot
    trade for years (the point-in-time regime reading is unavailable, so the replay
    holds cash) has those flat days counted as evidence. This reports the span from
    the first non-zero net return to the last date: ``first_active_date``,
    ``active_days`` (days in that span), ``total_days``, ``active_share`` and the span's
    Sharpe / max drawdown / total return. A disclosure only: no gate reads it.

    Unmeasurable -> ``None`` (CONSTRAINT #4), never 0.0: no non-zero return at all
    leaves every field but ``total_days`` ``None``; the Sharpe is ``None`` unless the
    span has at least 2 days and a finite, non-degenerate Sharpe.
    """
    from validation.metrics import sharpe_ratio

    r = pd.Series(returns).astype(float)
    total_days = int(len(r))
    out: Dict[str, Any] = {"first_active_date": None, "active_days": None, "total_days": total_days,
                           "active_share": None, "sharpe": None, "max_drawdown": None,
                           "total_return": None}
    nonzero = r.fillna(0.0) != 0.0
    if total_days == 0 or not bool(nonzero.any()):
        return out
    first = nonzero.idxmax()  # first True (labels are unique dates)
    span = r.loc[first:]
    out["first_active_date"] = str(pd.Timestamp(first).date())
    out["active_days"] = int(len(span))
    out["active_share"] = float(len(span) / total_days)
    out["max_drawdown"] = _max_drawdown(span)
    out["total_return"] = float((1.0 + span.fillna(0.0)).prod() - 1.0)
    if len(span) >= 2:
        sr = float(sharpe_ratio(span, freq=252))
        out["sharpe"] = sr if np.isfinite(sr) else None
    return out


def family_selection_and_dsr(returns_by_variant: Mapping[str, pd.Series],
                             n_trials: int = EFFECTIVE_TRIALS) -> Dict[str, Any]:
    """Which variant the harness picks for ``paper_rules_family`` and every
    variant's DSR deflated for the whole family.

    The harness's full-sample selection is ``nanargmax`` of each trial's
    in-sample Sharpe; with ``turnover=0.0`` and the same full-sample returns
    that is the argmax of each variant's full-sample Sharpe here (the
    annualization factor does not change the argmax). The DSR below uses
    ``validation.metrics.deflated_sharpe_ratio`` with ``n_trials`` (10 variants
    + 5 unused calibration cells = 15), the variance of the variants'
    annualized Sharpes (the five grid cells were never simulated, so they add
    trials but no Sharpes), each variant's own skew / non-excess kurtosis and
    sample length. It is a full-sample diagnostic: the harness's own
    ``paper_rules_family`` DSR is a CPCV statistic with n_trials = 10 (one per variant).
    """
    from validation.metrics import deflated_sharpe_ratio, sharpe_ratio

    sharpes = {k: float(sharpe_ratio(pd.Series(r).astype(float), freq=252))
               for k, r in returns_by_variant.items()}
    finite = {k: v for k, v in sharpes.items() if math.isfinite(v)}
    var = float(np.var(list(finite.values()))) if finite else float("nan")
    if not math.isfinite(var) or var < 1e-12:
        var = 1e-6  # the same floor run_cpcv_evaluation applies
    per: Dict[str, Any] = {}
    for k, r in returns_by_variant.items():
        r = pd.Series(r).astype(float).dropna()
        skew = float(r.skew()) if len(r) > 2 else float("nan")
        kurt = float(r.kurtosis()) + 3.0 if len(r) > 3 else float("nan")
        sr = sharpes[k]
        ok = math.isfinite(sr) and math.isfinite(skew) and math.isfinite(kurt)
        dsr = (deflated_sharpe_ratio(sr_observed=sr, n_trials=int(n_trials), sr_variance=var,
                                     skew=skew, kurtosis=kurt, n_observations=int(len(r)), freq=252)
               if ok else float("nan"))
        per[k] = {"sharpe_full": sr, "dsr_family_trials": dsr}
    selected = max(finite, key=lambda k: finite[k]) if finite else None
    return {
        "effective_trials": int(n_trials),
        "trial_breakdown": {"variants": len(returns_by_variant),
                            "unused_calibration_cells": GRID_EXTRA_TRIALS},
        "sharpe_variance_across_variants": var,
        "harness_selected_variant": selected,
        "per_variant": per,
        "note": (f"Full-sample diagnostic DSR with the family's {int(n_trials)} trials. The harness's "
                 f"paper_rules_family DSR/PBO (CPCV, n_trials={len(returns_by_variant)}) is the gate number; a "
                 "single-variant entry's own DSR is single-trial and its deployable flag is "
                 "NOT authoritative: cite the family's numbers."),
    }


SURVIVORSHIP_NOTE = (
    "Survivorship bias: the universe is TODAY's capped S&P 500 slice (_XSEC_UNIVERSE_CAPPED), "
    "replayed back to 2005, long-only. Names that were delisted, acquired or dropped from the "
    "index are absent, so absolute returns, Sharpe and drawdowns are inflated, most for NONE "
    "(always invested when it can be) and least for the most-gated variants. Comparisons between "
    "variants on the same universe are less affected than any absolute number."
)

FIDELITY_NOTES: Tuple[str, ...] = (
    "Liquidity floor (backtest only, the live pipeline has no such rule): a BUY whose 20-session "
    "median as-traded dollar volume is under $1M, or unmeasured, is not bought (counter "
    "skipped_thin). Positions already held exit by the normal rules.",
    "Scores: 14 of the 18 live modules (4 excluded for the whole replay; graham_value and "
    "dividend_quality degrade to no-data), weights renormalized; compare the replay's "
    "buy_signals_per_day with live dashboards before trusting the entry rate.",
    "Scores rounded like live (int(round(score))) before the 55 / 35 thresholds.",
    "Sizing: vol-target on an EWMA vol proxy (GARCH approximated); the live Kelly path "
    "(after MIN_TRADES_REQUIRED closed trades), the vol-target x n/30 scale-in and the "
    "cold-start probe weight are NOT modelled.",
    "Risk gate: kill switch, hmm_regime, portfolio heat and daily loss limit are modelled at "
    "the decision (daily close); the correlation check is inert live (no returns frame) and "
    "is not modelled; the RISK ON to NEUTRAL downgrade's effect on macro_regime's score is "
    "not modelled (panel scored once).",
    "Macro inputs to the kill switch, the HMM and N's VIX gate are lagged one session (FRED "
    "publication lag); the score panel's own macro inputs (macro_regime module) stay as of t, "
    "unchanged from signal_replay_balanced_blend.",
    "Prices are FMP dividend-adjusted; the paper ledger (data/paper_account_store.py, "
    "execution/fmp_paper_broker.py) does NOT credit dividends, so the replay overstates the "
    "ledger's returns by roughly the held names' dividend yield.",
    "Fills at the next session's open; stops and RISK REDUCE are checked on daily closes "
    "(live checks hourly, on quotes).",
    "Harness 'turnover' reads 0.0 for every paper_rules_* entry: costs are charged per fill "
    "inside the replay. The measured turnover is trading.mean_daily_turnover here.",
    "V0X / V3RX / V3X run-up filter: ROC_20 (Close.shift(1)/Close.shift(21) - 1) on the decision "
    "row, from each ticker's own closes; ceiling 0.10 pre-declared, not fitted. The live "
    "earnings blackout (PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS) is NOT replayed: no "
    "point-in-time source of scheduled earnings dates back to 2005 exists, so it is "
    "unvalidated here and is to be measured forward on the paper ledger.",
)
