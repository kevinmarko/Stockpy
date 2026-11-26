"""Paper cost model vs real broker fills: a read-only calibration report.

The paper broker (``execution/fmp_paper_broker.py``) fills a regular-session
order at FMP's last-trade ``price`` and then deducts
``TieredCostModel.calculate_cost(...)["total_dollars"]`` as cash. Paper results
predict real-money results only if that charge matches what real fills cost.
This module measures it: for every real fill it finds a reference price at the
fill time, computes the realized slippage, and sets it next to what
``TieredCostModel`` would have charged for the same order.

Pure: no network, no database, no file writes. Inputs (fills, bars, quotes,
market caps) are passed in; ``scripts/paper_cost_calibration.py`` is the CLI
that loads them read-only.

Definitions
-----------
* **Reference price** (never fabricated). In order of preference:

  1. ``"mid"``: (bid + ask) / 2 of the latest supplied quote at or before the
     fill, no older than ``max_reference_age_s``. The platform archives no
     bid/ask history today, so this only applies to a quotes file the
     operator supplies.
  2. ``"last_trade_bar_close"``: the close of the last intraday bar that ENDED
     at or before the fill (the last trade price known just before it), no
     older than ``max_reference_age_s``. A bar that ends after the fill is
     never used: its close may include the fill itself.

  A fill with neither is *unmeasured*: listed with its reason and excluded.
  So is a fill whose reference disagrees with the fill price by more than
  ``max_abs_deviation_bps`` (a split, a bad bar or a wrong symbol, not a cost).

* **Realized slippage** (bps, positive = cost to us):
  ``side_sign * (fill_price - reference) / reference * 1e4`` with
  ``side_sign = +1`` for a buy and ``-1`` for a sell.

* **Model charge**: ``TieredCostModel().calculate_cost(side, qty, reference,
  order_type, market_cap, spread_paid=...)`` -- the default-constructed model,
  exactly as the paper broker builds it. Its *implicit* part (half-spread +
  market-order slippage) is what moves a fill away from the quote, so that is
  the figure compared with realized slippage. Fees (SEC fee, FINRA TAF,
  commission) are shown separately: Robinhood charges regulatory fees outside
  the fill price, so they are not in ``realized`` and must not be in the gap.

  * session ``regular``: implicit = half-spread(tier) + slippage(market order).
  * session ``extended`` (pre/post): the paper broker fills at the real ask/bid
    (``spread_paid=True``), so its implicit cost vs the mid is the quote's
    half-spread. Known only when a quote reference exists; otherwise ``None``
    ("paper uses the live bid/ask, which is not archived").
  * session ``other`` (overnight, weekend, holiday): the paper ledger has no
    such session; ``None``.

* **Verdict per bucket** on the gap ``realized - model implicit`` over fills
  that have both: fewer than ``MIN_FILLS_FOR_VERDICT`` -> "too few fills";
  95% bootstrap CI of the mean gap entirely above 0 -> "model too cheap"
  (paper is optimistic); entirely below 0 -> "model too expensive" (paper is
  pessimistic); otherwise "within noise".

Why a local bootstrap: ``validation/lab_stats.py`` is a moving-block bootstrap
for serially correlated DAILY return differences (MIN_OBS 60) and
``validation/cluster_bootstrap.py`` resamples clusters; per-fill slippage is
close to independent across fills, so a plain seeded iid percentile bootstrap
of the mean is the right, simpler tool.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

__all__ = [
    "MIN_FILLS_FOR_VERDICT",
    "DEFAULT_MAX_REFERENCE_AGE_S",
    "DEFAULT_MAX_ABS_DEVIATION_BPS",
    "DEFAULT_N_DRAWS",
    "DEFAULT_SEED",
    "SIZE_BUCKETS",
    "Reference",
    "MarketCapInfo",
    "FillCalibration",
    "UnmeasuredFill",
    "BucketStats",
    "CalibrationReport",
    "classify_session",
    "size_bucket",
    "resolve_reference",
    "bootstrap_mean_ci",
    "bucket_stats",
    "build_report",
    "render_markdown",
    "report_to_dict",
]

#: Buckets with fewer compared fills than this get "too few fills", no verdict.
MIN_FILLS_FOR_VERDICT: int = 10
#: A reference older than this (seconds before the fill) is not a reference.
DEFAULT_MAX_REFERENCE_AGE_S: float = 300.0
#: |fill vs reference| beyond this is a data problem, not a trading cost.
DEFAULT_MAX_ABS_DEVIATION_BPS: float = 500.0
DEFAULT_N_DRAWS: int = 10_000
DEFAULT_SEED: int = 20261125
_CHUNK: int = 1_000

#: Order-size buckets by fill notional (USD): (label, lower bound inclusive).
SIZE_BUCKETS: Tuple[Tuple[str, float], ...] = (
    ("<$1k", 0.0),
    ("$1k-$10k", 1_000.0),
    ("$10k-$100k", 10_000.0),
    (">=$100k", 100_000.0),
)

VERDICT_TOO_FEW = "too few fills"
VERDICT_TOO_CHEAP = "model too cheap"
VERDICT_TOO_EXPENSIVE = "model too expensive"
VERDICT_NOISE = "within noise"
VERDICT_NO_MODEL = "no model figure"


# --------------------------------------------------------------------------- #
# Data shapes
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Reference:
    """The price a fill is measured against, and where it came from."""

    price: float
    kind: str  # "mid" | "last_trade_bar_close"
    ts: datetime  # UTC-aware: quote time, or the bar's END
    age_s: float  # seconds between ``ts`` and the fill
    half_spread_bps: Optional[float] = None  # only for kind == "mid"


@dataclass(frozen=True)
class MarketCapInfo:
    """A market cap (USD) or None, plus where it came from."""

    value: Optional[float]
    source: str


@dataclass(frozen=True)
class FillCalibration:
    """One measured fill: realized slippage next to the model's charge."""

    order_id: str
    symbol: str
    side: str
    quantity: float
    fill_price: float
    filled_at: datetime
    session: str  # "regular" | "extended" | "other"
    reference: Reference
    notional: float
    size_bucket: str
    tier: str
    market_cap_source: str
    realized_bps: float
    model_spread_bps: float
    model_slippage_bps: float
    model_fees_bps: float
    model_total_bps: float
    model_implicit_bps: Optional[float]
    model_note: str = ""

    @property
    def gap_bps(self) -> Optional[float]:
        """Realized minus model implicit; None when the model has no figure."""
        if self.model_implicit_bps is None:
            return None
        return self.realized_bps - self.model_implicit_bps


