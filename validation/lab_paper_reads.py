"""The paper lab's fidelity read (3 months): does a live sleeve behave like its replay?

Pure functions only: no file, database or network access, and no treatment-versus-control difference anywhere. The rules are
``docs/experiments/lab_README.md`` ("Two reads per group" and the two notes of 2026-12-27); ``scripts/lab_paper_read.py``
collects the inputs and freezes the result.

Every test returns ``passes`` True, False or None. None means "not measurable", with the reason: it is never a pass and never
a fail (CONSTRAINT #4), and a read with a None in it is not frozen.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

OVERLAP_MIN = 0.95
TRACKING_ERROR_MAX = 0.02
COST_RATIO_MIN, COST_RATIO_MAX = 0.5, 1.5
#: Same number as ``execution.lab_sleeves.CASH_LIMITED_TOL_FRAC`` (a test pins it).
CASH_SHORT_MAX = 0.005
MIN_OBSERVATIONS = 40
#: Sessions after its fill day an unfinished plan is still given before it is read as it stands.
PLAN_GRACE_SESSIONS = 5
TRADING_DAYS_PER_YEAR = 252
#: Quantities rebuilt from the orders must match the ledger's own to this share.
QTY_REL_TOL = 1e-6
QTY_ABS_TOL = 1e-5
_DEGENERATE = 1e-12
_TOL = 1e-12

TESTS = ("overlap", "tracking_error", "cost", "cash")


def _result(passes: Optional[bool], value: Optional[float], limit: str, reason: str, **extra: Any) -> Dict[str, Any]:
    return {"passes": passes, "value": value, "limit": limit, "reason": reason, **extra}


def _finite(x: Any) -> bool:
    try:
        return math.isfinite(float(x))
    except (TypeError, ValueError):
        return False


# ---------------------------------------------------------------------------
# Quantities held at a past moment
# ---------------------------------------------------------------------------

def holdings_at(orders: Sequence[Mapping[str, Any]], splits: Sequence[Mapping[str, Any]],
                until: Optional[datetime] = None) -> Dict[str, float]:
    """``{SYMBOL: qty}`` after every fill and applied split up to ``until`` (inclusive; None = all).

    ``orders``: ``symbol``, ``side`` (buy/sell), ``filled_qty``, ``ts``. ``splits``: ``symbol``, ``delta``
    (the shares the ledger added or removed), ``ts``. Raises ``ValueError`` on a value that cannot be used."""
    events: List[Tuple[datetime, int, str, float]] = []
    for s in splits:
        f = s.get("delta")
        if not _finite(f):
            raise ValueError(f"split of {s.get('symbol')} has no usable quantities")
        events.append((s["ts"], 0, str(s["symbol"]).upper(), float(f)))
    for o in orders:
        q, side = o.get("filled_qty"), str(o.get("side", "")).lower()
        if not _finite(q) or float(q) < 0 or side not in ("buy", "sell"):
            raise ValueError(f"order in {o.get('symbol')} has no usable side or quantity")
        events.append((o["ts"], 1, str(o["symbol"]).upper(), float(q) if side == "buy" else -float(q)))
    held: Dict[str, float] = {}
    for ts, _kind, sym, v in sorted(events, key=lambda e: (e[0], e[1])):
        if until is not None and ts > until:
            break
        held[sym] = held.get(sym, 0.0) + v
    return {s: q for s, q in held.items() if abs(q) > QTY_ABS_TOL}


def holdings_mismatch(rebuilt: Mapping[str, float], ledger: Mapping[str, float]) -> List[str]:
    """Names whose rebuilt quantity differs from the ledger's own."""
    out = []
    for s in sorted(set(rebuilt) | set(ledger)):
        a, b = float(rebuilt.get(s, 0.0)), float(ledger.get(s, 0.0))
        if not math.isfinite(b) or abs(a - b) > max(QTY_ABS_TOL, QTY_REL_TOL * max(abs(a), abs(b))):
            out.append(s)
    return out


# ---------------------------------------------------------------------------
# One rebalance
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Rebalance:
    """One fill day of a sleeve. ``plan`` None = the target never got a plan. ``held``: the quantities when the plan ended.
    ``last_fill``: each name's last fill price by then, for a held name the plan has no price for."""
    fill_day: str
    target_weights: Mapping[str, float]
    plan: Optional[Mapping[str, Any]] = None
    held: Mapping[str, float] = field(default_factory=dict)
    cash_names: Sequence[str] = ()
    last_fill: Mapping[str, float] = field(default_factory=dict)


def rebalance_overlap(r: Rebalance) -> float:
    """Shared weight over the larger invested weight (note of 2026-12-27, item 4). A held name without a plan price counts in
    the live book at its last fill price and matches nothing. Raises ``ValueError`` when the plan has no usable NAV or a held
    name has no price at all."""
    if r.plan is None:
        return 0.0
    nav = r.plan.get("nav")
    if not _finite(nav) or float(nav) <= 0:
        raise ValueError(f"the plan of {r.fill_day} has no usable NAV")
    prices = r.plan.get("prices") or {}
    target = {str(s).upper(): float(w) for s, w in r.target_weights.items() if float(w) > 0}
    live = {s: float(q) * float(prices[s]) / float(nav) for s, q in r.held.items()
            if _finite(prices.get(s)) and float(prices[s]) > 0}
    unmatched = 0.0
    for s in set(r.held) - set(live):
        px = r.last_fill.get(s)
        if not _finite(px) or float(px) <= 0:
            raise ValueError(f"{s}, held at the {r.fill_day} rebalance, has no price")
        unmatched += abs(float(r.held[s])) * float(px) / float(nav)
    base = max(sum(live.values()) + unmatched, sum(target.values()))
    if base < _DEGENERATE:
        return 1.0  # an all-cash target and an empty book
    return sum(min(live.get(s, 0.0), w) for s, w in target.items()) / base


def rebalance_cash_short(r: Rebalance) -> float:
    """Worth of the buys still missing in the names that ran short of cash, as a share of the plan's NAV (item 1)."""
    if r.plan is None or not r.cash_names:
        return 0.0
    nav, prices, want = r.plan.get("nav"), r.plan.get("prices") or {}, r.plan.get("target_qty") or {}
    if not _finite(nav) or float(nav) <= 0:
        raise ValueError(f"the plan of {r.fill_day} has no usable NAV")
    short = 0.0
    for s in {str(x).upper() for x in r.cash_names}:
        missing = float(want.get(s, 0.0)) - float(r.held.get(s, 0.0))
        if missing <= 0:
            continue
        if not _finite(prices.get(s)):
            raise ValueError(f"the plan of {r.fill_day} has no price for {s}")
        short += missing * float(prices[s])
    return short / float(nav)


def overlap_test(rebalances: Sequence[Rebalance], not_yet_ended: Sequence[str] = ()) -> Dict[str, Any]:
    limit = f"above {OVERLAP_MIN:.0%} on every rebalance"
    if not rebalances:
        return _result(None, None, limit, "no finished rebalance in the window yet", n=0, not_yet_ended=list(not_yet_ended))
    by_day = {r.fill_day: rebalance_overlap(r) for r in rebalances}
    worst_day = min(by_day, key=lambda d: (by_day[d], d))
    low = [d for d, v in sorted(by_day.items()) if not v > OVERLAP_MIN + _TOL]
    missed = [r.fill_day for r in rebalances if r.plan is None]
    reason = f"lowest overlap {by_day[worst_day]:.2%} on {worst_day}, {len(by_day)} rebalance(s)"
    if missed:
        reason += f"; no plan was ever made for {', '.join(missed)}"
    return _result(not low, by_day[worst_day], limit, reason, n=len(by_day), by_day=by_day, below=low, missed=missed,
                   not_yet_ended=list(not_yet_ended))


def cash_test(rebalances: Sequence[Rebalance]) -> Dict[str, Any]:
    limit = f"at most {CASH_SHORT_MAX:.1%} of the sleeve left unbought for lack of cash"
    if not rebalances:
        return _result(None, None, limit, "no finished rebalance in the window yet", n=0)
    by_day = {r.fill_day: rebalance_cash_short(r) for r in rebalances}
    worst = max(by_day, key=lambda d: (by_day[d], d))
    over = [d for d, v in sorted(by_day.items()) if v > CASH_SHORT_MAX + _TOL]
    return _result(not over, by_day[worst], limit,
                   f"largest leftover {by_day[worst]:.3%} on {worst}, {len(by_day)} rebalance(s)",
                   n=len(by_day), over=over)


# ---------------------------------------------------------------------------
# Tracking error
# ---------------------------------------------------------------------------