@dataclass(frozen=True)
class UnmeasuredFill:
    """A fill with no usable reference: listed, never measured."""

    order_id: str
    symbol: str
    side: str
    quantity: float
    fill_price: float
    filled_at: datetime
    reason: str


@dataclass(frozen=True)
class BucketStats:
    """Summary of one bucket. Every statistic is None when unmeasurable."""

    dimension: str
    bucket: str
    n: int
    realized_median: Optional[float]
    realized_q25: Optional[float]
    realized_q75: Optional[float]
    realized_mean: Optional[float]
    realized_ci: Optional[Tuple[float, float]]
    model_median: Optional[float]
    n_compared: int
    gap_mean: Optional[float]
    gap_ci: Optional[Tuple[float, float]]
    verdict: str


@dataclass
class CalibrationReport:
    """Everything ``render_markdown`` needs."""

    measured: List[FillCalibration]
    unmeasured: List[UnmeasuredFill]
    buckets: List[BucketStats]
    params: Dict[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #

def _as_utc(dt: datetime) -> datetime:
    """Aware -> UTC; naive is read as UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _finite_pos(value: Any) -> Optional[float]:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if (math.isfinite(f) and f > 0) else None


def classify_session(filled_at: datetime) -> str:
    """``"regular"``, ``"extended"`` (pre/post) or ``"other"`` for a fill time.

    Uses the paper ledger's own clock (``shared.market_hours.paper_session``)
    with the offline, holiday-aware regular-session reading, so no network is
    touched and a fill is labelled the way the paper ledger would label an
    order at that instant.
    """
    from shared.market_hours import offline_us_market_open, paper_session

    ts = _as_utc(filled_at)
    session = paper_session(ts, regular_open=offline_us_market_open(ts))
    if session == "regular":
        return "regular"
    if session in ("pre", "post"):
        return "extended"
    return "other"


def size_bucket(notional: float) -> str:
    """Label of the SIZE_BUCKETS bucket holding ``notional`` (USD)."""
    label = SIZE_BUCKETS[0][0]
    for name, lower in SIZE_BUCKETS:
        if notional >= lower:
            label = name
    return label


def _bars_to_utc_end(
    bars: pd.DataFrame, *, interval_s: float, bars_tz: str, bar_label: str
) -> pd.DataFrame:
    """``bars`` re-indexed by each bar's END time in UTC, sorted, Close only.

    ``bars`` has a DatetimeIndex (naive = ``bars_tz`` wall time, or aware) and
    a ``Close`` column. ``bar_label`` says whether the index is the bar's
    ``"start"`` (FMP's convention) or its ``"end"``.
    """
    if bars is None or len(bars) == 0 or "Close" not in bars.columns:
        return pd.DataFrame(columns=["Close"])
    idx = pd.DatetimeIndex(bars.index)
    if idx.tz is None:
        idx = idx.tz_localize(bars_tz, ambiguous="NaT", nonexistent="NaT")
    idx = idx.tz_convert("UTC")
    if bar_label == "start":
        idx = idx + pd.Timedelta(seconds=interval_s)
    elif bar_label != "end":
        raise ValueError(f"bar_label must be 'start' or 'end', not {bar_label!r}")
    out = pd.DataFrame({"Close": pd.to_numeric(bars["Close"], errors="coerce").to_numpy()}, index=idx)
    out = out[~out.index.isna()]
    return out.sort_index()


def resolve_reference(
    filled_at: datetime,
    *,
    bars_end_utc: Optional[pd.DataFrame],
    quotes_utc: Optional[pd.DataFrame],
    max_reference_age_s: float = DEFAULT_MAX_REFERENCE_AGE_S,
) -> Tuple[Optional[Reference], Optional[str]]:
    """``(reference, None)`` or ``(None, reason)`` for a fill at ``filled_at``.

    ``bars_end_utc``: ``Close`` indexed by bar END (UTC-aware), as built by
    ``_bars_to_utc_end``. ``quotes_utc``: ``bid``/``ask`` indexed by quote
    time (UTC-aware). Only data at or before the fill is ever read.
    """
    ts = pd.Timestamp(_as_utc(filled_at))
    reasons: List[str] = []

    if quotes_utc is not None and len(quotes_utc):
        q = quotes_utc[quotes_utc.index <= ts]
        if len(q):
            row = q.iloc[-1]
            age = float((ts - q.index[-1]).total_seconds())
            bid, ask = _finite_pos(row.get("bid")), _finite_pos(row.get("ask"))
            if age > max_reference_age_s:
                reasons.append(f"latest quote is {age:.0f}s before the fill (max {max_reference_age_s:.0f}s)")
            elif bid is None or ask is None or ask < bid:
                reasons.append("latest quote has no valid bid/ask")
            else:
                mid = (bid + ask) / 2.0
                return Reference(
                    price=mid,
                    kind="mid",
                    ts=q.index[-1].to_pydatetime(),
                    age_s=age,
                    half_spread_bps=(ask - bid) / 2.0 / mid * 1e4,
                ), None
        else:
            reasons.append("no quote at or before the fill")

    if bars_end_utc is None or len(bars_end_utc) == 0:
        reasons.append("no intraday bars for the symbol")
        return None, "; ".join(reasons)
    done = bars_end_utc[bars_end_utc.index <= ts]
    if len(done) == 0:
        reasons.append("no intraday bar ended at or before the fill")
        return None, "; ".join(reasons)
    age = float((ts - done.index[-1]).total_seconds())
    if age > max_reference_age_s:
        reasons.append(
            f"last completed bar ended {age:.0f}s before the fill (max {max_reference_age_s:.0f}s)"
        )
        return None, "; ".join(reasons)
    close = _finite_pos(done["Close"].iloc[-1])
    if close is None:
        reasons.append("last completed bar has no valid close")
        return None, "; ".join(reasons)
    return Reference(
        price=close, kind="last_trade_bar_close", ts=done.index[-1].to_pydatetime(), age_s=age
    ), None


# --------------------------------------------------------------------------- #
# Per-fill measurement
# --------------------------------------------------------------------------- #

def _measure(
    fill: Any,
    ref: Reference,
    *,
    session: str,
    cap: MarketCapInfo,
    order_type: str,
    model: Any,
) -> FillCalibration:
    side = str(fill.side).lower()
    qty = float(fill.quantity)
    px = float(fill.price)
    sign = 1.0 if side == "buy" else -1.0
    realized = sign * (px - ref.price) / ref.price * 1e4

    extended = session == "extended"
    costs = model.calculate_cost(
        side=side,
        shares=qty,
        price=ref.price,
        order_type=order_type,
        market_cap=cap.value,
        spread_paid=extended,
    )
    ref_notional = qty * ref.price
    to_bps = (lambda d: d / ref_notional * 1e4) if ref_notional > 0 else (lambda d: float("nan"))
    spread_bps = to_bps(costs["spread"])
    slip_bps = to_bps(costs["slippage"])
    fees_bps = to_bps(costs["commission"] + costs["sec_fee"] + costs["taf"])

    note = ""
    if session == "regular":
        implicit: Optional[float] = spread_bps + slip_bps
    elif extended:
        if ref.kind == "mid" and ref.half_spread_bps is not None:
            implicit = ref.half_spread_bps
            note = "paper fills extended orders at the real ask/bid: implicit = quote half-spread"
        else:
            implicit = None
            note = "paper fills extended orders at the live bid/ask, which is not archived"
    else:
        implicit = None
        note = "the paper ledger has no overnight/closed session"

    notional = qty * px
    return FillCalibration(
        order_id=str(getattr(fill, "order_id", "") or ""),
        symbol=str(fill.symbol).upper(),
        side=side,
        quantity=qty,
        fill_price=px,
        filled_at=_as_utc(fill.timestamp),
        session=session,
        reference=ref,
        notional=notional,
        size_bucket=size_bucket(notional),
        tier=model.get_liquidity_tier(cap.value),
        market_cap_source=cap.source,
        realized_bps=realized,
        model_spread_bps=spread_bps,
        model_slippage_bps=slip_bps,
        model_fees_bps=fees_bps,
        model_total_bps=float(costs["total_bps"]),
        model_implicit_bps=implicit,
        model_note=note,
    )


# --------------------------------------------------------------------------- #
# Statistics
# --------------------------------------------------------------------------- #

def bootstrap_mean_ci(
    values: Sequence[float],
    *,
    n_draws: int = DEFAULT_N_DRAWS,
    seed: int = DEFAULT_SEED,
    level: float = 0.95,
) -> Optional[Tuple[float, float]]:
    """Seeded iid percentile bootstrap CI of the mean; None below 2 values."""
    x = np.asarray([v for v in values if v is not None and math.isfinite(v)], dtype=float)
    n = len(x)
    if n < 2 or n_draws < 1:
        return None
    rng = np.random.default_rng(int(seed))
    means = np.empty(int(n_draws), dtype=float)
    done = 0
    while done < n_draws:
        m = min(_CHUNK, n_draws - done)
        means[done:done + m] = x[rng.integers(0, n, size=(m, n))].mean(axis=1)
        done += m
    tail = (1.0 - level) / 2.0 * 100.0
    lo, hi = np.percentile(means, [tail, 100.0 - tail])
    return float(lo), float(hi)


def _verdict(n_compared: int, gap_ci: Optional[Tuple[float, float]], min_n: int) -> str:
    if n_compared == 0:
        return VERDICT_NO_MODEL
    if n_compared < min_n or gap_ci is None:
        return VERDICT_TOO_FEW
    lo, hi = gap_ci
    if lo > 0:
        return VERDICT_TOO_CHEAP
    if hi < 0:
        return VERDICT_TOO_EXPENSIVE
    return VERDICT_NOISE


def bucket_stats(
    dimension: str,
    bucket: str,
    fills: Sequence[FillCalibration],
    *,
    n_draws: int = DEFAULT_N_DRAWS,
    seed: int = DEFAULT_SEED,
    min_n: int = MIN_FILLS_FOR_VERDICT,
) -> BucketStats:
    """n, median, IQR, mean ± bootstrap CI and the verdict for one bucket."""
    realized = np.asarray([f.realized_bps for f in fills], dtype=float)
    models = [f.model_implicit_bps for f in fills if f.model_implicit_bps is not None]
    gaps = [f.gap_bps for f in fills if f.gap_bps is not None]
    n = len(realized)
    if n:
        q25, med, q75 = (float(v) for v in np.percentile(realized, [25, 50, 75]))
        mean = float(realized.mean())
    else:
        q25 = med = q75 = mean = None
    gap_ci = bootstrap_mean_ci(gaps, n_draws=n_draws, seed=seed)
    return BucketStats(
        dimension=dimension,
        bucket=bucket,
        n=n,
        realized_median=med,
        realized_q25=q25,
        realized_q75=q75,
        realized_mean=mean,
        realized_ci=bootstrap_mean_ci(realized.tolist(), n_draws=n_draws, seed=seed),
        model_median=float(np.median(models)) if models else None,
        n_compared=len(gaps),
        gap_mean=float(np.mean(gaps)) if gaps else None,
        gap_ci=gap_ci,
        verdict=_verdict(len(gaps), gap_ci, min_n),
    )


_DIMENSIONS: Tuple[Tuple[str, str, Tuple[str, ...]], ...] = (
    ("tier", "tier", ("large_cap", "mid_cap", "small_cap", "illiquid")),
    ("side", "side", ("buy", "sell")),
    ("session", "session", ("regular", "extended", "other")),
    ("order size", "size_bucket", tuple(name for name, _ in SIZE_BUCKETS)),
)


# --------------------------------------------------------------------------- #
# Report
# --------------------------------------------------------------------------- #

def build_report(
    fills: Iterable[Any],
    *,
    bars: Mapping[str, pd.DataFrame],
    quotes: Optional[Mapping[str, pd.DataFrame]] = None,
    market_caps: Optional[Mapping[str, MarketCapInfo]] = None,
    model: Any = None,
    order_type: str = "market",
    interval_s: float = 60.0,
    bars_tz: str = "America/New_York",
    bar_label: str = "start",
    max_reference_age_s: float = DEFAULT_MAX_REFERENCE_AGE_S,
    max_abs_deviation_bps: float = DEFAULT_MAX_ABS_DEVIATION_BPS,
    n_draws: int = DEFAULT_N_DRAWS,
    seed: int = DEFAULT_SEED,
    min_n: int = MIN_FILLS_FOR_VERDICT,
    params: Optional[Dict[str, Any]] = None,
) -> CalibrationReport:
    """Measure every fill and aggregate. Never raises on a bad fill: it is
    listed as unmeasured with the reason (CONSTRAINT #6).

    ``fills``: objects with ``symbol, side, quantity, price, timestamp,
    order_id`` (``data.robinhood_orders.OrderFill``). ``bars[SYMBOL]``: a
    DataFrame with a ``Close`` column (see ``_bars_to_utc_end``).
    ``quotes[SYMBOL]``: ``bid``/``ask`` columns, UTC-aware or naive-UTC index.
    ``market_caps[SYMBOL]``: a ``MarketCapInfo``; a missing symbol is an
    unknown cap, which ``TieredCostModel`` maps to its unknown-cap tier exactly
    as the paper broker does.
    """
    if model is None:
        from execution.cost_model import TieredCostModel

        model = TieredCostModel()
    quotes = quotes or {}
    market_caps = market_caps or {}
    order_type = order_type.lower().strip()

    bars_utc: Dict[str, pd.DataFrame] = {}
    for sym, df in bars.items():
        bars_utc[str(sym).upper()] = _bars_to_utc_end(
            df, interval_s=interval_s, bars_tz=bars_tz, bar_label=bar_label
        )
    quotes_utc: Dict[str, pd.DataFrame] = {}
    for sym, df in quotes.items():
        if df is None or len(df) == 0:
            continue
        idx = pd.DatetimeIndex(df.index)
        idx = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
        quotes_utc[str(sym).upper()] = pd.DataFrame(
            {"bid": pd.to_numeric(df["bid"], errors="coerce").to_numpy(),
             "ask": pd.to_numeric(df["ask"], errors="coerce").to_numpy()},
            index=idx,
        ).sort_index()

    measured: List[FillCalibration] = []
    unmeasured: List[UnmeasuredFill] = []
    for fill in fills:
        sym = str(getattr(fill, "symbol", "")).upper()

        def _skip(reason: str) -> None:
            try:
                ts = _as_utc(fill.timestamp)
            except Exception:  # noqa: BLE001 - listing must not fail
                ts = None
            unmeasured.append(UnmeasuredFill(
                order_id=str(getattr(fill, "order_id", "") or ""),
                symbol=sym,
                side=str(getattr(fill, "side", "")).lower(),
                quantity=float(getattr(fill, "quantity", float("nan")) or float("nan")),
                fill_price=float(getattr(fill, "price", float("nan")) or float("nan")),
                filled_at=ts,
                reason=reason,
            ))

        try:
            side = str(fill.side).lower()
            if side not in ("buy", "sell"):
                _skip(f"unknown side {fill.side!r}")
                continue
            if _finite_pos(fill.price) is None or _finite_pos(fill.quantity) is None:
                _skip("fill has no valid price/quantity")
                continue
            ref, reason = resolve_reference(
                fill.timestamp,
                bars_end_utc=bars_utc.get(sym),
                quotes_utc=quotes_utc.get(sym),
                max_reference_age_s=max_reference_age_s,
            )
            if ref is None:
                _skip(reason or "no reference")
                continue
            deviation = abs(float(fill.price) - ref.price) / ref.price * 1e4
            if deviation > max_abs_deviation_bps:
                _skip(
                    f"reference {ref.price:.4f} ({ref.kind}) is {deviation:.0f} bps from the fill "
                    f"(max {max_abs_deviation_bps:.0f}): a data problem, not a cost"
                )
                continue
            cap = market_caps.get(sym) or MarketCapInfo(None, "unknown")
            measured.append(_measure(
                fill, ref,
                session=classify_session(fill.timestamp),
                cap=cap,
                order_type=order_type,
                model=model,
            ))
        except Exception as exc:  # noqa: BLE001 - dead-letter one fill, keep the rest
            _skip(f"could not measure: {exc}")

    buckets = [bucket_stats("all", "all fills", measured, n_draws=n_draws, seed=seed, min_n=min_n)]
    for dim, attr, order in _DIMENSIONS:
        present = {getattr(f, attr) for f in measured}
        for key in [k for k in order if k in present] + sorted(present - set(order)):
            group = [f for f in measured if getattr(f, attr) == key]
            buckets.append(bucket_stats(dim, key, group, n_draws=n_draws, seed=seed, min_n=min_n))

    all_params = {
        "order_type": order_type,
        "interval_s": interval_s,
        "bars_tz": bars_tz,
        "bar_label": bar_label,
        "max_reference_age_s": max_reference_age_s,
        "max_abs_deviation_bps": max_abs_deviation_bps,
        "n_draws": n_draws,
        "seed": seed,
        "min_n": min_n,
        "model_spread_bps_by_tier": dict(getattr(model, "spread_bps_by_liquidity", {})),
        "model_slippage_bps_market_order": getattr(model, "slippage_bps_market_order", None),
        "model_unknown_cap_tier": getattr(model, "UNKNOWN_MARKET_CAP_TIER", None),
    }
    all_params.update(params or {})
    return CalibrationReport(measured=measured, unmeasured=unmeasured, buckets=buckets, params=all_params)


# --------------------------------------------------------------------------- #
# Markdown
# --------------------------------------------------------------------------- #

def _f(value: Optional[float], digits: int = 1) -> str:
    if value is None or not math.isfinite(value):
        return "n/a"
    return f"{value:+.{digits}f}"


def _ci(ci: Optional[Tuple[float, float]]) -> str:
    return "n/a" if ci is None else f"[{ci[0]:+.1f}, {ci[1]:+.1f}]"


def _iqr(b: BucketStats) -> str:
    if b.realized_q25 is None:
        return "n/a"
    return f"{b.realized_q25:+.1f} .. {b.realized_q75:+.1f}"


def _ts(dt: Optional[datetime]) -> str:
    return "n/a" if dt is None else dt.strftime("%Y-%m-%d %H:%M:%SZ")


def render_markdown(report: CalibrationReport, *, generated_at: Optional[datetime] = None) -> str:
    """The calibration report as GitHub-flavoured markdown."""
    p = report.params
    gen = _as_utc(generated_at or datetime.now(timezone.utc))
    n_total = len(report.measured) + len(report.unmeasured)
    kinds: Dict[str, int] = {}
    for f in report.measured:
        kinds[f.reference.kind] = kinds.get(f.reference.kind, 0) + 1
    lines: List[str] = [
        "# Paper cost model vs real fills: calibration report",
        "",
        f"Generated {_ts(gen)}. Read-only: no store was written.",
        "",
        "## Inputs",
        "",
        f"- Fills: {n_total} from {p.get('fills_source', 'the caller')}; "
        f"{len(report.measured)} measured, {len(report.unmeasured)} unmeasured (listed at the end, excluded).",
        f"- References used: "
        + (", ".join(f"{k} x{v}" for k, v in sorted(kinds.items())) or "none")
        + ". `mid` = (bid+ask)/2 of a supplied quote; `last_trade_bar_close` = close of the last "
        f"{p.get('interval_label', str(p.get('interval_s')) + 's')} bar that ended at or before the fill "
        f"(bars from {p.get('bars_source', 'the caller')}, read as {p.get('bars_tz')} wall time labelled by bar "
        f"{p.get('bar_label')}). A reference older than {p.get('max_reference_age_s'):.0f}s, or more than "
        f"{p.get('max_abs_deviation_bps'):.0f} bps from the fill, is not used.",
        f"- Model: default `TieredCostModel()` as the paper broker builds it; half-spread from spread bps by tier "
        f"{p.get('model_spread_bps_by_tier')}, market-order slippage {p.get('model_slippage_bps_market_order')} bps, "
        f"order type assumed `{p.get('order_type')}` (Robinhood fills do not record it).",
        f"- Market caps: {p.get('market_caps_source', 'the caller')}. Unknown cap -> "
        f"`{p.get('model_unknown_cap_tier')}` tier, the paper broker's own fallback.",
        "",
        "## How to read it",
        "",
        "- **realized** = side_sign x (fill - reference) / reference, in bps; **positive = cost to us** "
        "(bought above / sold below the reference).",
        "- **model** = the model's implicit charge (half-spread + market-order slippage) for the same order. "
        "Regulatory fees are shown per fill but kept out of the comparison: Robinhood charges them outside "
        "the fill price.",
        "- **gap** = realized - model. Verdict: 95% bootstrap CI of the mean gap above 0 -> "
        f"**{VERDICT_TOO_CHEAP}** (paper is optimistic); below 0 -> **{VERDICT_TOO_EXPENSIVE}** "
        f"(paper is pessimistic); else **{VERDICT_NOISE}**. Fewer than {p.get('min_n')} compared fills -> "
        f"**{VERDICT_TOO_FEW}**. Extended-hours fills need a quote to compare (paper fills them at the real "
        "bid/ask); overnight fills have no paper equivalent.",
        "- Caveats: the fill time is Robinhood's `last_transaction_at` (for an order filled in several "
        "executions the average price spans earlier ones); market caps are current, not as of the fill; "
        f"bootstrap: {p.get('n_draws')} draws, seed {p.get('seed')}.",
        "",
        "## Summary by bucket",
        "",
        "| dimension | bucket | n | realized median | realized IQR | realized mean [95% CI] | "
        "model median | n compared | gap mean [95% CI] | verdict |",
        "|---|---|---:|---:|---:|---|---:|---:|---|---|",
    ]
    for b in report.buckets:
        verdict = b.verdict if b.verdict != VERDICT_TOO_FEW else f"{VERDICT_TOO_FEW} (n={b.n_compared})"
        lines.append(
            f"| {b.dimension} | {b.bucket} | {b.n} | {_f(b.realized_median)} | {_iqr(b)} | "
            f"{_f(b.realized_mean)} {_ci(b.realized_ci)} | {_f(b.model_median)} | {b.n_compared} | "
            f"{_f(b.gap_mean)} {_ci(b.gap_ci)} | {verdict} |"
        )

    lines += [
        "",
        "## Measured fills",
        "",
        "| filled (UTC) | symbol | side | qty | fill | reference (kind, age) | session | tier (cap source) | "
        "notional | realized bps | model spread | model slip | model fees | model total | model implicit | gap |",
        "|---|---|---|---:|---:|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for f in sorted(report.measured, key=lambda x: x.filled_at):
        lines.append(
            f"| {_ts(f.filled_at)} | {f.symbol} | {f.side} | {f.quantity:g} | {f.fill_price:.4f} | "
            f"{f.reference.price:.4f} ({f.reference.kind}, {f.reference.age_s:.0f}s) | {f.session} | "
            f"{f.tier} ({f.market_cap_source}) | {f.notional:,.0f} | {_f(f.realized_bps)} | "
            f"{_f(f.model_spread_bps)} | {_f(f.model_slippage_bps)} | {_f(f.model_fees_bps, 2)} | "
            f"{_f(f.model_total_bps)} | {_f(f.model_implicit_bps)} | {_f(f.gap_bps)} |"
        )
    notes = sorted({f.model_note for f in report.measured if f.model_note})
    if notes:
        lines += ["", "Model notes: " + "; ".join(notes) + "."]

    lines += ["", "## Unmeasured fills (excluded)", ""]
    if not report.unmeasured:
        lines.append("None.")
    else:
        lines += [
            "| filled (UTC) | symbol | side | qty | fill | reason |",
            "|---|---|---|---:|---:|---|",
        ]
        for u in sorted(report.unmeasured, key=lambda x: (x.filled_at is None, x.filled_at or gen)):
            lines.append(
                f"| {_ts(u.filled_at)} | {u.symbol} | {u.side} | {u.quantity:g} | {u.fill_price:.4f} | {u.reason} |"
            )
    lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# JSON form (``scripts/paper_cost_calibration.py --json-out``; read back by the
# Pilots API diagnostics bench, ``shared/research_diagnostics.py``)
# --------------------------------------------------------------------------- #

def _jsonable(value: Any) -> Any:
    """``dataclasses.asdict`` output -> strict JSON values: datetimes as ISO-8601
    UTC, tuples as lists, NaN/inf as None (an unmeasured value stays a gap)."""
    if isinstance(value, datetime):
        return _as_utc(value).isoformat()
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, (float, np.floating)):
        f = float(value)
        return f if math.isfinite(f) else None
    return value


def report_to_dict(report: CalibrationReport, *, generated_at: Optional[datetime] = None) -> Dict[str, Any]:
    """The :class:`CalibrationReport` as a strict-JSON dict (NaN -> None).

    ``{generated_at, n_measured, n_unmeasured, params, buckets, measured,
    unmeasured}``; each measured fill also carries ``gap_bps`` (its property).
    A bucket's ``realized_ci`` / ``gap_ci`` is ``[low, high]`` or None."""
    from dataclasses import asdict

    measured = []
    for f in report.measured:
        row = asdict(f)
        row["gap_bps"] = f.gap_bps
        measured.append(row)
    return _jsonable({
        "generated_at": _as_utc(generated_at or datetime.now(timezone.utc)),
        "n_measured": len(report.measured),
        "n_unmeasured": len(report.unmeasured),
        "params": dict(report.params),
        "buckets": [asdict(b) for b in report.buckets],
        "measured": measured,
        "unmeasured": [asdict(u) for u in report.unmeasured],
    })