def tracking_error_test(navs: Mapping[str, float], replay: Mapping[str, float], sessions: Sequence[str]) -> Dict[str, Any]:
    """Annualized tracking error over ``sessions`` (ISO days, in order; the first is the base close). A missing mark joins its
    neighbours into one observation over several sessions (item 5). A missing replay day is not measurable."""
    limit = f"below {TRACKING_ERROR_MAX:.0%} a year"
    days = [str(d) for d in sessions]
    absent = [d for d in days[1:] if not _finite(replay.get(d))]
    if absent:
        return _result(None, None, limit, f"no replay day for {absent[0]}"
                       + (f" and {len(absent) - 1} more" if len(absent) > 1 else ""), n=0)
    marked = [i for i, d in enumerate(days) if _finite(navs.get(d)) and float(navs[d]) > 0]
    obs: List[Tuple[float, int]] = []
    for a, b in zip(marked, marked[1:]):
        rep = 1.0
        for d in days[a + 1:b + 1]:
            rep *= 1.0 + float(replay[d])
        obs.append((float(navs[days[b]]) / float(navs[days[a]]) - rep, b - a))
    gaps = [d for i, d in enumerate(days) if i not in set(marked)]
    n = len(obs)
    if n < MIN_OBSERVATIONS:
        return _result(None, None, limit, f"{n} of the {MIN_OBSERVATIONS} observations needed", n=n, missing_marks=gaps)
    # e_i spans k_i sessions: mean k_i m and variance k_i s^2, so s^2 = sum((e_i - k_i m)^2 / k_i) / (n - 1).
    m = sum(e for e, _ in obs) / sum(k for _, k in obs)
    sd = math.sqrt(sum((e - k * m) ** 2 / k for e, k in obs) / (n - 1))
    te = (0.0 if sd < _DEGENERATE else sd) * math.sqrt(TRADING_DAYS_PER_YEAR)
    return _result(te < TRACKING_ERROR_MAX - _TOL, te, limit,
                   f"tracking error {te:.2%} a year from {n} observations, {len(gaps)} missing mark(s)",
                   n=n, missing_marks=gaps)


# ---------------------------------------------------------------------------
# Cost
# ---------------------------------------------------------------------------

def charged_cost(closed: Sequence[Mapping[str, Any]], open_entry_fees: Sequence[Any]) -> float:
    """Dollars the ledger charged: for each closed trade its price gain less its booked P&L (both legs' costs), plus the entry
    fees still carried by the open positions. Long only. Raises ``ValueError`` on an unusable row."""
    total = 0.0
    for t in closed:
        vals = [t.get(k) for k in ("qty", "entry_price", "exit_price", "realized_pnl")]
        if not all(_finite(v) for v in vals):
            raise ValueError(f"closed trade in {t.get('symbol')} has a missing value")
        q, entry, exit_, pnl = (float(v) for v in vals)
        total += abs(q) * (exit_ - entry) - pnl
    for f in open_entry_fees:
        if not _finite(f):
            raise ValueError("an open position has no entry fees on record")
        total += float(f)
    return total


def estimated_cost(orders: Sequence[Mapping[str, Any]], cost_model: Any) -> float:
    """What the replay's cost model charges for the same trades (no market cap and no impact, as ``simulate_book``). A trade
    with ``spread_paid`` filled at the real bid or ask, so its spread is in its price and in neither figure."""
    total = 0.0
    for o in orders:
        if not (_finite(o.get("price")) and float(o["price"]) > 0):
            raise ValueError(f"order in {o.get('symbol')} has no fill price")
        total += float(cost_model.calculate_cost(str(o["side"]).lower(), float(o["filled_qty"]), float(o["price"]),
                                                 **({"spread_paid": True} if o.get("spread_paid") else {}))["total_dollars"])
    return total


def cost_test(charged: float, estimated: float, n_orders: int, *, spread_paid_share: float = 0.0) -> Dict[str, Any]:
    limit = f"{COST_RATIO_MIN:g} to {COST_RATIO_MAX:g} times the model's estimate"
    if n_orders <= 0:
        return _result(None, None, limit, "no trade yet", n=0)
    if not (_finite(charged) and _finite(estimated)) or estimated < _DEGENERATE:
        return _result(None, None, limit, "the model's estimate is zero or unknown", n=n_orders)
    ratio = charged / estimated
    return _result(COST_RATIO_MIN - _TOL <= ratio <= COST_RATIO_MAX + _TOL, ratio, limit,
                   f"charged {ratio:.2f} times the estimate over {n_orders} trades", n=n_orders,
                   spread_paid_share=spread_paid_share)


# ---------------------------------------------------------------------------
# The group
# ---------------------------------------------------------------------------

def group_verdict(sleeves: Mapping[str, Mapping[str, Mapping[str, Any]]]) -> Dict[str, Any]:
    """``{"passes", "failed", "unmeasured"}`` over ``{sleeve: {test: result}}``. ``passes`` is None while anything is
    unmeasured, even beside a failure: a read is frozen whole or not at all."""
    failed, unmeasured = [], []
    for sid in sorted(sleeves):
        for t in TESTS:
            res = sleeves[sid].get(t) or {}
            p = res.get("passes")
            if p is None:
                unmeasured.append(f"{sid} {t}: {res.get('reason') or 'not computed'}")
            elif p is False:
                failed.append(f"{sid} {t}: {res.get('reason')}")
    if not sleeves:
        unmeasured.append("no sleeve to read")
    return {"passes": None if unmeasured else not failed, "failed": failed, "unmeasured": unmeasured}
