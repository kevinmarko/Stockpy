"""
InvestYo Quant Platform - Paper Account Store
=============================================
SQLite store tracking virtual cash balance, open positions, and order history
across process restarts for the FMP-based paper trading engine.
"""

import json
import logging
import math
import re
import shutil
import sqlite3
import threading
import uuid
from datetime import datetime, timezone, date
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple


from sqlalchemy import Boolean, Column, FetchedValue, Integer, String, Float, DateTime, UniqueConstraint, case, inspect, literal, text, Text, func
from sqlalchemy.orm import declarative_base, defer, deferred, sessionmaker, undefer

from db_config import resolve_database_url, create_db_engine, session_scope
from settings import settings
from execution.broker_base import AccountSnapshot, PositionSnapshot, OrderResult, OrderStatus

logger = logging.getLogger(__name__)


def _finite_or_none(value: Any) -> Any:
    """``value`` with every non-finite float replaced by None (recursively)."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): _finite_or_none(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_finite_or_none(v) for v in value]
    return value


def _parse_fill_context(raw: Any) -> Optional[Dict[str, Any]]:
    """A stored ``paper_orders.fill_context_json`` as a dict with every
    non-finite number null (strict-JSON safe for the API), or None when
    missing or unreadable. Never raises."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        out = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return _finite_or_none(out) if isinstance(out, dict) else None

# Position quantities near zero after a full sell can carry float noise
# (e.g. 1e-13 rather than exactly 0.0) -- see CLAUDE.md's "Degenerate-std
# guard convention": never compare a computed float to 0 with ==.
_QTY_EPSILON = 1e-9

# paper_orders statuses after which cash and the position have moved and the
# client_order_id is spent (apply_fill's idempotency, the overwrite guard,
# get_filled_order). A paper PARTIALLY_FILLED is terminal: the participation cap
# cancels the remainder (FMPPaperBroker has no resting book).
_TERMINAL_FILL_STATUSES = frozenset({
    OrderStatus.FILLED.value,
    OrderStatus.PARTIALLY_FILLED.value,
})
# paper_closed_trades.close_reason vocabulary guard (String(20)).
_CLOSE_REASON_RE = re.compile(r"[a-z][a-z0-9_]{0,19}")

# Option-contract multiplier: paper option prices (avg_entry_price, marks,
# fills) are stored per CONTRACT, i.e. per-share premium x 100.
_OPTION_MULTIPLIER = 100.0


def _is_option_symbol(sym: str) -> bool:
    return " " in sym and "$" in sym


def _marking_symbols(position_symbols: Iterable[str]) -> List[str]:
    """The stock symbols whose quotes mark these positions, sorted and unique
    (an option is marked from its underlying)."""
    out = set()
    for raw in position_symbols:
        sym = raw.upper().strip()
        out.add(sym.split()[0] if _is_option_symbol(sym) else sym)
    return sorted(out)


def _naive_utc_or_none(value: Any) -> Optional[datetime]:
    """A naive-UTC datetime from a DB value (a datetime, or SQLite's text
    form ``YYYY-MM-DD HH:MM:SS[.ffffff]`` from a raw ``text()`` query)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return value
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _reserved_short_proceeds(positions: Iterable[Any]) -> float:
    """Cash held against open STOCK short positions: ``sum(|qty| x avg_entry_price)``
    over rows with ``qty < 0`` whose symbol is not an option contract.

    A short sale's proceeds land in ``cash_balance`` but are not free cash: a
    real broker holds them against the short (Reg T), and a cash-collateralised
    paper short (the forward-test sleeves) promised exactly that. Without this
    reserve a $100k account could short $100k and then spend the proceeds on
    $199k of longs (3.00x gross;
    docs/known_issues/paper_short_proceeds_spendable_2026_11.md). The reserve
    uses the proceeds actually received (entry price), never a live mark, so
    no network read happens under the account lock. Option shorts keep their
    own collateral rules (``apply_multi_leg_fill``) and are not counted.
    """
    total = 0.0
    for p in positions:
        try:
            qty = float(p.qty)
            px = float(p.avg_entry_price)
        except (TypeError, ValueError):
            continue
        if qty < -_QTY_EPSILON and not _is_option_symbol(str(p.symbol).upper().strip()):
            if math.isfinite(qty) and math.isfinite(px):
                total += abs(qty) * px
    return total


class _MarkedPrices(dict):
    """``_resolve_position_prices``' result: symbol -> mark, plus ``unpriced``,
    the symbols that marking valued at cost (no live quote/chain data).

    The unpriced list travels WITH the prices it describes, so a reader never
    has to read ``PaperAccountStore.last_unpriced_symbols`` after the fact
    (another call on the same store could have replaced it in between).
    A plain dict (e.g. a test double patched over ``_resolve_position_prices``)
    has no ``unpriced``; callers then fall back to the attribute.
    """

    unpriced: Tuple[str, ...] = ()


def _unpriced_of(prices: Dict[str, float], fallback: Iterable[str]) -> List[str]:
    """The unpriced symbols that came with ``prices`` (see ``_MarkedPrices``)."""
    marked = getattr(prices, "unpriced", None)
    if isinstance(prices, _MarkedPrices) and marked is not None:
        return list(marked)
    return list(fallback or [])


def _unpriced_exposure_fields(
    positions: Iterable[Any], prices: Dict[str, float], unpriced: Iterable[str],
) -> Dict[str, Any]:
    """``AccountSnapshot`` unpriced fields for ``positions`` marked at ``prices``.

    ``unpriced_value`` is the gross ``|qty x price|`` this marking put into
    equity for every row whose symbol is in ``unpriced`` (the cost-basis
    fallback; ``prices`` is the price ``get_account`` itself multiplies by).
    A non-finite or unreadable qty/price on such a row makes the value
    unmeasurable: ``None`` (the risk gate then fails closed for a
    risk-increasing order; CONSTRAINT #4/#6). ``unpriced_has_short`` is True
    when one of those rows is short. Pure, no I/O.
    """
    names = {str(s).upper().strip() for s in (unpriced or [])}
    if not names:
        return {"unpriced_value": 0.0, "unpriced_symbols": (), "unpriced_has_short": False}
    total: Optional[float] = 0.0
    has_short = False
    for p in positions or []:
        try:
            sym = str(p.symbol).upper().strip()
        except Exception:  # noqa: BLE001 -- unreadable row: cannot tell, so unmeasured
            total = None
            continue
        if sym not in names:
            continue
        try:
            qty = float(p.qty)
            px = float(prices.get(sym, p.avg_entry_price))
        except (TypeError, ValueError):
            total = None
            continue
        if not (math.isfinite(qty) and math.isfinite(px)):
            total = None
            continue
        if qty < 0:
            has_short = True
        if total is not None:
            total += abs(qty * px)
    return {
        "unpriced_value": total,
        "unpriced_symbols": tuple(sorted(names)),
        "unpriced_has_short": has_short,
    }


def _fetch_stock_prices(symbols: List[str]) -> Dict[str, float]:
    """Live spot prices for ``symbols`` -- the single stock-quote seam for
    paper-position marking.

    Routes through ``pilots.price_provider.get_latest_prices`` ->
    ``CompositeProvider.get_quotes_batch``: one ``/batch-quote`` request for
    every cache miss, the in-process quote TTL cache, and the FMP -> yfinance
    fallback chain. A symbol with no real, positive, finite
    quote is ABSENT from the result (never a fabricated 0.0). Never raises.
    """
    if not symbols:
        return {}
    try:
        from pilots.price_provider import get_latest_prices

        return get_latest_prices(list(symbols))
    except Exception as exc:  # noqa: BLE001 -- never let a quote hiccup crash marking
        logger.warning("paper marking: stock quote fetch failed for %s: %s", symbols, exc)
        return {}


# Unpriced-marks warning dedupe: get_account() and get_open_positions() each
# resolve prices, so one pipeline step logged the same warning 2-3x. WARNING
# once per (ET date, set of unpriced symbols) per process, DEBUG on repeats.
_UNPRICED_WARNED: set = set()
_UNPRICED_WARNED_LOCK = threading.Lock()


def _warn_unpriced_once(unpriced: List[str]) -> None:
    """Log the unpriced-marks warning once per (ET date, symbol set); repeats
    go to DEBUG. Valuation is untouched (cost basis + the unpriced flag)."""
    try:
        from zoneinfo import ZoneInfo
        et_date = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    except Exception:  # noqa: BLE001 -- a clock/tz problem must not hide the warning
        et_date = ""
    key = (et_date, frozenset(unpriced))
    with _UNPRICED_WARNED_LOCK:
        repeat = key in _UNPRICED_WARNED
        _UNPRICED_WARNED.add(key)
    log = logger.debug if repeat else logger.warning
    log(
        "paper marking: no live mark for %d position(s) %s; valued at cost basis "
        "and flagged unpriced.%s", len(unpriced), unpriced,
        " (repeat)" if repeat else "",
    )


_OPTION_CHAIN_CACHE: Dict[tuple, tuple] = {}
_OPTION_CHAIN_CACHE_LOCK = __import__("threading").Lock()


def _fetch_option_chain(underlying: str, expiration: str) -> Any:
    """The option-chain seam for paper-position marking, with an in-process
    TTL cache (``settings.PAPER_OPTION_MARK_CACHE_SECONDS``) so a 1 Hz risk
    stream or a per-tick daemon equity sample doesn't re-download the same
    chain every call. Failures (``None``) are cached too, for the same TTL,
    so an unavailable chain isn't retried on every tick. Never raises.
    """
    import time

    key = (underlying.upper(), expiration)
    ttl = float(getattr(settings, "PAPER_OPTION_MARK_CACHE_SECONDS", 60.0) or 0.0)
    now = time.monotonic()
    with _OPTION_CHAIN_CACHE_LOCK:
        hit = _OPTION_CHAIN_CACHE.get(key)
        if hit is not None and (now - hit[0]) < ttl:
            return hit[1]
    chain = None
    try:
        from data.market_data import get_options_provider

        chain = get_options_provider().fetch_options_chain(underlying.upper(), expiration)
    except Exception as exc:  # noqa: BLE001
        logger.warning("paper marking: option chain fetch failed for %s %s: %s", underlying, expiration, exc)
        chain = None
    with _OPTION_CHAIN_CACHE_LOCK:
        _OPTION_CHAIN_CACHE[key] = (now, chain)
    return chain


def _positive_finite(value: Any) -> Optional[float]:
    import math

    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if (math.isfinite(v) and v > 0.0) else None


def _finite_float(value: Any) -> Optional[float]:
    """``float(value)`` when finite, else None (never a fabricated 0.0)."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _option_chain_row(underlying: str, exp_str: str, strike: float, opt_type: str) -> Any:
    """The live chain row for one contract, or ``None``."""
    is_call = str(opt_type).lower().startswith("c")
    chain = _fetch_option_chain(underlying, exp_str)
    table = getattr(chain, "calls" if is_call else "puts", None) if chain is not None else None
    try:
        if table is not None and len(table) > 0 and "strike" in table.columns:
            matches = table[(table["strike"].astype(float) - float(strike)).abs() < 1e-6]
            if len(matches) > 0:
                return matches.iloc[0]
    except Exception:  # noqa: BLE001
        pass
    return None


def resolve_option_iv(underlying: str, exp_str: str, strike: float, opt_type: str) -> Optional[float]:
    """The contract's own live implied volatility from the (cached) option
    chain, or ``None`` when no real, positive, finite IV exists. Callers must
    treat ``None`` as "Greeks/model price unavailable" -- never substitute a
    fixed volatility."""
    row = _option_chain_row(underlying, exp_str, strike, opt_type)
    return _positive_finite(row.get("impliedVolatility")) if row is not None else None


def _bs_price_per_share(
    spot: float, strike: float, exp_date: date, opt_type: str, iv: float, now: datetime
) -> Optional[float]:
    try:
        from data.option_symbols import black_scholes_price

        expiry_dt = datetime.combine(exp_date, datetime.min.time()).replace(
            hour=20, tzinfo=timezone.utc  # 16:00 ET close, approx.
        )
        now_utc = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        t_years = max(0.0, (expiry_dt - now_utc).total_seconds()) / (365.0 * 86400.0)
        price = black_scholes_price(
            spot=spot, strike=float(strike), t_years=t_years, sigma=iv,
            option_type="call" if str(opt_type).lower().startswith("c") else "put",
            r=float(getattr(settings, "OPTIONS_RISK_FREE_RATE", 0.045)),
        )
        return _positive_finite(price)
    except Exception:  # noqa: BLE001
        return None


def resolve_option_price_per_share(
    underlying: str,
    exp_str: str,
    strike: float,
    opt_type: str,
    spot: Optional[float],
    now: Optional[datetime] = None,
    *,
    side: Optional[str] = None,
    prefer_model: bool = False,
) -> Optional[float]:
    """Real per-SHARE price for one option contract, or ``None`` when no
    real data supports one. Never a fixed-volatility model price.

    Order of preference:
      1. Expired contract -> intrinsic value from ``spot``.
      2. A marketable live quote for ``side``: ``"buy"`` -> ask,
         ``"sell"`` -> bid (a paper fill crosses the spread like a real one).
      3. Live bid/ask midpoint.
      4. Black-Scholes on the contract's OWN live implied volatility
         (``resolve_option_iv``) and ``settings.OPTIONS_RISK_FREE_RATE``.
      5. Last trade price.

    ``prefer_model=True`` puts step 4 first -- for what-if valuation at a
    caller-supplied ``spot`` (a scenario spot), where a live quote reflects
    today's spot, not the scenario's.
    """
    now = now or datetime.now(timezone.utc)
    try:
        exp_date = datetime.strptime(exp_str, "%Y-%m-%d").date()
    except Exception:
        return None
    is_call = str(opt_type).lower().startswith("c")

    if exp_date < now.date():
        # No usable (finite, > 0) spot means no price, never a made-up one:
        # `max(0.0, nan - strike)` is 0.0 (an option marked worthless on a NaN
        # quote) and +inf gave inf. Same rule as settle_expired_options.
        spot_val = _positive_finite(spot)
        if spot_val is None:
            return None
        return max(0.0, spot_val - strike) if is_call else max(0.0, strike - spot_val)

    row = _option_chain_row(underlying, exp_str, strike, opt_type)
    if row is None:
        return None

    iv = _positive_finite(row.get("impliedVolatility"))

    def _model() -> Optional[float]:
        if iv is None or spot is None:
            return None
        return _bs_price_per_share(spot, strike, exp_date, opt_type, iv, now)

    if prefer_model:
        px = _model()
        if px is not None:
            return px

    bid = _positive_finite(row.get("bid"))
    ask = _positive_finite(row.get("ask"))
    side_l = (side or "").lower()
    if side_l == "buy" and ask is not None:
        return ask
    if side_l == "sell" and bid is not None:
        return bid
    if bid is not None and ask is not None and ask >= bid:
        return (bid + ask) / 2.0

    px = _model()
    if px is not None:
        return px
    return _positive_finite(row.get("lastPrice"))


def _option_mark_per_share(
    underlying: str,
    exp_str: str,
    strike: float,
    opt_type: str,
    spot: Optional[float],
    now: datetime,
) -> Optional[float]:
    """Real per-SHARE mark (no side: intrinsic if expired, else bid/ask mid,
    else Black-Scholes on the contract's live IV, else last trade), or
    ``None`` -- the caller then values the position at cost and flags it
    unpriced. See ``resolve_option_price_per_share``."""
    return resolve_option_price_per_share(underlying, exp_str, strike, opt_type, spot, now)

Base = declarative_base()

#: The paper ledgers (``PaperAccountStore(ledger=...)``): the main FMP paper
#: account, the separate paper-lab ledger (execution/paper_lab_ledger.py), the
#: separate paper-sleeves ledger (execution/paper_sleeves_ledger.py) and the
#: agent-test ledger (execution/paper_agent_ledger.py).
LEDGER_MAIN = "main"
LEDGER_LAB = "lab"
LEDGER_SLEEVES = "sleeves"
LEDGER_AGENT = "agent"
_LEDGERS = frozenset({LEDGER_MAIN, LEDGER_LAB, LEDGER_SLEEVES, LEDGER_AGENT})

class PaperAccount(Base):
    __tablename__ = 'paper_account'
    
    id = Column(Integer, primary_key=True)  # always 1
    cash_balance = Column(Float, nullable=False)


class PaperPosition(Base):
    __tablename__ = 'paper_positions'
    
    symbol = Column(String(64), primary_key=True)
    strategy_id = Column(String(100), primary_key=True, default="untagged")
    pilot_id = Column(String(100), nullable=True)
    experiment_arm = Column(String(100), nullable=True)
    qty = Column(Float, nullable=False)
    avg_entry_price = Column(Float, nullable=False)
    # Real open time of this position, set when it is first opened from flat
    # (or re-opened after a full flip through zero) and left untouched while
    # averaging in. NULL only for a legacy/migrated position whose true entry
    # time is genuinely unknown -- never fabricated (CONSTRAINT #4).
    entry_ts = Column(DateTime, nullable=True)
    # Retrospective Learning Loop (M1): Forward-only pointer to entry decision context
    entry_snapshot_id = Column(String(64), nullable=True)
    # Cumulative entry commission + fees still attributable to the OPEN qty
    # (charged to cash at the fill). Prorated into realized_pnl when the
    # position closes, so a closed trade's P&L is net of BOTH legs' costs.
    # Rows that predate this column default to 0.0: their entry fees are
    # genuinely unknown (never recorded), so those closes stay net of the
    # exit cost only, as before. ``deferred`` keeps it out of the default
    # SELECT, so a read-only store on a not-yet-migrated database (the
    # ALTER runs only in write mode) can still load positions; only the
    # write paths, which always run the migration first, touch it.
    entry_fees = deferred(Column(Float, nullable=True, default=0.0))



class PaperOrder(Base):
    __tablename__ = 'paper_orders'
    
    client_order_id = Column(String(100), primary_key=True)
    broker_order_id = Column(String(100), nullable=True)
    symbol = Column(String(64), nullable=False)
    side = Column(String(10), nullable=False)
    qty = Column(Float, nullable=False)
    target_qty = Column(Float, nullable=True)
    filled_qty = Column(Float, nullable=False, default=0.0)
    filled_avg_price = Column(Float, nullable=True)
    status = Column(String(20), nullable=False)
    strategy_id = Column(String(100), nullable=True)
    pilot_id = Column(String(100), nullable=True)
    experiment_arm = Column(String(100), nullable=True)
    leg_group_id = Column(String(100), nullable=True)
    order_kind = Column(String(20), nullable=True)
    # The paper broker's per-order fill context (OrderResult.fill_context:
    # participation cap, ADV, square-root impact bps, notes) as JSON, on
    # filled / partially filled rows from 2026-11 on. NULL = not recorded
    # (an older row, a reject, or a caller with no context). Telemetry only.
    # Deferred: a read-only store can open a ledger no writer has migrated
    # yet, and an eagerly loaded missing column fails every PaperOrder query
    # there. Readers that want it undefer it after _has_fill_context_column.
    fill_context_json = deferred(Column(Text, nullable=True))
    timestamp = Column(DateTime, nullable=False, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))


class PaperClosedTrade(Base):
    __tablename__ = 'paper_closed_trades'
    # No RETURNING of server-side values after INSERT: partial_close is a
    # FetchedValue column that may be missing (see below); it is loaded only
    # when read.
    __mapper_args__ = {"eager_defaults": False}
    
    trade_id = Column(Integer, primary_key=True, autoincrement=True)
    strategy_id = Column(String(100), nullable=True)
    pilot_id = Column(String(100), nullable=True)
    experiment_arm = Column(String(100), nullable=True)
    symbol = Column(String(64), nullable=False)
    side = Column(String(10), nullable=False)
    qty = Column(Float, nullable=False)
    entry_ts = Column(DateTime, nullable=True)
    entry_price = Column(Float, nullable=False)
    exit_ts = Column(DateTime, nullable=False, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    exit_price = Column(Float, nullable=False)
    commission = Column(Float, nullable=False, default=0.0)
    realized_pnl = Column(Float, nullable=False)
    # Nullable: undefined (None/NaN), never fabricated, when avg_entry_price
    # is degenerate (<=0 -- see scripts/purge_corrupt_paper_options.py for
    # why real production rows can have this) -- CONSTRAINT #4.
    realized_pnl_pct = Column(Float, nullable=True)
    holding_period_days = Column(Float, nullable=True)
    close_reason = Column(String(20), nullable=False)
    leg_group_id = Column(String(100), nullable=True)
    # Exit decision context (execution/trade_context.py) for pipeline closes:
    # the exit Action Signal and the row it came from. None when no context
    # was supplied (manual closes, rolls, expiry, pre-2026-10 rows).
    exit_context_json = Column(Text, nullable=True)
    # True when this close left part of the position open (a partial fill of
    # an exit capped by the paper participation cap, or a trim): the next
    # close(s) of the same position (strategy_id, symbol, side, entry_ts)
    # complete ONE round trip, which the freeze count and Kelly merge
    # (execution/model_trade_policy.py::merge_round_trips). NULL on rows
    # written before 2026-11-26 -- never back-filled, so no existing trade is
    # regrouped.
    # Deferred: never in a plain SELECT, so a read-only store on a database
    # the writer has not migrated yet keeps working (get_full_closed_trades
    # reads it only when the column exists). FetchedValue (no DDL change):
    # an INSERT that leaves it unset omits the column instead of sending
    # NULL, so _record_closed_trade still works if its migration failed.
    partial_close = deferred(Column(Boolean, nullable=True, server_default=FetchedValue()))

    # Retrospective Learning Loop (M1) additive fields
    entry_snapshot_id = Column(String(64), nullable=True)
    bridge_status = Column(String(20), nullable=False, default="not_attempted")
    bridged_trade_id = Column(Integer, nullable=True)
    bridge_error = Column(Text, nullable=True)
    bridged_at = Column(DateTime, nullable=True)


class PaperEntrySnapshot(Base):
    __tablename__ = 'paper_entry_snapshots'

    snapshot_id = Column(String(64), primary_key=True, default=lambda: str(uuid.uuid4()))
    trade_id = Column(String(100), nullable=True)
    symbol = Column(String(64), nullable=False)
    strategy_id = Column(String(100), nullable=True, default="untagged")
    pilot_id = Column(String(100), nullable=True)
    experiment_arm = Column(String(100), nullable=True)
    entry_ts = Column(DateTime, nullable=False)
    entry_price = Column(Float, nullable=False)
    side = Column(String(10), nullable=False)
    qty = Column(Float, nullable=False)
    client_order_id = Column(String(100), nullable=True, index=True)
    provenance = Column(String(20), nullable=False, default="unknown")
    provenance_tag = Column(String(100), nullable=True)
    conviction = Column(Float, nullable=True)
    macro_regime = Column(String(50), nullable=True)
    signal_score = Column(Float, nullable=True)
    raw_forecast = Column(Float, nullable=True)
    forecast_model = Column(String(50), nullable=True)
    key_indicators_json = Column(Text, nullable=True)
    decision_rationale = Column(Text, nullable=True)
    created_at = Column(
        DateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc).replace(tzinfo=None),
    )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "trade_id": self.trade_id,
            "symbol": self.symbol,
            "strategy_id": self.strategy_id,
            "pilot_id": self.pilot_id,
            "experiment_arm": self.experiment_arm,
            "entry_ts": self.entry_ts.replace(tzinfo=timezone.utc).isoformat() if self.entry_ts else None,
            "entry_price": self.entry_price,
            "side": self.side,
            "qty": self.qty,
            "client_order_id": self.client_order_id,
            "provenance": self.provenance,
            "provenance_tag": self.provenance_tag,
            "conviction": self.conviction,
            "macro_regime": self.macro_regime,
            "signal_score": self.signal_score,
            "raw_forecast": self.raw_forecast,
            "forecast_model": self.forecast_model,
            "key_indicators_json": self.key_indicators_json,
            "decision_rationale": self.decision_rationale,
            "created_at": self.created_at.replace(tzinfo=timezone.utc).isoformat() if self.created_at else None,
        }


#: ``paper_corporate_actions.action_type`` values.
CORPORATE_ACTION_SPLIT = "split"
CORPORATE_ACTION_DIVIDEND = "dividend"
#: FMP ``splitType`` values that change the share count by numerator /
#: denominator and nothing else: applied as a split. Checked against the live
#: FMP splits calendar on 2026-11-26 (e.g. VABK 27:25 "stock-dividend",
#: NWSZF 11:10 "bonus-issue", EMBJ 4:1 "adr-change"). A blank type (seen on
#: small-cap reverse splits) is applied too, but flagged for review.
SPLIT_LIKE_TYPES = frozenset({"stock-split", "stock-dividend", "bonus-issue", "adr-change"})
#: FMP ``splitType`` values that are NOT a change of share count for the
#: holder: never applied as a split (a spin-off leaves the parent shares as
#: they are and hands out shares of a new company, which this ledger cannot
#: see), only flagged for review.
NOT_A_SPLIT_TYPES = frozenset({"spin-off"})
#: ``paper_corporate_action_effects.status`` values.
CA_EFFECT_APPLIED = "applied"    # split adjusted the position / leg
CA_EFFECT_SKIPPED = "skipped"    # eligible-looking but not adjusted (reason says why)
CA_EFFECT_ACCRUED = "accrued"    # dividend entitlement booked, cash not yet moved
CA_EFFECT_PAID = "paid"          # dividend cash moved on the pay date


class PaperCorporateAction(Base):
    """One applied corporate action (split or cash dividend) per symbol and
    ex-date. The primary key is the exactly-once guard: the row is inserted in
    the SAME transaction as the position/cash changes, so a second attempt
    (restart, retry, a second cycle that day, another process) hits the key
    and rolls back without touching anything."""
    __tablename__ = 'paper_corporate_actions'

    symbol = Column(String(64), primary_key=True)
    ex_date = Column(String(10), primary_key=True)       # YYYY-MM-DD (ET calendar date)
    action_type = Column(String(16), primary_key=True)   # "split" | "dividend"
    numerator = Column(Float, nullable=True)             # split only
    denominator = Column(Float, nullable=True)           # split only
    ratio = Column(Float, nullable=True)                 # split only: numerator / denominator
    amount_per_share = Column(Float, nullable=True)      # dividend only: raw declared $/share
    pay_date = Column(String(10), nullable=True)         # dividend only: date cash moves
    pay_date_source = Column(String(16), nullable=True)  # "fmp_payment_date" | "ex_date_fallback"
    source = Column(String(32), nullable=False, default="fmp")
    applied_at = Column(DateTime, nullable=False)
    positions_applied = Column(Integer, nullable=False, default=0)
    positions_skipped = Column(Integer, nullable=False, default=0)
    shadow_legs_adjusted = Column(Integer, nullable=False, default=0)
    detail_json = Column(Text, nullable=True)


class PaperCorporateActionEffect(Base):
    """What one corporate action did to one paper position (or why it did
    not). Dividends carry the cash ``amount`` (positive = received by a long,
    negative = owed by a short) attributed to ``strategy_id``; they are income
    on the account, never a trade (no paper_orders row, no closed trade, no
    transactions_store row)."""
    __tablename__ = 'paper_corporate_action_effects'

    id = Column(Integer, primary_key=True, autoincrement=True)
    symbol = Column(String(64), nullable=False, index=True)
    ex_date = Column(String(10), nullable=False)
    action_type = Column(String(16), nullable=False)
    strategy_id = Column(String(100), nullable=True, index=True)
    pilot_id = Column(String(100), nullable=True)
    experiment_arm = Column(String(100), nullable=True)
    status = Column(String(16), nullable=False)
    reason = Column(String(200), nullable=True)
    qty_before = Column(Float, nullable=True)
    qty_after = Column(Float, nullable=True)
    avg_before = Column(Float, nullable=True)
    avg_after = Column(Float, nullable=True)
    eligible_qty = Column(Float, nullable=True)          # dividend: qty held at the prior close
    amount = Column(Float, nullable=True)                # dividend: signed cash
    pay_date = Column(String(10), nullable=True)
    created_at = Column(DateTime, nullable=False)
    paid_at = Column(DateTime, nullable=True)


class PaperCorporateActionCheck(Base):
    """A successful FMP corporate-action fetch for one symbol in one ET
    session: later cycles that session do not refetch it. A failed fetch
    writes no row, so the next cycle retries."""
    __tablename__ = 'paper_corporate_action_checks'

    symbol = Column(String(64), primary_key=True)
    session_date = Column(String(10), primary_key=True)
    action_type = Column(String(16), primary_key=True)
    checked_at = Column(DateTime, nullable=False)


class PaperCorporateActionFullCheck(Base):
    """The last FULL per-symbol FMP ``/splits`` check of one symbol on this
    ledger: the ET session it ran and the corporate-action anchor (earliest
    booked instant) it covered. The paper-lab ledger's split calendar gate
    (``execution/paper_corporate_actions.py``) reads it to tell a symbol whose
    full split history was recently read from one that never was. One row per
    ``(symbol, action_type)``, upserted; kept across ``reset_account`` like the
    check markers (it only ever lets a later cycle skip a call, and a
    reset account's later anchors are not earlier than the stored one)."""
    __tablename__ = 'paper_corporate_action_full_checks'

    symbol = Column(String(64), primary_key=True)
    action_type = Column(String(16), primary_key=True)
    session_date = Column(String(10), nullable=False)
    anchor_utc = Column(DateTime, nullable=False)
    checked_at = Column(DateTime, nullable=False)


#: ``PaperTradeExclusion.source`` of a close a late split could not match.
UNVERIFIED_SOURCE_SPLIT_UNMATCHED = "paper_split_unmatched"


class UnresolvedUnverifiedCloses(RuntimeError):
    """``reset_account`` refused: these unverified-close markers are still
    unresolved (``trade_ids``). See ``PaperAccountStore.reset_account``."""

    def __init__(self, trade_ids: List[int]):
        self.trade_ids = list(trade_ids)
        super().__init__(
            f"paper account reset refused: {len(self.trade_ids)} unverified close(s) are unresolved "
            f"(paper trade ids {self.trade_ids}). Resolve each with "
            "PaperAccountStore.resolve_unverified_close first: a reset would delete the paper close "
            "while its Kelly ledger row stays, letting the unverified trade back into Kelly.")


class PaperTradeExclusion(Base):
    """A paper close whose booked result could not be verified, excluded from
    the track record (freeze count, probe gate) and from Kelly until the
    operator resolves it (operator decision 2026-11-26).

    Written by ``_mark_unverified_closes`` when a late stock split's replay
    cannot match the post-ex closes to the order history
    (``closed_trades_unmatched``): those closes stay on the old share basis
    (and may hold a missed reverse split's phantom shares). Every reader reads
    it through ``execution.model_trade_policy.read_unverified_closes``; only
    rows with ``resolved_at`` NULL exclude. ``resolve_unverified_close`` sets
    ``resolved_at`` / ``resolution``: the trade then counts again. The row is
    kept as the audit trail. The table name is
    ``model_trade_policy.UNVERIFIED_CLOSES_TABLE``."""
    __tablename__ = 'paper_trade_exclusions'

    trade_id = Column(Integer, primary_key=True)          # paper_closed_trades.trade_id
    symbol = Column(String(64), nullable=False)
    strategy_id = Column(String(100), nullable=True)
    side = Column(String(10), nullable=True)
    entry_ts = Column(DateTime, nullable=True)
    reason = Column(Text, nullable=False)
    source = Column(String(40), nullable=False)
    created_at = Column(DateTime, nullable=False)
    resolved_at = Column(DateTime, nullable=True)
    resolution = Column(Text, nullable=True)


class PaperPositionExitState(Base):
    """Per-entry exit state of an open paper position for rule study S5's
    adoption keys (``PAPER_PIPELINE_TRAILING_STOP_ENABLED`` /
    ``PAPER_PIPELINE_TIME_STOP_SESSIONS``; D2 S5 PR 3, plan section 5.3).

    One row per ``(strategy_id, symbol, entry_ts)``: a position reopened
    from flat has a new ``entry_ts`` and starts fresh. Written only by
    ``main_orchestrator._execute_broker_orders`` for main_pipeline, only
    while a key is on, behind the cycle's persist gate. A side table, not
    ``paper_positions`` columns: that table's migration history is delicate
    (``_migrate_paper_positions_schema``) and this state is per entry.

    * ``high_water_price`` / ``high_water_at``: the trailing stop's mark,
      seeded at the entry price, only ever raised (a guard-failing price
      bumps ``guard_skips`` instead). A split moves it to the new share basis
      (``_adjust_exit_state_for_split``).
    * ``time_stop_sessions`` / ``time_stop_due_date``: the session count the
      due date (an ET date) was computed for; NULL due = calendar unknown,
      recomputed next cycle. A changed count recomputes it.
    * ``time_stop_wait_cycles``: cycles a due time stop waited for a usable,
      guard-passing price (operator answer 4)."""
    __tablename__ = "paper_position_exit_state"
    __table_args__ = (
        UniqueConstraint("strategy_id", "symbol", "entry_ts", name="uq_paper_position_exit_state_entry"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    strategy_id = Column(String(100), nullable=False)
    symbol = Column(String(64), nullable=False)
    entry_ts = Column(DateTime, nullable=False)
    high_water_price = Column(Float, nullable=True)
    high_water_at = Column(DateTime, nullable=True)
    guard_skips = Column(Integer, nullable=False, default=0)
    time_stop_sessions = Column(Integer, nullable=True)
    time_stop_due_date = Column(String(10), nullable=True)
    time_stop_wait_cycles = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, nullable=False)
    updated_at = Column(DateTime, nullable=False)


#: ``PaperAccountStore.exit_state`` field names (one dict per open position).
EXIT_STATE_FIELDS = ("high_water_price", "high_water_at", "guard_skips", "time_stop_sessions",
                     "time_stop_due_date", "time_stop_wait_cycles")


_OPTION_SYMBOL_REGEX = re.compile(
    r"^([A-Z0-9]+)\s+(\d{4}-\d{2}-\d{2})\s+\$?(\d+(?:\.\d+)?)\s+(CALL|PUT)$",
    re.IGNORECASE,
)



def _invalid_option_order_inputs(
    net_cash_impact: Any,
    commission_and_fees: Any,
    collateral_required: Any,
) -> Optional[str]:
    """Reason string when a multi-leg/roll order's cash inputs are unusable,
    else None. NaN passes `x < 0` / `x > 0` comparisons silently, so every
    value is checked for finiteness first (CLAUDE.md: NaN never passes a
    clamp). ``collateral_required`` may be None (no collateral needed)."""
    try:
        nci = float(net_cash_impact)
        fees = float(commission_and_fees)
    except (TypeError, ValueError):
        return "net_cash_impact/commission_and_fees not numeric"
    if not math.isfinite(nci):
        return "net_cash_impact not finite"
    if not (math.isfinite(fees) and fees >= 0.0):
        return "commission_and_fees not finite and >= 0"
    if collateral_required is not None:
        try:
            coll = float(collateral_required)
        except (TypeError, ValueError):
            return "collateral_required not numeric"
        if not math.isfinite(coll):
            return "collateral_required not finite"
    return None

# Read-only engines shared by the Pilots API's paper reads, keyed by database
# URL (plus the Postgres read-only DSN, so a change to it builds a new engine).
# One engine per database instead of one per request: on Postgres that is one
# connection pool rather than a new pool per request; on SQLite (NullPool, a
# fresh connection per checkout) it saves building the engine each time.
# Tests: every test resolves its own temp DB URL, so tests never share an
# engine; ``reset_shared_readonly_engines`` disposes them after each test
# (root conftest's ``_reset_network_source_caches_in_tests``) and the dict is
# in ``tests/_process_global_caches.py`` RESETTABLE.
_SHARED_READONLY_ENGINES: Dict[Tuple[str, str], Any] = {}
_SHARED_READONLY_LOCK = threading.Lock()


def shared_readonly_engine(db_url: Optional[str] = None) -> Any:
    """The process's read-only engine for ``db_url`` (default: the resolved
    database), built on first use with ``db_config.create_readonly_db_engine``.

    Never dispose it: other requests are using it. Build failures are not
    cached (the next call tries again)."""
    url = db_url or resolve_database_url()
    key = (url, str(getattr(settings, "MCP_DATABASE_URL_RO", None) or ""))
    with _SHARED_READONLY_LOCK:
        engine = _SHARED_READONLY_ENGINES.get(key)
        if engine is None:
            from db_config import create_readonly_db_engine

            engine = create_readonly_db_engine(url)
            _SHARED_READONLY_ENGINES[key] = engine
        return engine


def reset_shared_readonly_engines() -> None:
    """Dispose and forget every shared read-only engine (tests, and anything
    that must drop pooled connections, e.g. after the database moved)."""
    with _SHARED_READONLY_LOCK:
        engines = list(_SHARED_READONLY_ENGINES.values())
        _SHARED_READONLY_ENGINES.clear()
    for engine in engines:
        try:
            engine.dispose()
        except Exception as exc:  # noqa: BLE001 -- cleanup never raises
            logger.debug("paper store: shared engine dispose failed: %s", exc)


# Secondary indexes for the per-cycle and Paper Broker reads (efficiency review
# 2026-11, E1: .claude/efficiency_review_2026_11_findings.md). Without them every
# per-strategy read the sleeves run each cycle (closed_trade_stats_by_strategy,
# strategies_with_orders_between, count_filled_buys_between, count_closed_trades)
# and every "newest N" list read (get_full_orders / get_full_closed_trades) scans
# the whole table, which grows with every sleeve order. Created in write mode
# (_ensure_read_indexes), IF NOT EXISTS, so an existing database gets them at the
# next write-mode construction. They change no result, only the query plan.
_READ_INDEX_DDL = (
    ("paper_orders (strategy_id, timestamp)",
     "CREATE INDEX IF NOT EXISTS ix_paper_orders_strategy_ts "
     "ON paper_orders (strategy_id, timestamp)"),
    ("paper_orders (timestamp)",
     "CREATE INDEX IF NOT EXISTS ix_paper_orders_ts ON paper_orders (timestamp)"),
    ("paper_closed_trades (strategy_id)",
     "CREATE INDEX IF NOT EXISTS ix_paper_closed_trades_strategy "
     "ON paper_closed_trades (strategy_id)"),
    ("paper_closed_trades (symbol, exit_ts)",
     "CREATE INDEX IF NOT EXISTS ix_paper_closed_trades_symbol_exit "
     "ON paper_closed_trades (symbol, exit_ts)"),
    # get_full_closed_trades(symbol=None): ORDER BY exit_ts DESC LIMIT n over the
    # whole table. The (symbol, exit_ts) index cannot serve it (symbol leads).
    ("paper_closed_trades (exit_ts)",
     "CREATE INDEX IF NOT EXISTS ix_paper_closed_trades_exit_ts "
     "ON paper_closed_trades (exit_ts)"),
)


def _other_ledger_url(ledger: str) -> Optional[str]:
    """The database URL the lab or sleeves ledger resolves to (through its
    module's redirectable resolver), or None when it has none. Used only to
    refuse building one separate ledger on the other's database. Never raises."""
    try:
        if ledger == LEDGER_LAB:
            from execution.paper_lab_ledger import resolve_paper_lab_database_url as _r
        elif ledger == LEDGER_SLEEVES:
            from execution.paper_sleeves_ledger import resolve_paper_sleeves_database_url as _r
        elif ledger == LEDGER_AGENT:
            from execution.paper_agent_ledger import resolve_paper_agent_database_url as _r
        else:
            return None
        url, _reason = _r()
        return url
    except Exception as exc:  # noqa: BLE001
        logger.debug("paper store: %s ledger URL unresolved: %s", ledger, exc)
        return None


class PaperAccountStore:

    def __init__(self, db_url: Optional[str] = None, *, readonly: bool = False,
                 shared_engine: bool = False, ledger: str = "main",
                 starting_cash: Optional[float] = None):
        """``shared_engine=True`` (read-only only) binds to
        :func:`shared_readonly_engine` instead of building a private engine;
        :meth:`release` then leaves it open for the other readers.

        ``ledger`` (2026-11-25, ``execution/paper_lab_ledger.py``) says which
        paper ledger this database is. ``"main"`` (default) is the main FMP
        paper account, unchanged except that it refuses every ``lab/``
        strategy id. ``"lab"`` is the separate paper-lab ledger: it accepts
        ONLY ``lab/`` ids, never starts the transactions_store bridge, and may
        not be built on the main database. ``"sleeves"`` (2026-12-01,
        ``execution/paper_sleeves_ledger.py``) is the separate paper-sleeves
        ledger: it accepts ONLY paper-sleeve ids (forward-test, signal-module,
        rule-arm), never starts the bridge, and may not be built on the main
        or the lab database. ``"agent"``
        (``execution/paper_agent_ledger.py``) is the agent-test ledger: it
        accepts ONLY ``agent/`` ids (every other ledger refuses them), never
        starts the bridge, and may not be built on the main, lab or sleeves
        database. From the sleeves switch, the main ledger refuses
        a sleeve fill that opens or adds exposure (:meth:`_switch_refusal`).
        Each ledger is its own database file, so its one ``paper_account``
        row is its own cash.

        ``starting_cash`` seeds the ``paper_account`` row when it is first
        created (and is ``reset_account``'s default). None =
        ``settings.FMP_PAPER_STARTING_CASH``, as before. Must be finite and > 0.
        """
        if shared_engine and not readonly:
            raise ValueError("shared_engine requires readonly=True")
        if ledger not in _LEDGERS:
            raise ValueError(f"unknown paper ledger {ledger!r}; expected one of {sorted(_LEDGERS)}")
        if starting_cash is not None:
            try:
                _sc = float(starting_cash)
            except (TypeError, ValueError):
                _sc = float("nan")
            if not (math.isfinite(_sc) and _sc > 0.0):
                raise ValueError(f"starting_cash must be a finite number > 0, got {starting_cash!r}")
            starting_cash = _sc
        self._ledger = ledger
        self._starting_cash = starting_cash
        if ledger == LEDGER_LAB:
            if not db_url:
                raise ValueError("the lab ledger needs an explicit db_url (execution/paper_lab_ledger.py)")
            from db_config import same_database

            if same_database(db_url, resolve_database_url()):
                raise ValueError(
                    "the lab ledger may not use the main paper database: its cash would be "
                    "the main account's cash"
                )
            # A lab/sleeves collision is refused on the sleeves side only (below
            # and db_config.resolve_paper_sleeves_database_url): a wrong
            # sleeves URL must not stop the live lab ledger.
        if ledger == LEDGER_SLEEVES:
            if not db_url:
                raise ValueError(
                    "the sleeves ledger needs an explicit db_url (execution/paper_sleeves_ledger.py)")
            from db_config import same_database

            if same_database(db_url, resolve_database_url()):
                raise ValueError(
                    "the sleeves ledger may not use the main paper database: its cash would be "
                    "the main account's cash"
                )
            _other = _other_ledger_url(LEDGER_LAB)
            if _other is not None and same_database(db_url, _other):
                raise ValueError("the sleeves ledger may not use the paper-lab ledger's database")
        if ledger == LEDGER_AGENT:
            if not db_url:
                raise ValueError(
                    "the agent ledger needs an explicit db_url (execution/paper_agent_ledger.py)")
            from db_config import same_database

            if same_database(db_url, resolve_database_url()):
                raise ValueError(
                    "the agent ledger may not use the main paper database: its cash would be "
                    "the main account's cash"
                )
            for _name, _kind in (("paper-lab", LEDGER_LAB), ("paper-sleeves", LEDGER_SLEEVES)):
                _other = _other_ledger_url(_kind)
                if _other is not None and same_database(db_url, _other):
                    raise ValueError(f"the agent ledger may not use the {_name} ledger's database")
        db_url = db_url or resolve_database_url()
        self._readonly = readonly
        self._shared_engine = shared_engine
        # Why the last refused fills were refused, by client_order_id
        # (:meth:`pop_refusal_reason`), so the broker reports the real reason
        # instead of a generic one. Bounded; never persisted.
        self._refusal_reasons: Dict[str, str] = {}
        self._refusal_lock = threading.Lock()
        # Saved so any store this instance lazily constructs against the SAME
        # database (e.g. the decision-snapshot store below) binds to the
        # exact db_url THIS instance was built with, rather than
        # re-resolving the default and silently landing in the wrong
        # database -- the same bug class _init_transactions_bridge's own
        # docstring documents and fixes for the transactions_store bridge.
        self._db_url = db_url
        if readonly and shared_engine:
            self.engine = shared_readonly_engine(db_url)
        elif readonly:
            from db_config import create_readonly_db_engine
            self.engine = create_readonly_db_engine(db_url)
        else:
            self.engine = create_db_engine(db_url)
            Base.metadata.create_all(self.engine)
            self._ensure_entry_snapshot_order_index()
        self.Session = sessionmaker(bind=self.engine)

        # transactions_store bridge (PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED,
        # PR 872 remediation, Task 1): companion TransactionsStore, constructed
        # ONCE here (never mid-fill-transaction) and bound to this EXACT same
        # db_url -- see _init_transactions_bridge's own docstring for why both
        # of those matter. None when the bridge is disabled/unavailable/
        # readonly; _record_closed_trade checks this before using it.
        self._transactions_store = None
        # Visibility counter (Task 1, Step 3): a persistently-failing bridge
        # write must be observable, not just silently logged -- see
        # _record_closed_trade's own comment for why this fails OPEN, not
        # closed. Incremented once per failed per-trade bridge attempt;
        # inspectable by callers/tests as store._transactions_bridge_failures.
        self._transactions_bridge_failures = 0
        # Symbols whose last mark fell back to cost basis because no real
        # quote/chain data was available (see _resolve_position_prices).
        self.last_unpriced_symbols: List[str] = []

        if not readonly:
            self._ensure_account_exists()
            self._ensure_read_indexes()
            # The lab, sleeves and agent ledgers never feed transactions_store
            # (Kelly), whatever the bridge setting says: their trades are not
            # model outcomes.
            if (self._ledger == LEDGER_MAIN
                    and getattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", False)):
                self._init_transactions_bridge(db_url)

    @property
    def ledger(self) -> str:
        """``"main"``, ``"lab"``, ``"sleeves"`` or ``"agent"`` (see ``__init__``)."""
        return self._ledger

    def _seed_cash(self) -> float:
        """Cash a new ``paper_account`` row starts with."""
        if self._starting_cash is not None:
            return float(self._starting_cash)
        return float(settings.FMP_PAPER_STARTING_CASH)

    def _ledger_refusal(self, strategy_id: Optional[str]) -> Optional[str]:
        """Why ``strategy_id`` may not trade on this ledger, or None.

        The main ledger refuses every ``lab/`` id; the lab ledger accepts only
        ``lab/`` ids; the sleeves ledger accepts only paper-sleeve ids
        (forward-test, signal-module, rule-arm); the agent ledger accepts only
        ``agent/`` ids, which every other ledger refuses. This is the structural check
        only: the main ledger's date-keyed refusal of NEW sleeve exposure is
        :meth:`_switch_refusal`. Nothing is written for a refused order: a
        refused id never leaves a row in the other ledger's database."""
        from execution.agent_paper_ids import is_agent_paper_id
        from execution.lab_sleeve_ids import is_lab_strategy
        from execution.module_sleeve_ids import is_paper_sleeve_strategy

        is_agent = is_agent_paper_id(strategy_id)
        if self._ledger == LEDGER_AGENT:
            if is_agent:
                return None
            return (f"strategy_id {strategy_id!r} is not an agent-test arm; the agent "
                    "ledger accepts only agent/<arm> ids")
        if is_agent:
            return (f"strategy_id {strategy_id!r} is an agent-test arm; it trades only "
                    "the agent ledger (execution/paper_agent_ledger.py)")
        is_lab = is_lab_strategy(strategy_id)
        if self._ledger == LEDGER_MAIN and is_lab:
            return (f"strategy_id {strategy_id!r} is a lab sleeve; lab sleeves trade only "
                    "the paper-lab ledger (execution/paper_lab_ledger.py)")
        if self._ledger == LEDGER_LAB and not is_lab:
            return (f"strategy_id {strategy_id!r} is not a lab sleeve; the paper-lab "
                    "ledger accepts only lab/<group>/<arm> ids")
        if self._ledger == LEDGER_SLEEVES and (is_lab or not is_paper_sleeve_strategy(strategy_id)):
            return (f"strategy_id {strategy_id!r} is not a paper sleeve; the paper-sleeves "
                    "ledger accepts only forward-test, module/ and rulearm/ sleeve ids")
        return None

    def _sleeve_entries_moved(self, strategy_id: Optional[str]) -> Optional[str]:
        """Why sleeve entries have moved off the MAIN ledger for ``strategy_id``
        (``execution.paper_sleeves_ledger.entries_moved_reason``: ``"date"``,
        ``"marker"`` or ``"unreadable"``), or None: for every other ledger or
        id, and while the switch is dormant. A failed marker read while the
        switch date is unset reuses the last good "no marker" answer (see
        ``entries_moved_reason``); only a process with no good read fails
        closed, as ``"unreadable"``. Never raises."""
        if self._ledger != LEDGER_MAIN:
            return None
        from execution.module_sleeve_ids import is_paper_sleeve_strategy

        if not is_paper_sleeve_strategy(strategy_id):
            return None
        try:
            from execution import paper_sleeves_ledger as _psl

            return _psl.entries_moved_reason(engine=self.engine)
        except Exception as exc:  # noqa: BLE001 -- fail closed
            logger.error("Paper main ledger: sleeve switch state unreadable (%s); "
                         "treating sleeve entries as moved.", exc)
            return "unreadable"

    def _switch_refusal(self, strategy_id: Optional[str], opening: bool) -> Optional[str]:
        """Why a sleeve fill that ``opening`` (opens or adds exposure, flips
        included) may not book on the main ledger after the sleeves switch,
        or None. Reductions and closes of existing main positions are never
        refused here: legacy sleeve positions wind down on main."""
        if not opening:
            return None
        kind = self._sleeve_entries_moved(strategy_id)
        if kind is None:
            return None
        from execution.paper_sleeves_ledger import main_entry_refusal_reason

        return f"strategy_id {strategy_id!r}: {main_entry_refusal_reason(kind)}"

    def _held_qty(self, strategy_id: Optional[str], symbol: Any) -> Optional[float]:
        """The (symbol, strategy_id) position's quantity read WITHOUT the
        account lock, 0.0 when none, None when it cannot be read."""
        try:
            with session_scope(self.Session) as session:
                pos = (session.query(PaperPosition)
                       .filter_by(symbol=str(symbol).upper().strip(), strategy_id=strategy_id)
                       .first())
                return float(pos.qty) if pos is not None else 0.0
        except Exception as exc:  # noqa: BLE001
            logger.warning("Paper %s ledger: position read for %s/%s failed (%s)",
                           self._ledger, strategy_id, symbol, exc)
            return None

    def _held_reduction_exempt(self, strategy_id: Optional[str], symbol: Any,
                               side: Any, qty: Any) -> bool:
        """True when this SLEEVES ledger already holds a (symbol, strategy_id)
        position whose id is no longer a recognised sleeve label (a removed
        forward-test variant, say) and the fill only reduces or closes it: an
        exit for a position the ledger already holds must still book. Never
        for a lab id, an entry, a flip or an unreadable position."""
        if self._ledger != LEDGER_SLEEVES or not strategy_id:
            return False
        from execution.agent_paper_ids import is_agent_paper_id
        from execution.lab_sleeve_ids import is_lab_strategy

        if is_lab_strategy(strategy_id) or is_agent_paper_id(strategy_id):
            return False
        held = self._held_qty(strategy_id, symbol)
        if held is None or abs(held) <= _QTY_EPSILON:
            return False
        from execution.paper_sleeves_ledger import opens_exposure

        side_s = str(getattr(side, "value", side) or "").lower().strip()
        return not opens_exposure(held, side_s, qty)

    def _note_refusal(self, client_order_id: str, reason: str) -> None:
        with self._refusal_lock:
            if len(self._refusal_reasons) >= 256:
                self._refusal_reasons.pop(next(iter(self._refusal_reasons)), None)
            self._refusal_reasons[str(client_order_id)] = reason

    def pop_refusal_reason(self, client_order_id: str) -> Optional[str]:
        """Why this store refused ``client_order_id``'s last fill on ledger
        grounds (wrong ledger, or a sleeve entry on main after the switch), or
        None when it did not (e.g. the fill failed for funds or inventory).
        Popped: each refusal is reported once."""
        with self._refusal_lock:
            return self._refusal_reasons.pop(str(client_order_id), None)

    def _structural_sleeve_refusal(self, strategy_id: Optional[str]) -> Optional[str]:
        """:meth:`_ledger_refusal` plus: the main ledger refuses every paper
        sleeve id outright. For the paths no sleeve runner uses
        (multi-leg, roll, retag): simpler than deciding what "opening" means
        for them, and nothing on main needs them for a sleeve."""
        reason = self._ledger_refusal(strategy_id)
        if reason is not None or self._ledger != LEDGER_MAIN:
            return reason
        from execution.module_sleeve_ids import is_paper_sleeve_strategy

        if is_paper_sleeve_strategy(strategy_id):
            return (f"strategy_id {strategy_id!r} is a paper sleeve; the main ledger does not "
                    "book multi-leg, roll or retag operations for sleeves")
        return None

    def ledger_refusal_for_intent(self, strategy_id: Optional[str], symbol: Any,
                                  side: Any, qty: Any) -> Optional[str]:
        """The broker's pre-quote check (``FMPPaperBroker`` step 1c): why this
        order may not trade on this ledger, or None. The structural check plus,
        on the main ledger after the sleeves switch, whether the order would
        open or add sleeve exposure, read WITHOUT a lock from the existing
        (symbol, strategy_id) position. ``apply_fill`` repeats the check under
        the account lock and stays authoritative. Never raises: a position
        that cannot be read counts as none (the order is then an entry)."""
        reason = self._ledger_refusal(strategy_id)
        if reason is not None:
            if self._held_reduction_exempt(strategy_id, symbol, side, qty):
                return None
            return reason
        if self._sleeve_entries_moved(strategy_id) is None:
            return None
        side_s = str(getattr(side, "value", side) or "").lower().strip()
        current = self._held_qty(strategy_id, symbol)
        if current is None:  # unknown position = treat as an entry
            current = 0.0
        from execution.paper_sleeves_ledger import opens_exposure

        return self._switch_refusal(strategy_id, opens_exposure(current, side_s, qty))

    def _refuse_wrong_ledger(self, client_order_id: str, strategy_id: Optional[str],
                             *, structural_sleeves: bool = False) -> bool:
        """Log and return True when ``strategy_id`` is refused on this ledger.
        ``structural_sleeves`` also refuses every paper-sleeve id on the main
        ledger (:meth:`_structural_sleeve_refusal`)."""
        reason = (self._structural_sleeve_refusal(strategy_id) if structural_sleeves
                  else self._ledger_refusal(strategy_id))
        if reason is None:
            return False
        logger.error("Paper %s ledger refused order %s: %s", self._ledger, client_order_id, reason)
        self._note_refusal(client_order_id, reason)
        return True

    def release(self) -> None:
        """Release this store's connection pool when it owns one; a shared
        read-only engine stays open for the other readers. Never raises."""
        if self._shared_engine:
            return
        try:
            self.engine.dispose()
        except Exception as exc:  # noqa: BLE001 -- cleanup must not mask a result
            logger.debug("paper store: engine dispose failed: %s", exc)

    def _ensure_entry_snapshot_order_index(self) -> None:
        """Index ``paper_entry_snapshots.client_order_id`` on a pre-existing
        table (``create_all`` only indexes tables it creates). Write mode only;
        best-effort, a failure just leaves lookups unindexed."""
        try:
            with self.engine.begin() as conn:
                conn.execute(text(
                    "CREATE INDEX IF NOT EXISTS ix_paper_entry_snapshots_client_order_id "
                    "ON paper_entry_snapshots (client_order_id)"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("paper_entry_snapshots client_order_id index not created: %s", exc)

    def _ensure_read_indexes(self) -> None:
        """Create ``_READ_INDEX_DDL``. Runs after ``_ensure_account_exists``,
        whose migrations add ``paper_orders.strategy_id`` to a legacy table.
        Write mode only; best-effort and one statement per index, so a failure
        leaves only that index missing (the reads stay correct, just slower)."""
        for name, ddl in _READ_INDEX_DDL:
            try:
                with self.engine.begin() as conn:
                    conn.execute(text(ddl))
            except Exception as exc:  # noqa: BLE001
                logger.warning("%s index not created: %s", name, exc)

    def _init_transactions_bridge(self, db_url: str) -> None:
        """Construct the companion TransactionsStore used by
        ``_record_closed_trade``'s bridge, bound to the SAME ``db_url`` as
        this ``PaperAccountStore`` (not whatever ``resolve_database_url()``
        would otherwise default to -- a real, empirically-confirmed bug this
        fix also closes: a ``PaperAccountStore`` constructed against a
        non-default ``db_url`` used to have its bridge writes silently land
        in the WRONG database, since a bare ``transactions_store.
        TransactionsStore()`` call always re-resolves the default URL).

        Deliberately done HERE, at construction time, rather than lazily
        inside ``_record_closed_trade`` (which always runs nested inside an
        open ``session_scope(self.Session)`` transaction): this is where the
        one-time ``Base.metadata.create_all`` schema bootstrap for the
        ``trades`` table happens, and running that DDL/reflection while a
        DIFFERENT connection to the same file-backed SQLite DB is mid-write
        is exactly the same class of same-process contention the bridge
        itself is designed to avoid (see this file's own ``_record_closed_trade``
        comment for the empirical finding on that). Doing it once here means
        every actual per-trade bridge write can reuse the caller's own
        session (via ``record_trade``/``close_trade``'s new ``session=``
        param) and never open a second connection at all.

        Never raises: a bridge that fails to initialize degrades to
        disabled (``self._transactions_store`` stays ``None``) rather than
        aborting paper-store construction -- this is an ancillary warm-up
        feed for sizing.kelly, not a load-bearing part of the paper broker.
        """
        try:
            import transactions_store
            # Ensure the `trades` table exists on THIS store's OWN engine
            # (`self.engine`), not merely on the companion TransactionsStore's
            # separately-pooled Engine object below. For a file-backed DB
            # both point at the same physical file, so this looks redundant
            # -- but for `sqlite:///:memory:` (the convention this codebase's
            # own test suite uses for PaperAccountStore fixtures, and a real
            # empirical failure mode confirmed while building this fix) each
            # SQLAlchemy Engine gets its OWN private, unshared in-memory
            # database: schema created via `TransactionsStore.__init__`'s
            # `Base.metadata.create_all(self.engine)` on ITS engine is
            # invisible to a session bound to a DIFFERENT engine, which is
            # exactly what `record_trade(..., session=session)` uses below --
            # confirmed empirically as "sqlite3.OperationalError: no such
            # table: trades" before this line was added.
            transactions_store.Base.metadata.create_all(self.engine, checkfirst=True)
            self._transactions_store = transactions_store.TransactionsStore(db_url=db_url)
        except Exception as exc:
            logger.error(f"transactions_store bridge failed to initialize (bridge disabled for this store instance): {exc}")
            self._transactions_store = None

    def _ensure_account_exists(self):
        with self.engine.begin() as conn:
            try:
                conn.execute(text("ALTER TABLE paper_orders ADD COLUMN target_qty REAL"))
            except Exception:
                pass
            
            # Each column is added only when it is missing. These used to be
            # one try block: once strategy_id existed its ALTER raised and the
            # four after it (order_kind included) were never attempted, so a
            # ledger that predated them never got them.
            try:
                insp = inspect(conn)
                if insp.has_table("paper_orders"):
                    have = {c["name"] for c in insp.get_columns("paper_orders")}
                    for col, ddl in (
                        ("strategy_id", "VARCHAR(100)"),
                        ("pilot_id", "VARCHAR(100)"),
                        ("experiment_arm", "VARCHAR(100)"),
                        ("leg_group_id", "VARCHAR(100)"),
                        ("order_kind", "VARCHAR(20)"),
                        ("fill_context_json", "TEXT"),
                    ):
                        if col not in have:
                            conn.execute(text(f"ALTER TABLE paper_orders ADD COLUMN {col} {ddl}"))  # nosec B608 -- fixed names
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"paper_orders column migration failed: {exc}")

            # Retrospective Learning Loop (M1): Migrate paper_closed_trades columns
            try:
                insp = inspect(conn)
                if insp.has_table("paper_closed_trades"):
                    existing = {c["name"] for c in insp.get_columns("paper_closed_trades")}
                    new_cols = [
                        ("entry_snapshot_id", "VARCHAR(64)"),
                        ("bridge_status", "VARCHAR(20) DEFAULT 'not_attempted'"),
                        ("bridged_trade_id", "INTEGER"),
                        ("bridge_error", "TEXT"),
                        ("bridged_at", "DATETIME"),
                        ("exit_context_json", "TEXT"),
                        ("partial_close", "BOOLEAN"),
                    ]
                    for col_name, col_type in new_cols:
                        if col_name not in existing:
                            conn.execute(text(f"ALTER TABLE paper_closed_trades ADD COLUMN {col_name} {col_type}"))
            except Exception as exc:
                # WARNING, not debug: a column this failed to add (e.g.
                # "database is locked") is then absent for this process;
                # _record_closed_trade only writes partial_close when it exists.
                logger.warning("Migration of paper_closed_trades columns failed: %s", exc)

        # `paper_positions` migration (legacy single-column-PK schema ->
        # composite (symbol, strategy_id) PK schema) is deliberately its OWN
        # method/transaction, separate from the tolerant "ALTER TABLE ADD
        # COLUMN, ignore if it already exists" idiom above -- see
        # _migrate_paper_positions_schema's docstring (Bug 6, PR 872
        # remediation) for why this one must be atomic, backed up, and
        # dialect-aware rather than swallowed by a broad except.
        self._migrate_paper_positions_schema()

        with session_scope(self.Session) as session:
            acc = session.query(PaperAccount).filter_by(id=1).first()
            if not acc:
                acc = PaperAccount(id=1, cash_balance=self._seed_cash())
                session.add(acc)

    def _migrate_paper_positions_schema(self) -> None:
        """
        Rebuild ``paper_positions`` from the legacy single-column-PK schema
        (``symbol`` alone) into the composite ``(symbol, strategy_id)`` PK
        schema the current ``PaperPosition`` ORM model declares.

        Bug 6 (PR 872 remediation) -- this used to run unconditionally
        inside the same ``with self.engine.begin()`` block as the tolerant
        ALTER-TABLE-add-column idiom in ``_ensure_account_exists``, wrapped
        in a broad ``except Exception: logger.error(...)``. Three real
        problems with that, all fixed here:

        1. **Fail-open on partial failure.** The ``except`` sat INSIDE the
           transactional ``with`` block, so a failure partway through
           RENAME -> CREATE -> INSERT -> DROP was caught and swallowed,
           letting the ``with`` block exit normally and COMMIT whatever DDL
           had already run -- e.g. an empty new ``paper_positions`` plus an
           orphaned ``old_paper_positions`` still holding the real rows,
           with the migration's own guard then seeing ``strategy_id``
           present (on the new, empty table) forever after and never
           retrying. Simply moving the ``except`` outside a
           ``with self.engine.begin()`` block is NOT sufficient on its own,
           verified directly: Python's stdlib ``sqlite3`` driver implicitly
           COMMITS before any DDL statement (CREATE/ALTER/DROP TABLE)
           unless the connection is put into fully-manual transaction
           control (``isolation_level=None`` plus an explicit ``BEGIN``),
           so a plain ``engine.begin()``/rollback leaves the RENAME and
           CREATE committed regardless of where the ``except`` sits. For
           the real production case (a file-backed SQLite DB) this method
           therefore drives the RENAME -> CREATE -> INSERT -> DROP
           sequence through a raw ``sqlite3`` connection in explicit
           manual-transaction mode instead of ``self.engine.begin()``, so a
           failure genuinely rolls back every statement, not just the
           final INSERT.
        2. **No backup.** A ``shutil.copy2`` backup of the whole DB file is
           now taken first for the common local-SQLite case, mirroring
           ``scripts/purge_corrupt_paper_options.py``'s own destructive-
           migration convention (see below for why the whole file, not
           just this one table, and why a backup failure itself must never
           block startup).
        3. **SQLite-only check.** The "already migrated?" test used a raw
           SQLite-only ``PRAGMA table_info`` query, which raises on
           Postgres and was itself swallowed by the same broad ``except``
           -- meaning a Postgres deployment could silently keep running
           against the OLD (single-PK) live table while the ORM model
           above declares a composite PK, a schema mismatch nothing would
           ever surface. Now dialect-aware via ``sqlalchemy.inspect``
           (works on both backends); a non-SQLite backend that actually
           needs this migration raises a clear, loud error instead of
           silently no-opping.

        CONSTRAINT #6 (fail closed): if this migration cannot complete
        cleanly, ``PaperAccountStore`` construction must not silently
        degrade into "no positions exist" -- it raises, and construction
        fails, rather than letting the rest of ``__init__`` proceed against
        a corrupted or partially-migrated table.
        """
        insp = inspect(self.engine)
        try:
            has_table = insp.has_table("paper_positions")
        except Exception as exc:
            raise RuntimeError(
                f"paper_positions migration: failed to inspect schema: {exc}"
            ) from exc

        if not has_table:
            # Fresh DB: Base.metadata.create_all() (called earlier in
            # __init__, before _ensure_account_exists) already created the
            # composite-PK table straight from the current PaperPosition
            # ORM model. Nothing to migrate.
            return

        existing_cols = {c["name"] for c in insp.get_columns("paper_positions")}
        if "strategy_id" in existing_cols:
            if "entry_ts" not in existing_cols:
                # Smaller, purely additive migration for a DB created after
                # the strategy_id rebuild below but before entry_ts
                # existed. Legacy rows get NULL (genuinely unknown entry
                # time), never a fabricated timestamp -- CONSTRAINT #4.
                with self.engine.begin() as conn:
                    conn.execute(text("ALTER TABLE paper_positions ADD COLUMN entry_ts DATETIME"))
            if "entry_snapshot_id" not in existing_cols:
                with self.engine.begin() as conn:
                    conn.execute(text("ALTER TABLE paper_positions ADD COLUMN entry_snapshot_id VARCHAR(64)"))
            if "entry_fees" not in existing_cols:
                # Legacy rows get 0.0: their entry fees were never recorded
                # (genuinely unknown), so they keep today's exit-cost-only P&L.
                with self.engine.begin() as conn:
                    conn.execute(text("ALTER TABLE paper_positions ADD COLUMN entry_fees REAL DEFAULT 0.0"))
            return

        # Legacy (pre-strategy_id) schema detected -- destructive rebuild
        # required.
        backend = self.engine.url.get_backend_name()
        if backend != "sqlite":
            raise RuntimeError(
                "paper_positions is on the legacy single-column-PK schema "
                "and needs migrating to the composite (symbol, strategy_id) "
                f"PK schema, but no migration path is implemented for the "
                f"'{backend}' backend (only sqlite). Refusing to start "
                "PaperAccountStore with the ORM model (composite PK) "
                "disagreeing with the live table (single-column PK) -- "
                "migrate this database by hand before retrying."
            )

        db_path = self.engine.url.database
        if db_path and db_path != ":memory:":
            # Defense-in-depth for the common local-SQLite deployment: back
            # up the whole DB FILE (not just this one table) before the
            # destructive rebuild, mirroring
            # scripts/purge_corrupt_paper_options.py's own backup pattern.
            # A whole-file copy is proportionate here specifically BECAUSE
            # this branch runs at most ONCE per database (guarded by the
            # `"strategy_id" in existing_cols` check above), not on every
            # construction -- a per-construction hot-path cost would make a
            # full-file copy the wrong tradeoff; a one-time schema rebuild
            # does not. A backup failure (disk full, permissions, ...) is
            # logged loudly but never blocks startup: the atomicity fix
            # below (letting the exception propagate so SQLAlchemy rolls
            # back the transaction) is the real safety net here, this file
            # copy is a secondary, best-effort recovery aid for the
            # operator.
            try:
                backup_path = (
                    f"{db_path}.pre-paper-positions-migration-"
                    f"{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}.bak"
                )
                shutil.copy2(db_path, backup_path)
                logger.warning(
                    "paper_positions: migrating legacy schema to composite "
                    "(symbol, strategy_id) PK. Backed up database to %s "
                    "before proceeding.",
                    backup_path,
                )
            except Exception as exc:
                logger.error(
                    "paper_positions: pre-migration file backup failed "
                    "(%s) -- proceeding anyway since the migration itself "
                    "is atomic and rolls back cleanly on failure; an "
                    "operator-run backup is still recommended.",
                    exc,
                )

        create_sql = (
            "CREATE TABLE paper_positions ("
            "symbol VARCHAR(64) NOT NULL, "
            "strategy_id VARCHAR(100) DEFAULT 'untagged' NOT NULL, "
            "pilot_id VARCHAR(100), "
            "experiment_arm VARCHAR(100), "
            "qty REAL NOT NULL, "
            "avg_entry_price REAL NOT NULL, "
            "entry_ts DATETIME, "
            "entry_snapshot_id VARCHAR(64), "
            "entry_fees REAL DEFAULT 0.0, "
            "PRIMARY KEY (symbol, strategy_id)"
            ")"
        )
        insert_sql = (
            "INSERT INTO paper_positions (symbol, strategy_id, qty, avg_entry_price) "
            "SELECT symbol, 'untagged', qty, avg_entry_price FROM old_paper_positions"
        )

        is_memory = db_path in (None, "", ":memory:")
        try:
            if is_memory:
                # Best-effort only. This branch is not believed reachable in
                # a real deployment -- an in-memory DB never survives a
                # process restart, so no real installation ever has legacy
                # data sitting in a fresh in-memory DB; it only shows up in
                # a test that manually pre-seeds one. Genuine atomicity
                # for this path would require driving the SAME pooled
                # in-memory DBAPI connection SQLAlchemy already holds
                # (SingletonThreadPool) into fully-manual transaction mode,
                # which is not attempted here -- the real, verified,
                # production-relevant fix is the file-backed branch below.
                with self.engine.begin() as conn:
                    conn.execute(text("ALTER TABLE paper_positions RENAME TO old_paper_positions"))
                    conn.execute(text(create_sql))
                    conn.execute(text(insert_sql))
                    conn.execute(text("DROP TABLE old_paper_positions"))
            else:
                # File-backed SQLite (the real deployment case): drive the
                # whole RENAME -> CREATE -> INSERT -> DROP sequence through
                # a RAW sqlite3 connection in explicit manual-transaction
                # mode (`isolation_level=None` + our own "BEGIN"), NOT
                # `self.engine.begin()`. Verified directly: with
                # `engine.begin()` alone, a forced INSERT failure still
                # left the RENAME and CREATE committed (Python's stdlib
                # sqlite3 driver implicitly commits before DDL unless the
                # connection is in fully-manual mode) -- an empty new
                # `paper_positions` plus an orphaned `old_paper_positions`,
                # exactly the fail-open outcome this fix exists to close.
                # This raw connection is intentionally separate from (not
                # borrowed from) the SQLAlchemy engine's own pool: the
                # engine uses NullPool for file-backed SQLite, so no other
                # connection should be open/holding a lock at this point,
                # and controlling our own connection's isolation_level
                # avoids touching engine-pooled connections other code
                # paths depend on.
                raw_conn = sqlite3.connect(db_path, isolation_level=None)
                try:
                    raw_conn.execute("BEGIN")
                    raw_conn.execute("ALTER TABLE paper_positions RENAME TO old_paper_positions")
                    raw_conn.execute(create_sql)
                    raw_conn.execute(insert_sql)
                    raw_conn.execute("DROP TABLE old_paper_positions")
                    raw_conn.commit()
                except Exception:
                    raw_conn.rollback()
                    raise
                finally:
                    raw_conn.close()
        except Exception as exc:
            raise RuntimeError(
                "paper_positions migration failed and was rolled back "
                f"(original legacy-schema table is intact): {exc}. "
                "Refusing to start PaperAccountStore with a "
                "partially-migrated or corrupted paper_positions table -- "
                "investigate the offending row(s) (e.g. a NULL "
                "qty/avg_entry_price) before retrying."
            ) from exc

    def _resolve_position_prices(self, positions: List[Any]) -> Dict[str, float]:
        """Resolve current mark prices for stock and option positions.

        ``positions`` may be ORM rows or any objects exposing ``symbol`` and
        ``avg_entry_price``. Stocks are marked from a real live quote
        (``_fetch_stock_prices``); options from real chain data
        (``_option_mark_per_share``: intrinsic if expired, else bid/ask mid,
        else Black-Scholes on the contract's own live IV, else last trade).

        A position with no real mark falls back to ``avg_entry_price`` so
        equity stays defined, AND its symbol is recorded in
        ``self.last_unpriced_symbols`` so callers that must not act on a
        cost-basis placeholder (auto-exit rules, the circuit breaker's
        loss-velocity sampler) can tell a real mark from a fallback. A
        missing/zero/NaN quote is never used as a price.

        Returns a ``_MarkedPrices`` dict whose ``unpriced`` carries the same
        list, so ``get_account`` / ``get_account_and_positions`` /
        ``_position_snapshots`` read it from this call's own result rather
        than from the instance attribute afterwards (execution/unpriced_marks.py).
        """
        self.last_unpriced_symbols = []
        if not positions:
            return _MarkedPrices()

        option_positions = [p for p in positions if _is_option_symbol(p.symbol.upper().strip())]
        stock_symbols = _marking_symbols(p.symbol for p in positions)

        spot_prices = _fetch_stock_prices(stock_symbols) if stock_symbols else {}
        prices: Dict[str, float] = _MarkedPrices()
        unpriced: List[str] = []

        for p in positions:
            sym = p.symbol.upper().strip()
            if _is_option_symbol(sym):
                continue
            px = spot_prices.get(sym)
            if px is None:
                prices[sym] = float(p.avg_entry_price)
                unpriced.append(sym)
            else:
                prices[sym] = px

        now = datetime.now(timezone.utc)
        for p in option_positions:
            sym = p.symbol.upper().strip()
            mark = None
            try:
                parts = sym.split()
                underlying, exp_str = parts[0], parts[1]
                strike = float(parts[2].replace("$", ""))
                opt_type = parts[3].lower()
                per_share = _option_mark_per_share(
                    underlying, exp_str, strike, opt_type, spot_prices.get(underlying), now
                )
                if per_share is not None:
                    mark = round(per_share, 4) * _OPTION_MULTIPLIER
            except Exception as exc:  # noqa: BLE001
                logger.debug("paper marking: could not mark %s: %s", sym, exc)
                mark = None
            if mark is None:
                prices[sym] = float(p.avg_entry_price)
                unpriced.append(sym)
            else:
                prices[sym] = mark

        if unpriced:
            _warn_unpriced_once(unpriced)
        self.last_unpriced_symbols = unpriced
        prices.unpriced = tuple(unpriced)
        return prices

    @staticmethod
    def _detach_positions(positions: List["PaperPosition"]) -> List[Any]:
        """Plain copies of position rows, so pricing (network I/O) can run
        AFTER the DB session closes instead of holding a SQLite transaction
        open across live quote/chain fetches."""
        from types import SimpleNamespace

        return [
            SimpleNamespace(
                symbol=p.symbol, qty=float(p.qty), avg_entry_price=float(p.avg_entry_price),
                strategy_id=p.strategy_id, pilot_id=p.pilot_id, experiment_arm=p.experiment_arm,
            )
            for p in positions
        ]

    def get_account(self) -> AccountSnapshot:
        """Returns account equity, cash and buying_power (cash less open
        stock-short proceeds, see ``_reserved_short_proceeds``)."""
        if self._readonly:
            try:
                insp = inspect(self.engine)
                if not insp.has_table("paper_account"):
                    return AccountSnapshot(equity=0.0, cash=0.0, buying_power=0.0)
            except Exception:
                return AccountSnapshot(equity=0.0, cash=0.0, buying_power=0.0)

        with session_scope(self.Session) as session:
            acc = session.query(PaperAccount).filter_by(id=1).first()
            cash = float(acc.cash_balance) if acc else 0.0
            positions = self._detach_positions(
                session.query(PaperPosition).filter(PaperPosition.qty != 0).all()
            )
            accrued = self._accrued_dividends_in(session)

        # Booked-but-unpaid dividends (receivable minus payable) are part of
        # equity, so equity does not dip on the ex-date and jump on the pay
        # date; buying power stays cash-only until the cash moves.
        equity = cash + accrued
        self.last_unpriced_symbols = []
        unpriced: List[str] = []
        prices: Dict[str, float] = {}
        if positions:
            prices = self._resolve_position_prices(positions)
            unpriced = _unpriced_of(prices, self.last_unpriced_symbols)
            for p in positions:
                price = prices.get(p.symbol.upper(), p.avg_entry_price)
                equity += (float(p.qty) * float(price))

        fields = _unpriced_exposure_fields(positions, prices, unpriced)
        return AccountSnapshot(
            equity=equity, cash=cash, buying_power=self._buying_power(cash, positions),
            mark_is_estimated=bool(unpriced) or fields["unpriced_value"] is None,
            **fields,
        )

    @staticmethod
    def _buying_power(cash: float, positions: List[Any]) -> float:
        """Free cash: ``cash`` less open stock-short proceeds (never below 0)."""
        return max(0.0, float(cash) - _reserved_short_proceeds(positions))

    def has_any_open_position(self) -> bool:
        """Cheap existence check -- does NOT resolve current prices for any
        position (unlike `get_open_positions()`, which does a live-quote
        round trip for every held position). Callers that only need to know
        "is there anything open at all" before deciding whether a more
        expensive step (e.g. a live quote fetch) is worth doing should use
        this instead of `bool(get_open_positions())`.
        """
        if self._readonly:
            try:
                insp = inspect(self.engine)
                if not insp.has_table("paper_positions"):
                    return False
            except Exception:
                return False
        with session_scope(self.Session) as session:
            # PaperPosition has no ``id`` column (PK is (symbol, strategy_id));
            # selecting it raised AttributeError on every call.
            return session.query(PaperPosition.symbol).filter(PaperPosition.qty != 0).first() is not None

    def marking_symbols(self) -> List[str]:
        """The stock symbols ``get_account()`` quotes to mark every open
        position. Database only: never fetches a price. ``[]`` when nothing is
        held or the ledger has no positions table yet."""
        if self._readonly and not inspect(self.engine).has_table("paper_positions"):
            return []
        with session_scope(self.Session) as session:
            rows = session.query(PaperPosition.symbol).filter(PaperPosition.qty != 0).all()
        return _marking_symbols(sym for (sym,) in rows if sym)

    def open_position_symbols(self, strategy_id: str) -> set:
        """Symbols with a non-zero open position tagged ``strategy_id``.

        Database only -- never marks prices (unlike ``get_open_positions()``),
        so it is safe for the universe builder and status scripts.
        """
        if self._readonly:
            try:
                if not inspect(self.engine).has_table("paper_positions"):
                    return set()
            except Exception:
                return set()
        with session_scope(self.Session) as session:
            rows = (
                session.query(PaperPosition.symbol)
                .filter(PaperPosition.qty != 0, PaperPosition.strategy_id == strategy_id)
                .all()
            )
        return {str(r[0]).upper() for r in rows if r[0]}

    def all_open_position_symbols(self) -> set:
        """Symbols with a non-zero open position under any strategy id. Database
        only. Any read failure raises, a missing table included (an existing
        ledger without one is damaged, not empty), so a caller that protects
        held names can tell "none" from "unknown"."""
        with session_scope(self.Session) as session:
            rows = session.query(PaperPosition.symbol).filter(PaperPosition.qty != 0).all()
        return {str(r[0]).upper() for r in rows if r[0]}

    def count_closed_trades(self, strategy_id: str) -> int:
        """Number of ``paper_closed_trades`` rows tagged ``strategy_id`` (database only)."""
        if self._readonly:
            try:
                if not inspect(self.engine).has_table("paper_closed_trades"):
                    return 0
            except Exception:
                return 0
        with session_scope(self.Session) as session:
            return int(
                session.query(PaperClosedTrade.trade_id)
                .filter(PaperClosedTrade.strategy_id == strategy_id)
                .count()
            )

    def count_filled_buys_between(self, strategy_id: str, start_utc: datetime, end_utc: datetime) -> int:
        """Filled (or partially filled) BUY orders tagged ``strategy_id`` with
        ``start_utc <= timestamp < end_utc`` (naive UTC, like the column).

        Database only. Rejected/errored orders never count: they opened nothing.
        Raises on a database error, including one while checking for the
        table, so the caller can fail closed. Only a table that genuinely does
        not exist (read-only store on a fresh DB) means 0.
        """
        if self._readonly and not inspect(self.engine).has_table("paper_orders"):
            return 0
        with session_scope(self.Session) as session:
            return int(
                session.query(PaperOrder.client_order_id)
                .filter(
                    PaperOrder.strategy_id == strategy_id,
                    func.lower(PaperOrder.side) == "buy",
                    func.lower(PaperOrder.status).in_(("filled", "partially_filled")),
                    PaperOrder.timestamp >= start_utc,
                    PaperOrder.timestamp < end_utc,
                )
                .count()
            )

    def partially_filled_orders_between(
        self, strategy_id: str, start_utc: datetime, end_utc: datetime, side: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """``partially_filled`` orders tagged ``strategy_id`` with
        ``start_utc <= timestamp < end_utc`` (naive UTC), newest first, as
        ``{client_order_id, symbol, side, qty, filled_qty, timestamp}``
        (``qty`` = ordered). Only the paper participation cap writes this
        status. Database only; raises on a database error. A read-only store
        with no table yet means none."""
        if self._readonly and not inspect(self.engine).has_table("paper_orders"):
            return []
        with session_scope(self.Session) as session:
            q = session.query(PaperOrder).filter(
                PaperOrder.strategy_id == strategy_id,
                func.lower(PaperOrder.status) == OrderStatus.PARTIALLY_FILLED.value,
                PaperOrder.timestamp >= start_utc,
                PaperOrder.timestamp < end_utc,
            )
            if side:
                q = q.filter(func.lower(PaperOrder.side) == str(side).lower())
            return [
                {
                    "client_order_id": po.client_order_id,
                    "symbol": po.symbol,
                    "side": str(po.side).lower(),
                    "qty": po.qty,
                    "filled_qty": po.filled_qty,
                    "timestamp": po.timestamp.replace(tzinfo=timezone.utc).isoformat()
                    if po.timestamp is not None else None,
                }
                for po in q.order_by(PaperOrder.timestamp.desc()).all()
            ]

    def filled_qty_between(self, symbol: str, start_utc: datetime, end_utc: datetime) -> float:
        """Total shares filled (both sides, every strategy; statuses filled and
        partially_filled) in ``symbol`` with ``start_utc <= timestamp < end_utc``
        (naive UTC). The paper participation cap subtracts it so the cap is a
        share of the day's volume, not of each order. Database only; raises on
        a database error. A read-only store with no table yet means 0."""
        if self._readonly and not inspect(self.engine).has_table("paper_orders"):
            return 0.0
        with session_scope(self.Session) as session:
            total = (
                session.query(func.coalesce(func.sum(PaperOrder.filled_qty), 0.0))
                .filter(
                    PaperOrder.symbol == str(symbol).upper(),
                    func.lower(PaperOrder.status).in_(tuple(_TERMINAL_FILL_STATUSES)),
                    PaperOrder.timestamp >= start_utc,
                    PaperOrder.timestamp < end_utc,
                )
                .scalar()
            )
        return float(total or 0.0)

    def reduced_qty_between(self, symbol: str, start_utc: datetime, end_utc: datetime) -> float:
        """Total shares of POSITION-REDUCING fills (every strategy, both
        sides) in ``symbol`` with ``start_utc <= exit_ts < end_utc`` (naive
        UTC): the sum of ``paper_closed_trades.qty``, since every reducing
        fill writes exactly one closed-trade row for the qty it reduced (the
        part of a flip-through-zero order that opens the new position is not
        in it). The paper participation cap gives exits their own budget off
        this, so the day's entries can never use up the room a stop-loss
        needs. Database only; raises on a database error. A read-only store
        with no table yet means 0."""
        if self._readonly and not inspect(self.engine).has_table("paper_closed_trades"):
            return 0.0
        with session_scope(self.Session) as session:
            total = (
                session.query(func.coalesce(func.sum(PaperClosedTrade.qty), 0.0))
                .filter(
                    PaperClosedTrade.symbol == str(symbol).upper(),
                    PaperClosedTrade.exit_ts >= start_utc,
                    PaperClosedTrade.exit_ts < end_utc,
                )
                .scalar()
            )
        return float(total or 0.0)

    def strategies_with_partial_orders_between(
        self, strategy_ids: Iterable[str], start_utc: datetime, end_utc: datetime
    ) -> set:
        """The ``strategy_ids`` with a ``partially_filled`` order (either side)
        with ``start_utc <= timestamp < end_utc`` (naive UTC): an order the
        paper participation cap cut short. Database only; raises on a database
        error. A read-only store with no table yet means none."""
        ids = [str(s) for s in strategy_ids]
        if not ids:
            return set()
        if self._readonly and not inspect(self.engine).has_table("paper_orders"):
            return set()
        with session_scope(self.Session) as session:
            rows = (
                session.query(PaperOrder.strategy_id)
                .filter(
                    PaperOrder.strategy_id.in_(ids),
                    func.lower(PaperOrder.status) == OrderStatus.PARTIALLY_FILLED.value,
                    PaperOrder.timestamp >= start_utc,
                    PaperOrder.timestamp < end_utc,
                )
                .distinct()
                .all()
            )
        return {r[0] for r in rows}

    def strategies_with_orders_between(
        self, strategy_ids: Iterable[str], start_utc: datetime, end_utc: datetime
    ) -> set:
        """The ``strategy_ids`` with a filled or partially filled order (either
        side) with ``start_utc <= timestamp < end_utc`` (naive UTC, like the
        column). Rejected/errored orders don't count. Database only; raises on
        a database error so the caller can fail closed (a fresh read-only DB
        with no ``paper_orders`` table means none)."""
        ids = [str(s) for s in strategy_ids]
        if not ids:
            return set()
        if self._readonly and not inspect(self.engine).has_table("paper_orders"):
            return set()
        with session_scope(self.Session) as session:
            rows = (
                session.query(PaperOrder.strategy_id)
                .filter(
                    PaperOrder.strategy_id.in_(ids),
                    func.lower(PaperOrder.status).in_(("filled", "partially_filled")),
                    PaperOrder.timestamp >= start_utc,
                    PaperOrder.timestamp < end_utc,
                )
                .distinct()
                .all()
            )
        return {str(r[0]) for r in rows if r[0]}

    def open_positions_by_strategy(self, strategy_ids: Iterable[str]) -> Dict[str, List[Dict[str, Any]]]:
        """``{strategy_id: [{"symbol", "qty", "avg_entry_price"}]}`` for open
        positions of the given ids, straight from the table (no quote fetch,
        so no mark-to-market). Raises on a database error (a fresh read-only
        DB with no ``paper_positions`` table means none)."""
        ids = [str(s) for s in strategy_ids]
        if not ids:
            return {}
        if self._readonly and not inspect(self.engine).has_table("paper_positions"):
            return {}
        with session_scope(self.Session) as session:
            rows = (
                session.query(PaperPosition.strategy_id, PaperPosition.symbol,
                              PaperPosition.qty, PaperPosition.avg_entry_price)
                .filter(PaperPosition.qty != 0, PaperPosition.strategy_id.in_(ids))
                .all()
            )
        out: Dict[str, List[Dict[str, Any]]] = {}
        for sid, sym, qty, avg in rows:
            out.setdefault(str(sid), []).append(
                {"symbol": str(sym).upper(), "qty": float(qty), "avg_entry_price": float(avg)})
        return out

    def open_position_entry_ts_by_strategy(
        self, strategy_ids: Iterable[str]
    ) -> Dict[Tuple[str, str], Optional[datetime]]:
        """``{(strategy_id, SYMBOL): entry_ts}`` (naive UTC, like the column)
        for open positions of the given ids. ``entry_ts`` is None for a legacy
        row whose real open time is unknown (never fabricated). Database only;
        raises on a database error (a fresh read-only DB with no
        ``paper_positions`` table means none)."""
        ids = [str(s) for s in strategy_ids]
        if not ids:
            return {}
        if self._readonly and not inspect(self.engine).has_table("paper_positions"):
            return {}
        with session_scope(self.Session) as session:
            rows = (
                session.query(PaperPosition.strategy_id, PaperPosition.symbol, PaperPosition.entry_ts)
                .filter(PaperPosition.qty != 0, PaperPosition.strategy_id.in_(ids))
                .all()
            )
        return {(str(sid), str(sym).upper()): ts for sid, sym, ts in rows if sid and sym}

    def open_position_entry_info_by_strategy(
        self, strategy_ids: Iterable[str]
    ) -> Dict[Tuple[str, str], Tuple[Optional[datetime], Optional[str]]]:
        """``{(strategy_id, SYMBOL): (entry_ts, entry_snapshot_id)}`` for open
        positions of the given ids, in one query (the Paper Broker portfolio
        read needs both; pilots/paper_portfolio.py). Either value is None when
        unknown (never fabricated); on a database that predates the
        ``entry_snapshot_id`` column every snapshot id is None. Database only;
        raises on a database error (a fresh read-only DB with no
        ``paper_positions`` table means none)."""
        ids = [str(s) for s in strategy_ids]
        if not ids:
            return {}
        insp = inspect(self.engine)
        if not insp.has_table("paper_positions"):
            return {}
        has_snap = any(c["name"] == "entry_snapshot_id" for c in insp.get_columns("paper_positions"))
        snap_col = PaperPosition.entry_snapshot_id if has_snap else literal(None)
        with session_scope(self.Session) as session:
            rows = (
                session.query(PaperPosition.strategy_id, PaperPosition.symbol, PaperPosition.entry_ts, snap_col)
                .filter(PaperPosition.qty != 0, PaperPosition.strategy_id.in_(ids))
                .all()
            )
        return {
            (str(sid), str(sym).upper()): (ts, str(snap) if snap else None)
            for sid, sym, ts, snap in rows if sid and sym
        }

    def closed_round_trip_stats_by_strategy(self, strategy_ids: Iterable[str]) -> Dict[str, Dict[str, int]]:
        """``{strategy_id: {"n": position round trips, "wins": round trips whose
        summed realized_pnl > 0}}`` -- :meth:`closed_trade_stats_by_strategy`'s
        counts, but one trade per round trip: the partial closes of one position
        (a capped exit, a sleeve's trim) merge into one
        (``execution.model_trade_policy.merge_round_trips``, the freeze count's
        rule). A round trip with an unknown P&L part is not a win. An id with
        no closed trade is absent. Raises on a database error, like
        :meth:`closed_trade_stats_by_strategy`."""
        from execution.model_trade_policy import merge_round_trips

        ids = [str(s) for s in strategy_ids]
        if not ids:
            return {}
        if self._readonly and not inspect(self.engine).has_table("paper_closed_trades"):
            return {}
        with session_scope(self.Session) as session:
            rows = [
                {"trade_id": tid, "strategy_id": sid, "symbol": sym, "side": side, "entry_ts": ets,
                 "exit_ts": xts, "qty": qty, "realized_pnl": pnl}
                for tid, sid, sym, side, ets, xts, qty, pnl in (
                    session.query(PaperClosedTrade.trade_id, PaperClosedTrade.strategy_id,
                                  PaperClosedTrade.symbol, PaperClosedTrade.side,
                                  PaperClosedTrade.entry_ts, PaperClosedTrade.exit_ts,
                                  PaperClosedTrade.qty, PaperClosedTrade.realized_pnl)
                    .filter(PaperClosedTrade.strategy_id.in_(ids))
                    .all()
                )
            ]
            flags = self._partial_close_flags(session, [r["trade_id"] for r in rows])
        for r in rows:
            r["partial_close"] = flags.get(r["trade_id"])
        out: Dict[str, Dict[str, int]] = {}
        for t in merge_round_trips(rows, strategy_key="strategy_id", qty_key="qty"):
            sid = t.get("strategy_id")
            if not sid:
                continue
            st = out.setdefault(str(sid), {"n": 0, "wins": 0})
            st["n"] += 1
            pnl = t.get("realized_pnl")
            if pnl is not None and pnl == pnl and pnl > 0:
                st["wins"] += 1
        return out

    def closed_trades_for_strategies(self, strategy_ids: Iterable[str]) -> List[Dict[str, Any]]:
        """Every ``paper_closed_trades`` row tagged one of ``strategy_ids``, with
        its ``partial_close`` tag, oldest exit first (ties by ``trade_id``).

        For reads that merge partial closes into round trips
        (``execution.model_trade_policy.merge_round_trips``) and must not get
        that merge wrong: ONE filtered query, no row cap, and the tag is read
        strictly. Raises on a database error, and raises ``RuntimeError`` when
        the table exists but has no ``partial_close`` column (a database the
        writer never migrated: its partial closes are untagged, so a merge
        would be silently wrong). A database without the table returns []
        (none yet); a database that cannot be opened raises (never "none").
        Timestamps are naive UTC, as stored. Database only;
        read-only."""
        ids = sorted({str(s) for s in strategy_ids})
        if not ids:
            return []
        insp = inspect(self.engine)
        if not insp.has_table("paper_closed_trades"):
            return []
        cols = {c["name"] for c in insp.get_columns("paper_closed_trades")}
        if "partial_close" not in cols:
            raise RuntimeError("paper_closed_trades has no partial_close column: partial closes "
                               "cannot be merged into round trips")
        out: List[Dict[str, Any]] = []
        with session_scope(self.Session) as session:
            q = (
                session.query(
                    PaperClosedTrade.trade_id, PaperClosedTrade.strategy_id, PaperClosedTrade.symbol,
                    PaperClosedTrade.side, PaperClosedTrade.qty, PaperClosedTrade.entry_ts,
                    PaperClosedTrade.entry_price, PaperClosedTrade.exit_ts, PaperClosedTrade.exit_price,
                    PaperClosedTrade.commission, PaperClosedTrade.realized_pnl,
                    PaperClosedTrade.realized_pnl_pct, PaperClosedTrade.close_reason,
                    PaperClosedTrade.partial_close,
                )
                .filter(PaperClosedTrade.strategy_id.in_(ids))
                .order_by(PaperClosedTrade.exit_ts.asc(), PaperClosedTrade.trade_id.asc())
            )
            for (tid, sid, sym, side, qty, ets, eprice, xts, xprice, comm, pnl, pct, reason,
                 partial) in q.all():
                out.append({
                    "trade_id": tid, "strategy_id": sid, "symbol": sym, "side": side, "qty": qty,
                    "entry_ts": ets, "entry_price": eprice, "exit_ts": xts, "exit_price": xprice,
                    "commission": comm, "realized_pnl": pnl, "realized_pnl_pct": pct,
                    "close_reason": reason, "partial_close": None if partial is None else bool(partial),
                })
        return out

    def closed_trade_stats_by_strategy(self, strategy_ids: Iterable[str]) -> Dict[str, Dict[str, Any]]:
        """``{strategy_id: {"n": closed trades, "realized_pnl": sum (net of
        costs), "wins": count with realized_pnl > 0, "last_exit_ts": iso|None}}``
        for the given ids; an id with no closed trade is absent. Database
        only; raises on a database error (a fresh read-only DB with no
        ``paper_closed_trades`` table means none)."""
        ids = [str(s) for s in strategy_ids]
        if not ids:
            return {}
        if self._readonly and not inspect(self.engine).has_table("paper_closed_trades"):
            return {}
        with session_scope(self.Session) as session:
            rows = (
                session.query(
                    PaperClosedTrade.strategy_id,
                    func.count(PaperClosedTrade.trade_id),
                    func.sum(PaperClosedTrade.realized_pnl),
                    func.sum(case((PaperClosedTrade.realized_pnl > 0, 1), else_=0)),
                    func.max(PaperClosedTrade.exit_ts),
                )
                .filter(PaperClosedTrade.strategy_id.in_(ids))
                .group_by(PaperClosedTrade.strategy_id)
                .all()
            )
        out: Dict[str, Dict[str, Any]] = {}
        for sid, n, pnl, wins, last in rows:
            if not sid:
                continue
            out[str(sid)] = {
                "n": int(n or 0),
                "realized_pnl": float(pnl or 0.0),
                "wins": int(wins or 0),
                "last_exit_ts": last.isoformat() if last is not None else None,
            }
        # Dividend income is NOT folded in here: this stays closed trades
        # only. Sleeve equity adds ``corporate_action_income_by_strategy``
        # separately, under its own ``income_pnl`` label.
        return out

    def open_position_entry_indicators(self, strategy_id: str) -> Dict[str, Optional[Dict[str, Any]]]:
        """``{SYMBOL: key_indicators dict or None}`` for open positions tagged
        ``strategy_id``, from each position's entry snapshot.

        Database only. A position with no snapshot, or unparseable JSON, maps to
        None (never a reconstructed value). Raises on a database error.
        """
        if self._readonly and not inspect(self.engine).has_table("paper_positions"):
            return {}
        out: Dict[str, Optional[Dict[str, Any]]] = {}
        with session_scope(self.Session) as session:
            rows = (
                session.query(PaperPosition.symbol, PaperEntrySnapshot.key_indicators_json)
                .outerjoin(
                    PaperEntrySnapshot,
                    PaperEntrySnapshot.snapshot_id == PaperPosition.entry_snapshot_id,
                )
                .filter(PaperPosition.qty != 0, PaperPosition.strategy_id == strategy_id)
                .all()
            )
        for symbol, raw in rows:
            if not symbol:
                continue
            parsed: Optional[Dict[str, Any]] = None
            if raw:
                try:
                    value = json.loads(raw)
                    parsed = value if isinstance(value, dict) else None
                except (TypeError, ValueError):
                    parsed = None
            out[str(symbol).upper()] = parsed
        return out

    def symbols_closed_with_reason_since(
        self, strategy_id: str, close_reason: Any, since_utc: datetime
    ) -> set:
        """Upper-cased symbols of ``paper_closed_trades`` rows tagged
        ``strategy_id`` with ``close_reason`` and ``exit_ts >= since_utc``
        (naive UTC, like the column). ``close_reason`` is one reason (a str:
        the original equality query) or several (any iterable of str: an IN
        query; the stop re-entry cooldown with the trailing stop on).

        Database only. Raises on a database error (callers fail closed); only a
        table that genuinely does not exist means the empty set.
        """
        if self._readonly and not inspect(self.engine).has_table("paper_closed_trades"):
            return set()
        if isinstance(close_reason, str):
            reason_filter = PaperClosedTrade.close_reason == close_reason
        else:
            reasons = sorted({str(r) for r in close_reason})
            if not reasons:
                return set()
            reason_filter = PaperClosedTrade.close_reason.in_(reasons)
        with session_scope(self.Session) as session:
            rows = (
                session.query(PaperClosedTrade.symbol)
                .filter(
                    PaperClosedTrade.strategy_id == strategy_id,
                    reason_filter,
                    PaperClosedTrade.exit_ts >= since_utc,
                )
                .all()
            )
        return {str(r[0]).upper() for r in rows if r[0]}

    # -- rule study S5's adoption keys: per-entry exit state ------------------
    # (paper_position_exit_state; D2 S5 PR 3, plan section 5.3). Every write
    # is idempotent: seeds insert-or-ignore, the mark only rises, a due date is
    # set only while missing or computed for another session count.

    def exit_state(self, strategy_id: str) -> Dict[str, Dict[str, Any]]:
        """``{SYMBOL: {"entry_ts", "avg_entry_price", "qty", "state"}}`` for
        every open position tagged ``strategy_id``, in one read of each table.
        ``state`` is that entry's exit-state row (:data:`EXIT_STATE_FIELDS`)
        or None when it has none yet (or ``entry_ts`` is unknown, a legacy
        row: such a position can never have one). A row of an earlier entry of
        the same symbol never matches (keyed on ``entry_ts``).

        Strict: raises on a database error (the caller then places no
        trailing or time stop that cycle, fail closed). A read-only store on a
        database without ``paper_positions`` reads no positions; without the
        exit-state table, every ``state`` is None."""
        insp = inspect(self.engine)
        if not insp.has_table("paper_positions"):
            return {}
        has_state = insp.has_table(PaperPositionExitState.__tablename__)
        out: Dict[str, Dict[str, Any]] = {}
        with session_scope(self.Session) as session:
            rows = (
                session.query(PaperPosition.symbol, PaperPosition.entry_ts, PaperPosition.avg_entry_price,
                              PaperPosition.qty)
                .filter(PaperPosition.qty != 0, PaperPosition.strategy_id == strategy_id)
                .all()
            )
            for sym, ts, avg, qty in rows:
                if not sym:
                    continue
                out[str(sym).upper()] = {"entry_ts": _naive_utc_or_none(ts), "avg_entry_price": avg,
                                         "qty": qty, "state": None}
            if not out or not has_state:
                return out
            state_rows = (
                session.query(PaperPositionExitState)
                .filter(PaperPositionExitState.strategy_id == strategy_id,
                        PaperPositionExitState.symbol.in_(sorted(out)))
                .all()
            )
            for r in state_rows:
                pos = out.get(str(r.symbol).upper())
                if pos is None or pos["entry_ts"] is None or _naive_utc_or_none(r.entry_ts) != pos["entry_ts"]:
                    continue
                pos["state"] = {f: getattr(r, f) for f in EXIT_STATE_FIELDS}
        return out

    def _exit_state_where(self, table: Any, strategy_id: str, symbol: str, entry_ts: datetime) -> List[Any]:
        return [table.c.strategy_id == str(strategy_id), table.c.symbol == str(symbol).upper(),
                table.c.entry_ts == _naive_utc_or_none(entry_ts)]

    def _seed_exit_state(self, conn: Any, strategy_id: str, rows: Iterable[Mapping[str, Any]],
                         now: datetime) -> int:
        table = PaperPositionExitState.__table__
        n = 0
        dialect = conn.dialect.name
        for r in rows:
            ts = _naive_utc_or_none(r.get("entry_ts"))
            px = _positive_finite(r.get("high_water_price"))
            if ts is None or px is None or not r.get("symbol"):
                continue
            sessions = r.get("time_stop_sessions")
            values = {
                "strategy_id": str(strategy_id), "symbol": str(r["symbol"]).upper(), "entry_ts": ts,
                # The seed is the entry price as of entry, so its mark time is
                # the entry time (never ``now``): a pre-ex position first
                # seeded after the ex-date start but before the split is
                # applied must still be moved by ``_adjust_exit_state_for_split``
                # (batch review #12, F2).
                "high_water_price": px, "high_water_at": _naive_utc_or_none(r.get("high_water_at")) or ts,
                "guard_skips": 0,
                "time_stop_sessions": int(sessions) if isinstance(sessions, int) and not isinstance(sessions, bool)
                else None,
                "time_stop_due_date": (str(r["time_stop_due_date"])[:10] if r.get("time_stop_due_date") else None),
                "time_stop_wait_cycles": 0, "created_at": now, "updated_at": now,
            }
            if dialect in ("sqlite", "postgresql"):
                if dialect == "sqlite":
                    from sqlalchemy.dialects.sqlite import insert as d_insert
                else:
                    from sqlalchemy.dialects.postgresql import insert as d_insert
                res = conn.execute(d_insert(table).values(**values).on_conflict_do_nothing())
                n += int(res.rowcount or 0)
                continue
            where = self._exit_state_where(table, strategy_id, values["symbol"], ts)
            if conn.execute(table.select().with_only_columns(table.c.id).where(*where).limit(1)).first():
                continue
            conn.execute(table.insert().values(**values))
            n += 1
        return n

    def _raise_high_water(self, conn: Any, strategy_id: str, entries: Iterable[Any], now: datetime) -> int:
        table = PaperPositionExitState.__table__
        n = 0
        for symbol, entry_ts, price in entries:
            px = _positive_finite(price)
            if px is None or _naive_utc_or_none(entry_ts) is None:
                continue
            where = self._exit_state_where(table, strategy_id, symbol, entry_ts)
            stmt = (table.update()
                    .where(*where, (table.c.high_water_price.is_(None)) | (table.c.high_water_price < px))
                    .values(high_water_price=px, high_water_at=now, updated_at=now))
            n += int(conn.execute(stmt).rowcount or 0)
        return n

    def _bump_exit_counter(self, conn: Any, column: str, strategy_id: str, keys: Iterable[Any],
                           now: datetime) -> int:
        table = PaperPositionExitState.__table__
        col = table.c[column]
        n = 0
        for symbol, entry_ts in keys:
            if _naive_utc_or_none(entry_ts) is None:
                continue
            stmt = (table.update().where(*self._exit_state_where(table, strategy_id, symbol, entry_ts))
                    .values({column: func.coalesce(col, 0) + 1, "updated_at": now}))
            n += int(conn.execute(stmt).rowcount or 0)
        return n

    def _set_time_stop_due(self, conn: Any, strategy_id: str, entries: Iterable[Any], now: datetime) -> int:
        table = PaperPositionExitState.__table__
        n = 0
        for symbol, entry_ts, sessions, due in entries:
            if _naive_utc_or_none(entry_ts) is None or isinstance(sessions, bool) or not isinstance(sessions, int):
                continue
            due_s = str(due)[:10] if due else None
            if due_s is None:
                continue  # unknown calendar: stays NULL, recomputed next cycle
            where = self._exit_state_where(table, strategy_id, symbol, entry_ts)
            stale = (table.c.time_stop_due_date.is_(None) | table.c.time_stop_sessions.is_(None)
                     | (table.c.time_stop_sessions != sessions))
            stmt = (table.update().where(*where, stale)
                    .values(time_stop_sessions=sessions, time_stop_due_date=due_s, updated_at=now))
            n += int(conn.execute(stmt).rowcount or 0)
        return n

    def _exit_state_write(self, fn: Any, *args: Any, now: Optional[datetime] = None) -> int:
        if self._readonly:
            raise RuntimeError("Cannot write the paper exit state in readonly mode.")
        at = _naive_utc_or_none(now) or datetime.now(timezone.utc).replace(tzinfo=None)
        with self.engine.begin() as conn:
            return int(fn(conn, *args, at) or 0)

    def seed_exit_state(self, strategy_id: str, rows: Iterable[Mapping[str, Any]], *,
                        now: Optional[datetime] = None) -> int:
        """Insert-or-ignore one exit-state row per ``{"symbol", "entry_ts",
        "high_water_price", "time_stop_sessions", "time_stop_due_date"}``
        (the mark seeded at the entry price; a row whose entry time or price
        is unusable is skipped). Returns rows inserted."""
        return self._exit_state_write(self._seed_exit_state, strategy_id, list(rows), now=now)

    def raise_high_water(self, strategy_id: str, entries: Iterable[Any], *,
                         now: Optional[datetime] = None) -> int:
        """Raise each ``(symbol, entry_ts, price)`` entry's mark to ``price``
        only when it is higher (rise-only, so a re-run is a no-op). Returns
        rows raised."""
        return self._exit_state_write(self._raise_high_water, strategy_id, list(entries), now=now)

    def bump_exit_guard_skips(self, strategy_id: str, keys: Iterable[Any], *,
                              now: Optional[datetime] = None) -> int:
        """``guard_skips += 1`` for each ``(symbol, entry_ts)``."""
        return self._exit_state_write(
            lambda conn, sid, ks, at: self._bump_exit_counter(conn, "guard_skips", sid, ks, at),
            strategy_id, list(keys), now=now)

    def set_time_stop_due(self, strategy_id: str, entries: Iterable[Any], *,
                          now: Optional[datetime] = None) -> int:
        """Store each ``(symbol, entry_ts, sessions, due)`` entry's due date,
        only while it is missing or was computed for another session count. A
        None ``due`` (calendar unknown) writes nothing. Returns rows set."""
        return self._exit_state_write(self._set_time_stop_due, strategy_id, list(entries), now=now)

    def bump_time_stop_wait(self, strategy_id: str, keys: Iterable[Any], *,
                            now: Optional[datetime] = None) -> int:
        """``time_stop_wait_cycles += 1`` for each ``(symbol, entry_ts)``."""
        return self._exit_state_write(
            lambda conn, sid, ks, at: self._bump_exit_counter(conn, "time_stop_wait_cycles", sid, ks, at),
            strategy_id, list(keys), now=now)

    def apply_exit_state_cycle(self, strategy_id: str, *, seeds: Iterable[Mapping[str, Any]] = (),
                               due_dates: Iterable[Any] = (), raises: Iterable[Any] = (),
                               guard_skips: Iterable[Any] = (), waits: Iterable[Any] = (),
                               now: Optional[datetime] = None) -> Dict[str, int]:
        """One cycle's exit-state writes in ONE transaction, in order: seeds,
        due dates, mark raises, guard skips, time-stop waits (the methods
        above). A failure writes none of them (the caller logs it; the next
        cycle's stop is then at most slightly looser, never tighter than
        measured). Returns the per-kind row counts."""
        if self._readonly:
            raise RuntimeError("Cannot write the paper exit state in readonly mode.")
        at = _naive_utc_or_none(now) or datetime.now(timezone.utc).replace(tzinfo=None)
        with self.engine.begin() as conn:
            return {
                "seeded": self._seed_exit_state(conn, strategy_id, list(seeds), at),
                "due_set": self._set_time_stop_due(conn, strategy_id, list(due_dates), at),
                "raised": self._raise_high_water(conn, strategy_id, list(raises), at),
                "guard_skips": self._bump_exit_counter(conn, "guard_skips", strategy_id, list(guard_skips), at),
                "waits": self._bump_exit_counter(conn, "time_stop_wait_cycles", strategy_id, list(waits), at),
            }

    def get_open_positions(self) -> List[PositionSnapshot]:
        if self._readonly:
            try:
                insp = inspect(self.engine)
                if not insp.has_table("paper_positions"):
                    return []
            except Exception:
                return []

        self.last_unpriced_symbols = []
        with session_scope(self.Session) as session:
            positions = self._detach_positions(
                session.query(PaperPosition).filter(PaperPosition.qty != 0).all()
            )
        if not positions:
            return []

        prices = self._resolve_position_prices(positions)
        return self._position_snapshots(positions, prices)

    def get_open_positions_for_strategies(self, strategy_ids: Iterable[str]) -> List[PositionSnapshot]:
        """``get_open_positions`` for the open rows of ``strategy_ids`` only:
        marks just those symbols (the paper-sleeve runners read their legacy
        rows on the main ledger without marking main_pipeline's whole book;
        execution/sleeve_ledgers.py). [] when none."""
        ids = [str(s) for s in strategy_ids]
        if not ids:
            return []
        if self._readonly:
            try:
                if not inspect(self.engine).has_table("paper_positions"):
                    return []
            except Exception:
                return []
        self.last_unpriced_symbols = []
        with session_scope(self.Session) as session:
            positions = self._detach_positions(
                session.query(PaperPosition)
                .filter(PaperPosition.qty != 0, PaperPosition.strategy_id.in_(ids))
                .all()
            )
        if not positions:
            return []
        prices = self._resolve_position_prices(positions)
        return self._position_snapshots(positions, prices)

    def open_strategy_ids(self) -> List[str]:
        """Distinct ``strategy_id`` of every open position, from the table
        only (no quote fetch). Raises on a database error; [] for a read-only
        store with no table yet."""
        if self._readonly and not inspect(self.engine).has_table("paper_positions"):
            return []
        with session_scope(self.Session) as session:
            rows = (session.query(PaperPosition.strategy_id)
                    .filter(PaperPosition.qty != 0).distinct().all())
        return sorted({str(r[0]) for r in rows if r[0]})

    def open_symbols(self) -> List[str]:
        """Upper-case symbols of every open position, from the table only (no
        quote fetch). Raises on a database error; [] for a read-only store
        with no table yet."""
        if self._readonly and not inspect(self.engine).has_table("paper_positions"):
            return []
        with session_scope(self.Session) as session:
            rows = (session.query(PaperPosition.symbol)
                    .filter(PaperPosition.qty != 0).distinct().all())
        return sorted({str(r[0]).upper().strip() for r in rows if r[0]})

    def _position_snapshots(self, positions: List[Any], prices: Dict[str, float]) -> List[PositionSnapshot]:
        """``PositionSnapshot``s for detached ``positions`` marked at ``prices``
        (from ``_resolve_position_prices``, whose result's ``unpriced`` flags
        the cost-basis fallbacks; a plain dict falls back to
        ``last_unpriced_symbols``)."""
        unpriced = {str(s).upper().strip() for s in _unpriced_of(prices, self.last_unpriced_symbols)}
        results: List[PositionSnapshot] = []
        for p in positions:
            current_price = prices.get(p.symbol.upper(), p.avg_entry_price)
            market_value = float(p.qty) * float(current_price)
            if p.qty >= 0:
                unrealized_pl = market_value - (float(p.qty) * float(p.avg_entry_price))
            else:
                # Short position: gain when current price is lower than entry price
                unrealized_pl = (float(p.avg_entry_price) - float(current_price)) * abs(float(p.qty))

            results.append(PositionSnapshot(
                symbol=p.symbol,
                qty=float(p.qty),
                avg_entry_price=float(p.avg_entry_price),
                market_value=market_value,
                unrealized_pl=unrealized_pl,
                strategy_id=p.strategy_id,
                pilot_id=p.pilot_id,
                experiment_arm=p.experiment_arm,
                mark_is_estimated=p.symbol.upper().strip() in unpriced,
            ))
        return results

    def get_account_and_positions(self) -> Tuple[AccountSnapshot, List[PositionSnapshot]]:
        """``(get_account(), get_open_positions())`` from ONE database read and
        ONE live mark, so the two agree (a fill landing between two separate
        reads can't split them) and the positions are priced once, not twice.

        Same values as the two calls made back to back. A read-only store
        missing either table falls back to those two calls, which keep their
        own missing-table behavior.
        """
        if self._readonly:
            try:
                insp = inspect(self.engine)
                both = insp.has_table("paper_account") and insp.has_table("paper_positions")
            except Exception:
                both = False
            if not both:
                return self.get_account(), self.get_open_positions()

        with session_scope(self.Session) as session:
            acc = session.query(PaperAccount).filter_by(id=1).first()
            cash = float(acc.cash_balance) if acc else 0.0
            positions = self._detach_positions(
                session.query(PaperPosition).filter(PaperPosition.qty != 0).all()
            )
            accrued = self._accrued_dividends_in(session)

        self.last_unpriced_symbols = []
        if not positions:
            return AccountSnapshot(equity=cash + accrued, cash=cash, buying_power=cash,
                                   unpriced_value=0.0), []
        prices = self._resolve_position_prices(positions)
        unpriced = _unpriced_of(prices, self.last_unpriced_symbols)
        snapshots = self._position_snapshots(positions, prices)
        equity = cash + accrued + sum(float(ps.market_value) for ps in snapshots)
        fields = _unpriced_exposure_fields(positions, prices, unpriced)
        return AccountSnapshot(
            equity=equity, cash=cash, buying_power=self._buying_power(cash, positions),
            mark_is_estimated=(any(ps.mark_is_estimated for ps in snapshots)
                               or fields["unpriced_value"] is None),
            **fields,
        ), snapshots

    def reset_account(self, starting_cash: Optional[float] = None) -> None:
        """
        Deletes all PaperPosition, PaperOrder and PaperClosedTrade rows. Resets
        cash balance to `starting_cash` if provided, otherwise to this ledger's
        seed (the constructor's ``starting_cash``, else FMP_PAPER_STARTING_CASH).

        Refused (:class:`UnresolvedUnverifiedCloses`, nothing changed) while an
        unverified-close marker is unresolved (batch review #6, item 1): the
        reset deletes the paper close, but its bridged Kelly row in
        ``transactions_store`` survives, and the marker reaches that row only
        through the paper close, so the unverified trade would silently
        re-enter Kelly. Resolve each marker first
        (``resolve_unverified_close``). Resolved markers are deleted with the
        closes they describe: ``paper_closed_trades`` ids are reused after a
        full delete (no AUTOINCREMENT), and a kept marker would otherwise
        attach to a new, unrelated close with the same id.

        The per-position corporate-action EFFECT rows (accrued/paid dividends,
        applied/skipped splits) and the per-entry exit state are deleted in
        the same transaction: an ``accrued`` dividend left behind would keep
        adding to equity (``_accrued_dividends_in``), be paid into the fresh
        account by ``pay_due_dividends`` and keep feeding sleeve income
        (``corporate_action_income_by_strategy``). The exactly-once MARKERS
        (``paper_corporate_actions``) and the fetch CHECKS
        (``paper_corporate_action_checks``) are deliberately KEPT: they are
        keyed by symbol / ex-date, not by position, and say "this ex-date was
        already processed". Every marker's ex-date is on or before the reset,
        and a position opened afterwards is not entitled to it, so keeping
        them can never suppress a legitimate action, while deleting them would
        let a later cycle re-apply an old split to a new position.
        """
        if self._readonly:
            raise RuntimeError("Cannot reset account in readonly mode.")

        cash_value = starting_cash if starting_cash is not None else self._seed_cash()
        has_markers = self._has_table(PaperTradeExclusion.__tablename__)
        has_ca_effects = self._has_table(PaperCorporateActionEffect.__tablename__)
        has_exit_state = self._has_table(PaperPositionExitState.__tablename__)

        with session_scope(self.Session) as session:
            if has_markers:
                open_ids = [int(m.trade_id) for m in session.query(PaperTradeExclusion.trade_id)
                            .filter(PaperTradeExclusion.resolved_at.is_(None))
                            .order_by(PaperTradeExclusion.trade_id)]
                if open_ids:
                    raise UnresolvedUnverifiedCloses(open_ids)
                session.query(PaperTradeExclusion).delete()
            session.query(PaperPosition).delete()
            session.query(PaperOrder).delete()
            session.query(PaperClosedTrade).delete()
            if has_ca_effects:
                session.query(PaperCorporateActionEffect).delete()
            if has_exit_state:
                session.query(PaperPositionExitState).delete()

            acc = session.query(PaperAccount).filter_by(id=1).with_for_update().first()
            if acc:
                acc.cash_balance = cash_value
            else:
                acc = PaperAccount(id=1, cash_balance=cash_value)
                session.add(acc)

    @staticmethod
    def _lock_account(session) -> Optional["PaperAccount"]:
        """The ``paper_account`` row, read under the account write lock (None
        when there is no row). Every method that changes cash or a position
        starts its transaction with this, before it reads anything it will
        change.

        ``with_for_update()`` alone locks nothing on SQLite (it has no row
        locks, so SQLAlchemy drops it), and the driver opens the transaction
        only at the first write. Two writers could therefore both read the same
        cash, and the second one's fixed new balance wiped out the first one's
        trade. The no-op UPDATE is that first write: it takes SQLite's write
        lock (waiting up to ``busy_timeout``) before the row is read, and locks
        the row on Postgres."""
        session.execute(text("UPDATE paper_account SET id = id WHERE id = 1"))
        return session.query(PaperAccount).filter_by(id=1).with_for_update().first()

    def _create_entry_snapshot(
        self,
        session,
        symbol: str,
        strategy_id: Optional[str],
        pilot_id: Optional[str],
        experiment_arm: Optional[str],
        entry_ts: datetime,
        entry_price: float,
        side: str,
        qty: float,
        client_order_id: Optional[str],
        provenance: Optional[str] = None,
        provenance_tag: Optional[str] = None,
        conviction: Optional[float] = None,
        macro_regime: Optional[str] = None,
        signal_score: Optional[float] = None,
        raw_forecast: Optional[float] = None,
        forecast_model: Optional[str] = None,
        key_indicators_json: Optional[str] = None,
        decision_rationale: Optional[str] = None,
        explicit_snapshot_id: Optional[str] = None,
    ) -> Optional[str]:
        """Forward-only entry context snapshot capture."""
        # If no snapshot context is supplied (e.g. historical/plain fill where
        # provenance and all signal metadata are omitted), do not capture or fabricate
        # a snapshot (ANTI-FABRICATION invariant).
        has_context = bool(
            provenance is not None
            or conviction is not None
            or macro_regime is not None
            or signal_score is not None
            or raw_forecast is not None
            or forecast_model is not None
            or key_indicators_json is not None
            or decision_rationale is not None
            or explicit_snapshot_id is not None
            or (strategy_id == "Manual Trade")
            or (strategy_id not in ("untagged", None, "") and pilot_id is not None)
        )
        if not has_context:
            return None

        if provenance is not None:
            prov = str(provenance).lower().strip()
            if prov not in ("signal_driven", "manual", "unknown"):
                prov = "unknown"
            tag = provenance_tag
        elif strategy_id == "Manual Trade":
            prov = "manual"
            tag = provenance_tag or "manual:ticket"
        elif (strategy_id not in ("untagged", None)) or (pilot_id is not None):
            prov = "signal_driven"
            tag = provenance_tag or (f"pilot:{pilot_id}" if pilot_id else f"strategy:{strategy_id}")
        else:
            prov = "unknown"
            tag = provenance_tag or "unknown:untagged"

        # Anti-fabrication strict rule: if provenance is manual, do not retain conviction/forecast
        if prov == "manual":
            conv_val = None
            raw_fc = None
            sig_score = None
        else:
            conv_val = float(conviction) if conviction is not None else None
            raw_fc = float(raw_forecast) if raw_forecast is not None else None
            sig_score = float(signal_score) if signal_score is not None else None

        snap_id = explicit_snapshot_id or f"snap_{uuid.uuid4().hex[:16]}"
        naive_ts = entry_ts.replace(tzinfo=None) if entry_ts else datetime.now(timezone.utc).replace(tzinfo=None)

        snapshot = PaperEntrySnapshot(
            snapshot_id=snap_id,
            trade_id=None,
            symbol=symbol.upper().strip(),
            strategy_id=strategy_id or "untagged",
            pilot_id=pilot_id,
            experiment_arm=experiment_arm,
            entry_ts=naive_ts,
            entry_price=float(entry_price),
            side=side.lower().strip(),
            qty=float(qty),
            client_order_id=client_order_id,
            provenance=prov,
            provenance_tag=tag,
            conviction=conv_val,
            macro_regime=str(macro_regime) if macro_regime else None,
            signal_score=sig_score,
            raw_forecast=raw_fc,
            forecast_model=str(forecast_model) if forecast_model else None,
            key_indicators_json=key_indicators_json,
            decision_rationale=decision_rationale,
        )
        session.add(snapshot)
        return snap_id

    def record_entry_snapshot(
        self,
        symbol: str,
        strategy_id: Optional[str],
        entry_ts: datetime,
        entry_price: float,
        side: str,
        qty: float,
        provenance: str = "unknown",
        conviction: Optional[float] = None,
        macro_regime: Optional[str] = None,
        signal_score: Optional[float] = None,
        raw_forecast: Optional[float] = None,
        key_indicators: Optional[Dict[str, Any]] = None,
        snapshot_id: Optional[str] = None,
        trade_id: Optional[str] = None,
        *,
        pilot_id: Optional[str] = None,
        experiment_arm: Optional[str] = None,
        client_order_id: Optional[str] = None,
        provenance_tag: Optional[str] = None,
        forecast_model: Optional[str] = None,
        key_indicators_json: Optional[str] = None,
        decision_rationale: Optional[str] = None,
        session=None,
    ) -> str:
        """Records an entry decision snapshot for an opening paper trade."""
        if self._readonly:
            raise RuntimeError("Cannot record entry snapshot in readonly mode.")
        _refusal = self._ledger_refusal(strategy_id or "untagged")
        if _refusal is None:
            # An entry snapshot records an opening trade: after the sleeves
            # switch the main ledger takes none for a sleeve.
            _refusal = self._switch_refusal(strategy_id, True)
        if _refusal is not None:
            raise ValueError(f"paper {self._ledger} ledger: {_refusal}")

        snap_id = snapshot_id or f"snap_{uuid.uuid4().hex[:16]}"
        indicators_json = key_indicators_json or (json.dumps(key_indicators) if key_indicators else None)
        naive_ts = entry_ts.replace(tzinfo=None) if entry_ts else datetime.now(timezone.utc).replace(tzinfo=None)

        snapshot = PaperEntrySnapshot(
            snapshot_id=snap_id,
            trade_id=trade_id,
            symbol=symbol.upper().strip(),
            strategy_id=strategy_id or "untagged",
            pilot_id=pilot_id,
            experiment_arm=experiment_arm,
            entry_ts=naive_ts,
            entry_price=float(entry_price),
            side=side.lower().strip(),
            qty=float(qty),
            client_order_id=client_order_id,
            provenance=provenance,
            provenance_tag=provenance_tag,
            conviction=float(conviction) if conviction is not None else None,
            macro_regime=macro_regime,
            signal_score=float(signal_score) if signal_score is not None else None,
            raw_forecast=float(raw_forecast) if raw_forecast is not None else None,
            forecast_model=forecast_model,
            key_indicators_json=indicators_json,
            decision_rationale=decision_rationale,
        )

        def _do_write(s):
            s.add(snapshot)
            s.flush()

        if session is not None:
            _do_write(session)
        else:
            with session_scope(self.Session) as s:
                _do_write(s)

        return snap_id

    def apply_fill(
        self,
        client_order_id: str,
        symbol: str,
        side: str,
        qty: float,
        fill_price: float,
        commission_and_fees: float = 0.0,
        target_qty: Optional[float] = None,
        status: str = OrderStatus.FILLED,
        allow_short: bool = False,
        collateral_required: Optional[float] = None,
        strategy_id: str = "untagged",
        pilot_id: Optional[str] = None,
        experiment_arm: Optional[str] = None,
        leg_group_id: Optional[str] = None,
        order_kind: Optional[str] = None,
        allow_untagged_fallback: bool = False,
        *,
        provenance: Optional[str] = None,
        provenance_tag: Optional[str] = None,
        conviction: Optional[float] = None,
        macro_regime: Optional[str] = None,
        signal_score: Optional[float] = None,
        raw_forecast: Optional[float] = None,
        forecast_model: Optional[str] = None,
        key_indicators_json: Optional[str] = None,
        decision_rationale: Optional[str] = None,
        entry_snapshot_id: Optional[str] = None,
        close_reason: Optional[str] = None,
        exit_context_json: Optional[str] = None,
        ordered_qty: Optional[float] = None,
        fill_context_json: Optional[str] = None,
    ) -> bool:

        """
        Updates cash and position. Returns True if successful, False if insufficient funds/inventory.
        Records the order.

        ``ordered_qty`` (keyword-only, default None): the quantity the order
        asked for when ``qty`` is only the part that filled (a paper
        participation-capped partial fill, ``status="partially_filled"``; the
        remainder is cancelled). ``paper_orders.qty`` records it and
        ``filled_qty`` records ``qty``. None = the order filled in full.

        ``fill_context_json`` (keyword-only, default None): the broker's
        per-order fill context (``OrderResult.fill_context``) as a JSON string,
        stored on the filled row only (``paper_orders.fill_context_json``).
        Reject rows never carry it. Telemetry: it changes nothing else.

        ``collateral_required``, when provided, is checked against available cash
        before a short position is opened or increased (mirroring the check
        already performed by ``apply_multi_leg_fill``/``apply_roll_fill``) -- a
        single-leg naked short otherwise has no margin requirement at all.

        ``allow_untagged_fallback`` (Bug 7, PR 872 remediation): when a
        position for ``strategy_id`` does not exist, this method used to
        UNCONDITIONALLY fall back to searching for an opposite-signed
        position under the legacy ``'untagged'`` bucket and silently
        treating a fill request as closing THAT position instead of
        opening a new one for the calling strategy. That is ambiguous by
        construction -- a ``sell`` with no existing ``strategy_id``
        position is equally consistent with "open a new short for
        strategy_id" and "close the untagged long" -- and the untagged
        bucket is exactly where every pre-migration legacy position
        (Bug 6) lands, so this silently misattributed PnL to
        ``'untagged'`` on essentially any strategy's first order against a
        symbol with legacy inventory. The fallback is now STRICT OPT-IN:
        it is only ever consulted when the caller explicitly passes
        ``allow_untagged_fallback=True``, signaling "I am aware of and
        intend to interact with legacy untagged inventory" (e.g. an
        operator-driven backfill/close flow). No known caller in this
        codebase currently intends the old auto-borrow behavior -- every
        real call site passes its own named ``strategy_id`` with no
        "close legacy position" intent -- so defaulting this to ``False``
        is a pure safety fix with no loss of a real capability. Use
        ``retag_position()`` to explicitly move a legacy untagged position
        onto its real strategy_id once known, instead of relying on this
        fallback at fill time.

        ``close_reason``/``exit_context_json`` (keyword-only, default None)
        label a closing fill with its real trigger (e.g.
        ``signal_risk_reduce``, see execution/trade_context.py). None keeps
        today's ``"flatten"``; an invalid value falls back to it as well.
        """
        if self._readonly:
            raise RuntimeError("Cannot apply fill in readonly mode.")
        # A sleeves-ledger exit for a held position whose id is no longer a
        # recognised sleeve label still books (re-checked under the lock).
        held_reduction_only = (self._ledger_refusal(strategy_id) is not None
                               and self._held_reduction_exempt(strategy_id, symbol, side, qty))
        if not held_reduction_only and self._refuse_wrong_ledger(client_order_id, strategy_id):
            return False
        # Sleeves switch (execution/paper_sleeves_ledger.py): read before the
        # account lock; whether THIS fill opens exposure is decided under it.
        sleeve_entries_moved = self._sleeve_entries_moved(strategy_id)
        close_reason_val = self._normalize_close_reason(close_reason, default="flatten")
            
        side = side.lower().strip()
        cost_basis_impact = qty * fill_price
        is_option_contract = (" " in symbol and "$" in symbol) or allow_short
        
        try:
            fill_price_val = float(fill_price)
            # `not (x > 0)` is True for NaN; the old `x <= 0` was False for
            # NaN and let a NaN fill price through to cash and the position.
            if not (math.isfinite(fill_price_val) and fill_price_val > 0.0):
                raise ValueError("Price must be a finite positive number")
            qty_val = float(qty)
            if not (math.isfinite(qty_val) and qty_val > 0.0):
                raise ValueError("Quantity must be a finite positive number")
            fees_val = float(commission_and_fees or 0.0)
            if not (math.isfinite(fees_val) and fees_val >= 0.0):
                raise ValueError("Commission and fees must be finite and non-negative")
        except (ValueError, TypeError):
            # Idempotency first: a retry of an already-FILLED client_order_id
            # is a no-op that returns the original result, whatever its inputs.
            # This reject branch used to run before that check and overwrite
            # the FILLED row with REJECTED, so the next valid retry filled (and
            # debited cash) a second time
            # (docs/known_issues/paper_apply_fill_filled_order_overwrite_2026_11.md).
            with session_scope(self.Session) as session:
                if self._already_filled(session, client_order_id):
                    logger.info(
                        "Paper fill %s already applied; ignoring a duplicate with "
                        "invalid inputs.", client_order_id,
                    )
                    return True
            logger.warning(
                f"Rejecting single-leg order {client_order_id}: invalid fill_price "
                f"{fill_price}, qty {qty} or commission_and_fees {commission_and_fees}"
            )
            try:
                _qty_storable = math.isfinite(float(qty))
            except (TypeError, ValueError):
                _qty_storable = False
            # paper_orders.qty is NOT NULL and a NaN binds as NULL, so an
            # order whose qty is not even a finite number is refused without
            # an order row (the warning above is its record).
            if _qty_storable:
                with session_scope(self.Session) as session:
                    self._insert_order(session, client_order_id, symbol, side, qty, 0.0, None, OrderStatus.REJECTED, target_qty, strategy_id, pilot_id, experiment_arm, leg_group_id, order_kind)
            return False

        with session_scope(self.Session) as session:
            acc = self._lock_account(session)
            if not acc:
                return False
            # Idempotency: a client_order_id that already FILLED is a no-op
            # (a retried cycle, a restarted daemon, or a double-tapped ticket
            # must not debit cash twice). Checked under the account lock.
            if self._already_filled(session, client_order_id):
                logger.info("Paper fill %s already applied; skipping duplicate.", client_order_id)
                return True

            now_ts = datetime.now(timezone.utc).replace(tzinfo=None)

            pos = session.query(PaperPosition).filter_by(symbol=symbol.upper(), strategy_id=strategy_id).with_for_update().first()
            if not pos and allow_untagged_fallback and strategy_id != "untagged":
                untagged_pos = session.query(PaperPosition).filter_by(symbol=symbol.upper(), strategy_id="untagged").with_for_update().first()
                if untagged_pos:
                    if side == "buy" and untagged_pos.qty < -_QTY_EPSILON:
                        pos = untagged_pos
                    elif side == "sell" and untagged_pos.qty > _QTY_EPSILON:
                        pos = untagged_pos
            current_qty = pos.qty if pos else 0.0

            if held_reduction_only:
                from execution.paper_sleeves_ledger import opens_exposure

                if opens_exposure(current_qty, side, qty_val):
                    _held_reason = (f"strategy_id {strategy_id!r} is not a paper sleeve; the "
                                    "paper-sleeves ledger books only reductions of positions it "
                                    "already holds under it")
                    logger.error("Paper sleeves ledger refused order %s: %s", client_order_id, _held_reason)
                    self._note_refusal(client_order_id, _held_reason)
                    return False

            if sleeve_entries_moved is not None:
                from execution.paper_sleeves_ledger import main_entry_refusal_reason, opens_exposure

                if opens_exposure(current_qty, side, qty_val):
                    _switch_reason = (f"strategy_id {strategy_id!r}: "
                                      f"{main_entry_refusal_reason(sleeve_entries_moved)}")
                    # Nothing written: a refused sleeve entry leaves no row on main.
                    logger.error("Paper main ledger refused order %s: %s", client_order_id, _switch_reason)
                    self._note_refusal(client_order_id, _switch_reason)
                    return False

            if side == "buy":
                if pos and pos.qty < -_QTY_EPSILON:
                    # Buying to close an existing short position
                    cost_to_close = cost_basis_impact + commission_and_fees
                    if not (acc.cash_balance >= cost_to_close):  # NaN-safe
                        logger.warning(f"Insufficient funds to close short paper position of {qty} {symbol}")
                        self._insert_order(session, client_order_id, symbol, side, qty, 0.0, None, OrderStatus.REJECTED, target_qty, strategy_id, pilot_id, experiment_arm, leg_group_id, order_kind)
                        return False
                    acc.cash_balance -= cost_to_close

                    closed_qty = min(abs(pos.qty), qty)
                    prorated_comm = commission_and_fees * (closed_qty / qty) if qty > 0 else 0.0
                    self._record_closed_trade(session, pos, closed_qty, fill_price, close_reason_val, prorated_comm, exit_context_json=exit_context_json)
                    # The rest of this fill's fees open the flipped long (if any).
                    flip_entry_fees = max(0.0, commission_and_fees - prorated_comm)

                    new_qty = pos.qty + qty
                    if abs(new_qty) < _QTY_EPSILON:
                        session.delete(pos)
                    elif new_qty > 0:
                        # Short fully closed and flipped through zero into a
                        # brand-new long -- reset entry_ts along with
                        # avg_entry_price rather than leaving it pinned to the
                        # now-fully-closed short's open time.
                        snap_id = self._create_entry_snapshot(
                            session=session, symbol=symbol, strategy_id=strategy_id, pilot_id=pilot_id,
                            experiment_arm=experiment_arm, entry_ts=now_ts, entry_price=fill_price,
                            side="buy", qty=new_qty, client_order_id=client_order_id,
                            provenance=provenance, provenance_tag=provenance_tag, conviction=conviction,
                            macro_regime=macro_regime, signal_score=signal_score, raw_forecast=raw_forecast,
                            forecast_model=forecast_model, key_indicators_json=key_indicators_json,
                            decision_rationale=decision_rationale, explicit_snapshot_id=entry_snapshot_id,
                        )
                        pos.qty = new_qty
                        pos.avg_entry_price = fill_price
                        pos.entry_ts = now_ts
                        pos.entry_snapshot_id = snap_id
                        pos.entry_fees = flip_entry_fees
                    else:
                        pos.qty = new_qty
                else:
                    # Buying to open long. Only FREE cash pays for it: open stock
                    # shorts' proceeds stay reserved (_reserved_short_proceeds).
                    total_cost = cost_basis_impact + commission_and_fees
                    free_cash = acc.cash_balance - self._reserved_short_proceeds_in(session)
                    if not (free_cash >= total_cost):  # NaN-safe
                        # The agent ledger is a blinded study's account: no balance in the log.
                        amounts = ("amounts withheld" if self._ledger == LEDGER_AGENT else
                                   f"cash={acc.cash_balance}, free cash={free_cash}, cost={total_cost}")
                        logger.warning(f"Insufficient funds for paper buy of {qty} {symbol}: {amounts}")
                        self._insert_order(session, client_order_id, symbol, side, qty, 0.0, None, OrderStatus.REJECTED, target_qty, strategy_id, pilot_id, experiment_arm, leg_group_id, order_kind)
                        return False

                    acc.cash_balance -= total_cost

                    if pos:
                        # Averaging into an existing position -- avg_entry_price
                        # is a weighted average, and entry_ts is likewise left
                        # untouched rather than reset to now.
                        new_qty = pos.qty + qty
                        pos.avg_entry_price = ((pos.qty * pos.avg_entry_price) + cost_basis_impact) / new_qty
                        pos.qty = new_qty
                        pos.entry_fees = float(pos.entry_fees or 0.0) + commission_and_fees
                    else:
                        snap_id = self._create_entry_snapshot(
                            session=session, symbol=symbol, strategy_id=strategy_id, pilot_id=pilot_id,
                            experiment_arm=experiment_arm, entry_ts=now_ts, entry_price=fill_price,
                            side="buy", qty=qty, client_order_id=client_order_id,
                            provenance=provenance, provenance_tag=provenance_tag, conviction=conviction,
                            macro_regime=macro_regime, signal_score=signal_score, raw_forecast=raw_forecast,
                            forecast_model=forecast_model, key_indicators_json=key_indicators_json,
                            decision_rationale=decision_rationale, explicit_snapshot_id=entry_snapshot_id,
                        )
                        pos = PaperPosition(
                            symbol=symbol.upper(), strategy_id=strategy_id, pilot_id=pilot_id,
                            experiment_arm=experiment_arm, qty=qty, avg_entry_price=fill_price,
                            entry_ts=now_ts, entry_snapshot_id=snap_id,
                            entry_fees=commission_and_fees,
                        )
                        session.add(pos)

            elif side == "sell":
                if pos and pos.qty > _QTY_EPSILON:
                    # Selling against long inventory
                    if pos.qty < qty - _QTY_EPSILON and not is_option_contract:
                        logger.warning(f"Insufficient inventory for paper sell of {qty} {symbol}: pos={current_qty}")
                        self._insert_order(session, client_order_id, symbol, side, qty, 0.0, None, OrderStatus.REJECTED, target_qty, strategy_id, pilot_id, experiment_arm, leg_group_id, order_kind)
                        return False

                    if pos.qty < qty - _QTY_EPSILON and is_option_contract:
                        # Overselling past long inventory opens/increases a naked
                        # short -- require the same collateral check as opening
                        # one from flat (below).
                        if collateral_required and collateral_required > 0 and acc.cash_balance < collateral_required:
                            logger.warning(f"Insufficient collateral for paper short sell of {qty} {symbol}: required={collateral_required}, cash={acc.cash_balance}")
                            self._insert_order(session, client_order_id, symbol, side, qty, 0.0, None, OrderStatus.REJECTED, target_qty, strategy_id, pilot_id, experiment_arm, leg_group_id, order_kind)
                            return False

                    total_proceeds = cost_basis_impact - commission_and_fees
                    acc.cash_balance += total_proceeds

                    closed_qty = min(pos.qty, qty)
                    prorated_comm = commission_and_fees * (closed_qty / qty) if qty > 0 else 0.0
                    self._record_closed_trade(session, pos, closed_qty, fill_price, close_reason_val, prorated_comm, exit_context_json=exit_context_json)
                    # The rest of this fill's fees open the flipped short (if any).
                    flip_entry_fees = max(0.0, commission_and_fees - prorated_comm)

                    pos.qty -= qty
                    if abs(pos.qty) < _QTY_EPSILON:
                        session.delete(pos)
                    elif pos.qty < -_QTY_EPSILON:
                        # Long fully closed and flipped through zero into a
                        # brand-new short -- same entry_ts reset reasoning as
                        # the buy-side flip above.
                        snap_id = self._create_entry_snapshot(
                            session=session, symbol=symbol, strategy_id=strategy_id, pilot_id=pilot_id,
                            experiment_arm=experiment_arm, entry_ts=now_ts, entry_price=fill_price,
                            side="sell", qty=abs(pos.qty), client_order_id=client_order_id,
                            provenance=provenance, provenance_tag=provenance_tag, conviction=conviction,
                            macro_regime=macro_regime, signal_score=signal_score, raw_forecast=raw_forecast,
                            forecast_model=forecast_model, key_indicators_json=key_indicators_json,
                            decision_rationale=decision_rationale, explicit_snapshot_id=entry_snapshot_id,
                        )
                        pos.avg_entry_price = fill_price
                        pos.entry_ts = now_ts
                        pos.entry_snapshot_id = snap_id
                        pos.entry_fees = flip_entry_fees
                else:
                    # Selling to open short (options or short stock)
                    if not is_option_contract:
                        logger.warning(f"Insufficient inventory for paper sell of {qty} {symbol}: pos={current_qty}")
                        self._insert_order(session, client_order_id, symbol, side, qty, 0.0, None, OrderStatus.REJECTED, target_qty, strategy_id, pilot_id, experiment_arm, leg_group_id, order_kind)
                        return False

                    # Collateral comes from FREE cash: another open stock short's
                    # proceeds cannot collateralise this one too.
                    free_cash = acc.cash_balance - self._reserved_short_proceeds_in(session)
                    if collateral_required and collateral_required > 0 and not (free_cash >= collateral_required):
                        logger.warning(f"Insufficient collateral for paper short sell of {qty} {symbol}: required={collateral_required}, cash={acc.cash_balance}, free cash={free_cash}")
                        self._insert_order(session, client_order_id, symbol, side, qty, 0.0, None, OrderStatus.REJECTED, target_qty, strategy_id, pilot_id, experiment_arm, leg_group_id, order_kind)
                        return False

                    total_proceeds = cost_basis_impact - commission_and_fees
                    acc.cash_balance += total_proceeds

                    if pos:
                        # Averaging into an existing short -- entry_ts left
                        # untouched, same reasoning as the long-side average-in.
                        new_qty = pos.qty - qty
                        pos.avg_entry_price = ((abs(pos.qty) * pos.avg_entry_price) + cost_basis_impact) / abs(new_qty)
                        pos.qty = new_qty
                        pos.entry_fees = float(pos.entry_fees or 0.0) + commission_and_fees
                    else:
                        snap_id = self._create_entry_snapshot(
                            session=session, symbol=symbol, strategy_id=strategy_id, pilot_id=pilot_id,
                            experiment_arm=experiment_arm, entry_ts=now_ts, entry_price=fill_price,
                            side="sell", qty=qty, client_order_id=client_order_id,
                            provenance=provenance, provenance_tag=provenance_tag, conviction=conviction,
                            macro_regime=macro_regime, signal_score=signal_score, raw_forecast=raw_forecast,
                            forecast_model=forecast_model, key_indicators_json=key_indicators_json,
                            decision_rationale=decision_rationale, explicit_snapshot_id=entry_snapshot_id,
                        )
                        pos = PaperPosition(
                            symbol=symbol.upper(), strategy_id=strategy_id, pilot_id=pilot_id,
                            experiment_arm=experiment_arm, qty=-qty, avg_entry_price=fill_price,
                            entry_ts=now_ts, entry_snapshot_id=snap_id,
                            entry_fees=commission_and_fees,
                        )
                        session.add(pos)

            else:
                return False

            try:
                _ordered = float(ordered_qty) if ordered_qty is not None else qty
                if not (math.isfinite(_ordered) and _ordered >= qty):
                    _ordered = qty
            except (TypeError, ValueError):
                _ordered = qty
            _fc = fill_context_json if isinstance(fill_context_json, str) and fill_context_json else None
            self._insert_order(session, client_order_id, symbol, side, _ordered, qty, fill_price, status, target_qty, strategy_id, pilot_id, experiment_arm, leg_group_id, order_kind, fill_context_json=_fc)
            return True

    def apply_multi_leg_fill(
        self,
        client_order_id: str,
        symbol: str,
        strategy_name: str,
        contracts: int,
        legs: List[Dict[str, Any]],
        net_cash_impact: float,
        commission_and_fees: float,
        collateral_required: Optional[float] = None,
        status: str = OrderStatus.FILLED,
        strategy_id: str = "untagged",
        pilot_id: Optional[str] = None,
        experiment_arm: Optional[str] = None,
        allow_untagged_fallback: bool = False,
        *,
        provenance: Optional[str] = None,
        provenance_tag: Optional[str] = None,
        conviction: Optional[float] = None,
        macro_regime: Optional[str] = None,
        signal_score: Optional[float] = None,
        raw_forecast: Optional[float] = None,
        forecast_model: Optional[str] = None,
        key_indicators_json: Optional[str] = None,
        decision_rationale: Optional[str] = None,
    ) -> bool:
        """
        Executes an atomic multi-leg options order fill across all legs and updates cash balance.
        net_cash_impact: signed cash change (negative for net debit + commission, positive for net credit - commission).

        ``allow_untagged_fallback``: see ``apply_fill``'s docstring (Bug 7,
        PR 872 remediation) -- same strict-opt-in gate on the per-leg
        legacy-``'untagged'``-position fallback below, defaulting to
        ``False`` so a multi-leg strategy's own order flow can never
        accidentally borrow (and misattribute the PnL of) another
        strategy's or the legacy bucket's position.

        ``decision_context``: see ``apply_fill``'s docstring -- same
        forward-only, best-effort capture, applied identically to EVERY leg
        that opens a new position in this call (a multi-leg strategy's legs
        share one directive/conviction, so each leg's own
        ``paper_closed_trades`` row -- itself already one-row-per-leg --
        gets a matching snapshot at the same granularity).
        """
        if self._readonly:
            raise RuntimeError("Cannot apply fill in readonly mode.")
        if self._refuse_wrong_ledger(client_order_id, strategy_id, structural_sleeves=True):
            return False

        with session_scope(self.Session) as session:
            acc = self._lock_account(session)
            if not acc:
                return False
            # Idempotency: a client_order_id that already FILLED is a no-op
            # (a retried cycle, a restarted daemon, or a double-tapped ticket
            # must not debit cash twice). Checked under the account lock.
            if self._already_filled(session, client_order_id):
                logger.info("Paper fill %s already applied; skipping duplicate.", client_order_id)
                return True

            # Validate every leg's fill_price/qty and the order-level cash
            # inputs before processing. `x <= 0.0` is False for NaN, so the
            # check is `not (isfinite(x) and x > 0)` (same as apply_fill): a
            # NaN that got through would make `acc.cash_balance +=
            # net_cash_impact` NaN for good (bug sweep 2026-11, P4).
            _ml_reason = _invalid_option_order_inputs(
                net_cash_impact, commission_and_fees, collateral_required
            )
            for leg in legs:
                try:
                    price = float(leg.get("fill_price", 0.0))
                    if not (math.isfinite(price) and price > 0.0):
                        raise ValueError("Price must be positive and finite")
                    leg_qty_chk = float(leg.get("qty", contracts))
                    if not (math.isfinite(leg_qty_chk) and leg_qty_chk > 0.0):
                        raise ValueError("Leg qty must be positive and finite")
                    if _ml_reason is not None:
                        raise ValueError(_ml_reason)
                except (ValueError, TypeError):
                    logger.warning(f"Rejecting multi-leg order {client_order_id}: missing or invalid fill_price/qty/cash input in leg")
                    self._insert_order(
                        # Bare `symbol`, matching every other rejection/success
                        # path in this file -- strategy attribution lives in
                        # the strategy_id column, not baked into the symbol
                        # string (see apply_roll_fill's own f"ROLL {symbol}"
                        # sibling, which is a distinct, intentional order-kind
                        # prefix, not a strategy-name leak).
                        session, client_order_id, symbol, "BUY" if net_cash_impact < 0 else "SELL",
                        float(contracts), 0.0, None, OrderStatus.REJECTED, float(contracts),
                        strategy_id, pilot_id, experiment_arm, None, "parent"
                    )
                    return False
            if _ml_reason is not None:  # an order with no legs skips the loop
                logger.warning("Rejecting multi-leg order %s: %s", client_order_id, _ml_reason)
                self._insert_order(
                    session, client_order_id, symbol, "SELL",
                    float(contracts), 0.0, None, OrderStatus.REJECTED, float(contracts),
                    strategy_id, pilot_id, experiment_arm, None, "parent"
                )
                return False

            # Check cash sufficiency
            if net_cash_impact < 0 and acc.cash_balance < abs(net_cash_impact):
                logger.warning(
                    f"Insufficient funds for multi-leg order {client_order_id}: "
                    f"cash={acc.cash_balance:.2f}, required={abs(net_cash_impact):.2f}"
                )
                self._insert_order(
                    session, client_order_id, symbol, "BUY",
                    float(contracts), 0.0, None, OrderStatus.REJECTED, float(contracts),
                    strategy_id, pilot_id, experiment_arm, None, "parent"
                )
                return False

            if collateral_required and collateral_required > 0 and acc.cash_balance < collateral_required:
                logger.warning(
                    f"Insufficient collateral for multi-leg credit order {client_order_id}: "
                    f"cash={acc.cash_balance:.2f}, collateral={collateral_required:.2f}"
                )
                self._insert_order(
                    session, client_order_id, symbol, "SELL",
                    float(contracts), 0.0, None, OrderStatus.REJECTED, float(contracts),
                    strategy_id, pilot_id, experiment_arm, None, "parent"
                )
                return False

            # Update account cash
            acc.cash_balance += net_cash_impact

            now_ts = datetime.now(timezone.utc).replace(tzinfo=None)

            # Update each constituent leg position
            for idx, leg in enumerate(legs):
                leg_coid = f"{client_order_id}_L{idx+1}"
                leg_symbol = str(leg["symbol"]).upper().strip()
                leg_side = str(leg.get("side", "buy")).lower().strip()
                leg_qty = float(leg.get("qty", contracts))
                leg_fill_price = float(leg["fill_price"])  # Already validated above
                leg_cost = leg_qty * leg_fill_price

                pos = session.query(PaperPosition).filter_by(symbol=leg_symbol, strategy_id=strategy_id).with_for_update().first()
                if not pos and allow_untagged_fallback and strategy_id != "untagged":
                    untagged_pos = session.query(PaperPosition).filter_by(symbol=leg_symbol, strategy_id="untagged").with_for_update().first()
                    if untagged_pos:
                        if leg_side == "buy" and untagged_pos.qty < -_QTY_EPSILON:
                            pos = untagged_pos
                        elif leg_side == "sell" and untagged_pos.qty > _QTY_EPSILON:
                            pos = untagged_pos

                if leg_side == "buy":
                    if pos and pos.qty < -_QTY_EPSILON:
                        # Buying to close short
                        closed_qty = min(abs(pos.qty), leg_qty)
                        prorated_comm = commission_and_fees * (closed_qty / leg_qty) / len(legs) if leg_qty > 0 else 0.0
                        self._record_closed_trade(session, pos, closed_qty, leg_fill_price, "flatten", prorated_comm)

                        new_qty = pos.qty + leg_qty
                        if abs(new_qty) < _QTY_EPSILON:
                            session.delete(pos)
                        elif new_qty > 0:
                            # Flipped through zero -- brand-new position basis.
                            snap_id = self._create_entry_snapshot(
                                session=session, symbol=leg_symbol, strategy_id=strategy_id, pilot_id=pilot_id,
                                experiment_arm=experiment_arm, entry_ts=now_ts, entry_price=leg_fill_price,
                                side="buy", qty=new_qty, client_order_id=leg_coid,
                                provenance=provenance, provenance_tag=provenance_tag, conviction=conviction,
                                macro_regime=macro_regime, signal_score=signal_score, raw_forecast=raw_forecast,
                                forecast_model=forecast_model, key_indicators_json=key_indicators_json,
                                decision_rationale=decision_rationale,
                            )
                            pos.qty = new_qty
                            pos.avg_entry_price = leg_fill_price
                            pos.entry_ts = now_ts
                            pos.entry_snapshot_id = snap_id
                        else:
                            pos.qty = new_qty
                    elif pos:
                        # Averaging in -- entry_ts left untouched.
                        new_qty = pos.qty + leg_qty
                        pos.avg_entry_price = ((pos.qty * pos.avg_entry_price) + leg_cost) / new_qty
                        pos.qty = new_qty
                    else:
                        snap_id = self._create_entry_snapshot(
                            session=session, symbol=leg_symbol, strategy_id=strategy_id, pilot_id=pilot_id,
                            experiment_arm=experiment_arm, entry_ts=now_ts, entry_price=leg_fill_price,
                            side="buy", qty=leg_qty, client_order_id=leg_coid,
                            provenance=provenance, provenance_tag=provenance_tag, conviction=conviction,
                            macro_regime=macro_regime, signal_score=signal_score, raw_forecast=raw_forecast,
                            forecast_model=forecast_model, key_indicators_json=key_indicators_json,
                            decision_rationale=decision_rationale,
                        )
                        pos = PaperPosition(symbol=leg_symbol, strategy_id=strategy_id, pilot_id=pilot_id, experiment_arm=experiment_arm, qty=leg_qty, avg_entry_price=leg_fill_price, entry_ts=now_ts, entry_snapshot_id=snap_id)
                        session.add(pos)
                elif leg_side == "sell":
                    if pos and pos.qty > _QTY_EPSILON:
                        closed_qty = min(pos.qty, leg_qty)
                        prorated_comm = commission_and_fees * (closed_qty / leg_qty) / len(legs) if leg_qty > 0 else 0.0
                        self._record_closed_trade(session, pos, closed_qty, leg_fill_price, "flatten", prorated_comm)

                        pos.qty -= leg_qty
                        if abs(pos.qty) < _QTY_EPSILON:
                            session.delete(pos)
                        elif pos.qty < -_QTY_EPSILON:
                            # Flipped through zero -- brand-new position basis.
                            snap_id = self._create_entry_snapshot(
                                session=session, symbol=leg_symbol, strategy_id=strategy_id, pilot_id=pilot_id,
                                experiment_arm=experiment_arm, entry_ts=now_ts, entry_price=leg_fill_price,
                                side="sell", qty=abs(pos.qty), client_order_id=leg_coid,
                                provenance=provenance, provenance_tag=provenance_tag, conviction=conviction,
                                macro_regime=macro_regime, signal_score=signal_score, raw_forecast=raw_forecast,
                                forecast_model=forecast_model, key_indicators_json=key_indicators_json,
                                decision_rationale=decision_rationale,
                            )
                            pos.avg_entry_price = leg_fill_price
                            pos.entry_ts = now_ts
                            pos.entry_snapshot_id = snap_id
                    elif pos:
                        # Averaging in -- entry_ts left untouched.
                        new_qty = pos.qty - leg_qty
                        pos.avg_entry_price = ((abs(pos.qty) * pos.avg_entry_price) + leg_cost) / abs(new_qty)
                        pos.qty = new_qty
                    else:
                        snap_id = self._create_entry_snapshot(
                            session=session, symbol=leg_symbol, strategy_id=strategy_id, pilot_id=pilot_id,
                            experiment_arm=experiment_arm, entry_ts=now_ts, entry_price=leg_fill_price,
                            side="sell", qty=leg_qty, client_order_id=leg_coid,
                            provenance=provenance, provenance_tag=provenance_tag, conviction=conviction,
                            macro_regime=macro_regime, signal_score=signal_score, raw_forecast=raw_forecast,
                            forecast_model=forecast_model, key_indicators_json=key_indicators_json,
                            decision_rationale=decision_rationale,
                        )
                        pos = PaperPosition(symbol=leg_symbol, strategy_id=strategy_id, pilot_id=pilot_id, experiment_arm=experiment_arm, qty=-leg_qty, avg_entry_price=leg_fill_price, entry_ts=now_ts, entry_snapshot_id=snap_id)
                        session.add(pos)

                # Record individual leg order
                self._insert_order(
                    session, leg_coid, leg_symbol, leg_side, leg_qty, leg_qty, leg_fill_price, status, leg_qty,
                    strategy_id, pilot_id, experiment_arm, client_order_id, "leg"
                )

            # Record parent multi-leg order
            parent_side = "BUY" if net_cash_impact < 0 else "SELL"
            avg_contract_price = abs(net_cash_impact) / (contracts * 100.0) if contracts > 0 else 0.0
            self._insert_order(
                session, client_order_id, symbol, parent_side,
                float(contracts), float(contracts), avg_contract_price, status, float(contracts),
                strategy_id, pilot_id, experiment_arm, None, "parent"
            )

            return True

    def apply_roll_fill(
        self,
        client_order_id: str,
        symbol: str,
        close_legs: List[Dict[str, Any]],
        open_legs: List[Dict[str, Any]],
        net_cash_impact: Optional[float] = None,
        commission_and_fees: Optional[float] = None,
        contracts: int = 1,
        limit_price: Optional[float] = None,
        collateral_required: Optional[float] = None,
        status: str = OrderStatus.FILLED,
        strategy_id: str = "untagged",
        pilot_id: Optional[str] = None,
        experiment_arm: Optional[str] = None,
        allow_untagged_fallback: bool = False,
        *,
        provenance: Optional[str] = None,
        provenance_tag: Optional[str] = None,
        conviction: Optional[float] = None,
        macro_regime: Optional[str] = None,
        signal_score: Optional[float] = None,
        raw_forecast: Optional[float] = None,
        forecast_model: Optional[str] = None,
        key_indicators_json: Optional[str] = None,
        decision_rationale: Optional[str] = None,
    ) -> bool:
        """
        Executes an atomic roll order: closes existing position legs and opens new expiration legs in a single transaction.

        ``allow_untagged_fallback``: see ``apply_fill``'s docstring (Bug 7,
        PR 872 remediation) -- same strict-opt-in gate on the per-leg
        legacy-``'untagged'``-position fallback below, defaulting to
        ``False``.
        """
        if self._readonly:
            raise RuntimeError("Cannot apply fill in readonly mode.")
        if self._refuse_wrong_ledger(client_order_id, strategy_id, structural_sleeves=True):
            return False

        # Combine close and open legs
        all_legs = []
        for l in close_legs:
            all_legs.append({**l, "action": "close"})
        for l in open_legs:
            all_legs.append({**l, "action": "open"})

        if commission_and_fees is None:
            commission_and_fees = 0.65 * contracts * len(all_legs)

        if net_cash_impact is None:
            # Calculate from leg prices. Whether the ×100 contract multiplier
            # applies is determined by WHICH field actually carries the price
            # (this codebase's leg-dict convention: "fill_price" is always
            # already a per-contract dollar amount, "raw_price" is per-share),
            # never by guessing from the price's magnitude -- a premium ≥$50
            # /share (deep ITM, LEAPS) is a legitimate raw_price and must
            # still be scaled by 100, which a `price < 50.0` heuristic gets
            # silently wrong.
            leg_cash_sum = 0.0
            for l in all_legs:
                side = str(l.get("side", "buy")).lower().strip()
                qty = float(l.get("qty", contracts))
                option_multiplier = 100.0 if " " in str(l.get("symbol", "")) else 1.0
                fill_price_raw = l.get("fill_price")
                if fill_price_raw:
                    # Already a full per-contract dollar amount -- use as-is.
                    price = float(fill_price_raw)
                    scale = 1.0
                else:
                    price = float(l.get("raw_price", 0.0) or 0.0)
                    scale = option_multiplier
                if side == "buy":
                    leg_cash_sum -= qty * price * scale
                else:
                    leg_cash_sum += qty * price * scale
            net_cash_impact = leg_cash_sum - commission_and_fees

        with session_scope(self.Session) as session:
            acc = self._lock_account(session)
            if not acc:
                return False
            # Idempotency: a client_order_id that already FILLED is a no-op
            # (a retried cycle, a restarted daemon, or a double-tapped ticket
            # must not debit cash twice). Checked under the account lock.
            if self._already_filled(session, client_order_id):
                logger.info("Paper fill %s already applied; skipping duplicate.", client_order_id)
                return True

            # Validate all legs have a positive, finite price and qty (and the
            # order-level cash inputs are finite) before processing -- the
            # same NaN-safe form as apply_fill (bug sweep 2026-11, P4).
            _roll_reason = _invalid_option_order_inputs(
                net_cash_impact, commission_and_fees, collateral_required
            )
            for leg in all_legs:
                try:
                    price_val = leg.get("fill_price")
                    if price_val is None:
                        price_val = leg.get("raw_price")
                    price = float(price_val if price_val is not None else 0.0)
                    if not (math.isfinite(price) and price > 0.0):
                        raise ValueError("Price must be positive and finite")
                    leg_qty_chk = float(leg.get("qty", contracts))
                    if not (math.isfinite(leg_qty_chk) and leg_qty_chk > 0.0):
                        raise ValueError("Leg qty must be positive and finite")
                    if _roll_reason is not None:
                        raise ValueError(_roll_reason)
                except (ValueError, TypeError):
                    logger.warning(f"Rejecting roll order {client_order_id}: missing or invalid fill_price/raw_price/qty/cash input in leg")
                    self._insert_order(
                        session, client_order_id, f"ROLL {symbol}", "BUY" if net_cash_impact < 0 else "SELL",
                        float(contracts), 0.0, None, OrderStatus.REJECTED, float(contracts),
                        strategy_id, pilot_id, experiment_arm, None, "parent"
                    )
                    return False
            if _roll_reason is not None:  # a roll with no legs skips the loop
                logger.warning("Rejecting roll order %s: %s", client_order_id, _roll_reason)
                self._insert_order(
                    session, client_order_id, f"ROLL {symbol}", "SELL",
                    float(contracts), 0.0, None, OrderStatus.REJECTED, float(contracts),
                    strategy_id, pilot_id, experiment_arm, None, "parent"
                )
                return False

            # Check cash sufficiency
            if net_cash_impact < 0 and acc.cash_balance < abs(net_cash_impact):
                logger.warning(
                    f"Insufficient funds for roll order {client_order_id}: "
                    f"cash={acc.cash_balance:.2f}, required={abs(net_cash_impact):.2f}"
                )
                self._insert_order(
                    session, client_order_id, symbol, "BUY",
                    float(contracts), 0.0, None, OrderStatus.REJECTED, float(contracts),
                    strategy_id, pilot_id, experiment_arm, None, "parent"
                )
                return False

            if collateral_required and collateral_required > 0 and acc.cash_balance < collateral_required:
                logger.warning(
                    f"Insufficient collateral for roll order {client_order_id}: "
                    f"cash={acc.cash_balance:.2f}, collateral={collateral_required:.2f}"
                )
                self._insert_order(
                    session, client_order_id, symbol, "SELL",
                    float(contracts), 0.0, None, OrderStatus.REJECTED, float(contracts),
                    strategy_id, pilot_id, experiment_arm, None, "parent"
                )
                return False

            # Update account cash
            acc.cash_balance += net_cash_impact

            now_ts = datetime.now(timezone.utc).replace(tzinfo=None)

            # Update each constituent leg position
            for idx, leg in enumerate(all_legs):
                leg_coid = f"{client_order_id}_L{idx+1}"
                leg_symbol = str(leg["symbol"]).upper().strip()
                leg_side = str(leg.get("side", "buy")).lower().strip()
                leg_qty = float(leg.get("qty", contracts))
                price_val = leg.get("fill_price")
                if price_val is None:
                    price_val = leg.get("raw_price")
                leg_fill_price = float(price_val)  # Already validated above
                leg_cost = leg_qty * leg_fill_price

                pos = session.query(PaperPosition).filter_by(symbol=leg_symbol, strategy_id=strategy_id).with_for_update().first()
                if not pos and allow_untagged_fallback and strategy_id != "untagged":
                    untagged_pos = session.query(PaperPosition).filter_by(symbol=leg_symbol, strategy_id="untagged").with_for_update().first()
                    if untagged_pos:
                        if leg_side == "buy" and untagged_pos.qty < -_QTY_EPSILON:
                            pos = untagged_pos
                        elif leg_side == "sell" and untagged_pos.qty > _QTY_EPSILON:
                            pos = untagged_pos

                if leg_side == "buy":
                    if pos and pos.qty < -_QTY_EPSILON:
                        # Buying to close short
                        closed_qty = min(abs(pos.qty), leg_qty)
                        prorated_comm = commission_and_fees * (closed_qty / leg_qty) / len(all_legs) if leg_qty > 0 else 0.0
                        self._record_closed_trade(session, pos, closed_qty, leg_fill_price, "roll", prorated_comm)

                        new_qty = pos.qty + leg_qty
                        if abs(new_qty) < _QTY_EPSILON:
                            session.delete(pos)
                        elif new_qty > 0:
                            # Flipped through zero -- brand-new position basis.
                            snap_id = self._create_entry_snapshot(
                                session=session, symbol=leg_symbol, strategy_id=strategy_id, pilot_id=pilot_id,
                                experiment_arm=experiment_arm, entry_ts=now_ts, entry_price=leg_fill_price,
                                side="buy", qty=new_qty, client_order_id=leg_coid,
                                provenance=provenance, provenance_tag=provenance_tag, conviction=conviction,
                                macro_regime=macro_regime, signal_score=signal_score, raw_forecast=raw_forecast,
                                forecast_model=forecast_model, key_indicators_json=key_indicators_json,
                                decision_rationale=decision_rationale,
                            )
                            pos.qty = new_qty
                            pos.avg_entry_price = leg_fill_price
                            pos.entry_ts = now_ts
                            pos.entry_snapshot_id = snap_id
                        else:
                            pos.qty = new_qty
                    elif pos:
                        # Averaging in -- entry_ts left untouched.
                        new_qty = pos.qty + leg_qty
                        pos.avg_entry_price = ((pos.qty * pos.avg_entry_price) + leg_cost) / new_qty
                        pos.qty = new_qty
                    else:
                        snap_id = self._create_entry_snapshot(
                            session=session, symbol=leg_symbol, strategy_id=strategy_id, pilot_id=pilot_id,
                            experiment_arm=experiment_arm, entry_ts=now_ts, entry_price=leg_fill_price,
                            side="buy", qty=leg_qty, client_order_id=leg_coid,
                            provenance=provenance, provenance_tag=provenance_tag, conviction=conviction,
                            macro_regime=macro_regime, signal_score=signal_score, raw_forecast=raw_forecast,
                            forecast_model=forecast_model, key_indicators_json=key_indicators_json,
                            decision_rationale=decision_rationale,
                        )
                        pos = PaperPosition(symbol=leg_symbol, strategy_id=strategy_id, pilot_id=pilot_id, experiment_arm=experiment_arm, qty=leg_qty, avg_entry_price=leg_fill_price, entry_ts=now_ts, entry_snapshot_id=snap_id)
                        session.add(pos)
                elif leg_side == "sell":
                    if pos and pos.qty > _QTY_EPSILON:
                        closed_qty = min(pos.qty, leg_qty)
                        prorated_comm = commission_and_fees * (closed_qty / leg_qty) / len(all_legs) if leg_qty > 0 else 0.0
                        self._record_closed_trade(session, pos, closed_qty, leg_fill_price, "roll", prorated_comm)

                        pos.qty -= leg_qty
                        if abs(pos.qty) < _QTY_EPSILON:
                            session.delete(pos)
                        elif pos.qty < -_QTY_EPSILON:
                            # Flipped through zero -- brand-new position basis.
                            snap_id = self._create_entry_snapshot(
                                session=session, symbol=leg_symbol, strategy_id=strategy_id, pilot_id=pilot_id,
                                experiment_arm=experiment_arm, entry_ts=now_ts, entry_price=leg_fill_price,
                                side="sell", qty=abs(pos.qty), client_order_id=leg_coid,
                                provenance=provenance, provenance_tag=provenance_tag, conviction=conviction,
                                macro_regime=macro_regime, signal_score=signal_score, raw_forecast=raw_forecast,
                                forecast_model=forecast_model, key_indicators_json=key_indicators_json,
                                decision_rationale=decision_rationale,
                            )
                            pos.avg_entry_price = leg_fill_price
                            pos.entry_ts = now_ts
                            pos.entry_snapshot_id = snap_id
                    elif pos:
                        # Averaging in -- entry_ts left untouched.
                        new_qty = pos.qty - leg_qty
                        pos.avg_entry_price = ((abs(pos.qty) * pos.avg_entry_price) + leg_cost) / abs(new_qty)
                        pos.qty = new_qty
                    else:
                        snap_id = self._create_entry_snapshot(
                            session=session, symbol=leg_symbol, strategy_id=strategy_id, pilot_id=pilot_id,
                            experiment_arm=experiment_arm, entry_ts=now_ts, entry_price=leg_fill_price,
                            side="sell", qty=leg_qty, client_order_id=leg_coid,
                            provenance=provenance, provenance_tag=provenance_tag, conviction=conviction,
                            macro_regime=macro_regime, signal_score=signal_score, raw_forecast=raw_forecast,
                            forecast_model=forecast_model, key_indicators_json=key_indicators_json,
                            decision_rationale=decision_rationale,
                        )
                        pos = PaperPosition(symbol=leg_symbol, strategy_id=strategy_id, pilot_id=pilot_id, experiment_arm=experiment_arm, qty=-leg_qty, avg_entry_price=leg_fill_price, entry_ts=now_ts, entry_snapshot_id=snap_id)
                        session.add(pos)

                # Record individual leg order
                self._insert_order(
                    session, leg_coid, leg_symbol, leg_side, leg_qty, leg_qty, leg_fill_price, status, leg_qty,
                    strategy_id, pilot_id, experiment_arm, client_order_id, "leg"
                )

            # Record parent roll order
            parent_side = "BUY" if net_cash_impact < 0 else "SELL"
            avg_contract_price = abs(net_cash_impact) / (contracts * 100.0) if contracts > 0 else 0.0
            self._insert_order(
                session, client_order_id, symbol, parent_side,
                float(contracts), float(contracts), avg_contract_price, status, float(contracts),
                strategy_id, pilot_id, experiment_arm, None, "parent"
            )

            return True

    # ------------------------------------------------------------------
    # Corporate actions (splits, cash dividends)
    # docs/known_issues/paper_corporate_actions_2026_11.md
    # ------------------------------------------------------------------
    @staticmethod
    def ex_date_start_utc(ex_date: str) -> datetime:
        """Naive-UTC instant the ex-date begins (00:00 America/New_York).

        A position opened before this instant was held at the prior close: it
        is split-adjusted and entitled to the dividend. One opened at or after
        it (pre-market included) already traded at post-action prices."""
        from zoneinfo import ZoneInfo

        d = date.fromisoformat(str(ex_date)[:10])
        start = datetime(d.year, d.month, d.day, tzinfo=ZoneInfo("America/New_York"))
        return start.astimezone(timezone.utc).replace(tzinfo=None)

    def _has_table(self, name: str) -> bool:
        try:
            return bool(inspect(self.engine).has_table(name))
        except Exception:  # noqa: BLE001 -- a missing table reads as absent
            return False

    def corporate_action_watchlist(self) -> Tuple[Dict[str, datetime], List[Tuple[str, str]]]:
        """Symbols a split or dividend could change, with the earliest instant
        anything about them was booked: ``({SYMBOL: earliest naive-UTC
        anchor}, [(SYMBOL, strategy_id) whose open time cannot be told])``.

        Anchors: open non-option paper positions' ``entry_ts`` (or, when it is
        NULL, the position's first FILLED order: its holding can be read from
        the order history from there on); closed trades exited in the last
        ``CA_CLOSED_LOOKBACK_DAYS`` (a late-listed split re-books their
        closes, a missed dividend is still booked); open ``rule_shadow_legs``
        ``opened_at``. An action whose ex-date starts at or before the anchor
        cannot touch the symbol. A NULL-``entry_ts`` position with no order at
        all is listed, never guessed (CONSTRAINT #4). Raises on a DB error."""
        from datetime import timedelta

        anchors: Dict[str, datetime] = {}
        unknown: List[Tuple[str, str]] = []
        if not self._has_table("paper_positions"):
            return anchors, unknown

        def _note(sym: Any, ts: Any) -> None:
            sy = str(sym or "").upper().strip()
            t = _naive_utc_or_none(ts)
            if sy and t is not None and not _is_option_symbol(sy):
                if sy not in anchors or t < anchors[sy]:
                    anchors[sy] = t

        since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=self.CA_CLOSED_LOOKBACK_DAYS)
        with session_scope(self.Session) as session:
            rows = (
                session.query(PaperPosition.symbol, PaperPosition.strategy_id, PaperPosition.entry_ts)
                .filter(PaperPosition.qty != 0)
                .all()
            )
            for sym, sid, ts in rows:
                sy = str(sym or "").upper().strip()
                if not sy or _is_option_symbol(sy):
                    continue
                if ts is None:
                    first = (
                        session.query(func.min(PaperOrder.timestamp))
                        .filter(PaperOrder.symbol == sy, PaperOrder.strategy_id == sid,
                                func.lower(PaperOrder.status).in_(tuple(_TERMINAL_FILL_STATUSES)))
                        .scalar()
                    )
                    if first is None:
                        unknown.append((sy, str(sid)))
                        continue
                    ts = first
                _note(sy, ts)
            if self._has_table("paper_closed_trades"):
                for sym, ts in (
                    session.query(PaperClosedTrade.symbol, func.min(PaperClosedTrade.entry_ts))
                    .filter(PaperClosedTrade.exit_ts >= since, PaperClosedTrade.entry_ts.isnot(None))
                    .group_by(PaperClosedTrade.symbol)
                    .all()
                ):
                    _note(sym, ts)
            if self._has_table("rule_shadow_legs"):
                for sym, opened in session.execute(text(
                    "SELECT symbol, opened_at FROM rule_shadow_legs WHERE status = 'open'"
                )).fetchall():
                    _note(sym, opened)
        return anchors, unknown

    def corporate_action_ledger_symbols(self) -> set:
        """Symbols whose dividends can be owed: open non-option positions and
        holdings closed in the last ``CA_CLOSED_LOOKBACK_DAYS`` (shadow legs
        never earn dividends)."""
        from datetime import timedelta

        out = self.open_stock_position_symbols()
        if not self._has_table("paper_closed_trades"):
            return out
        since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=self.CA_CLOSED_LOOKBACK_DAYS)
        with session_scope(self.Session) as session:
            rows = (session.query(PaperClosedTrade.symbol)
                    .filter(PaperClosedTrade.exit_ts >= since).distinct().all())
        out |= {str(r[0]).upper().strip() for r in rows
                if r[0] and not _is_option_symbol(str(r[0]).upper().strip())}
        return out

    def corporate_action_checked_symbols(self, session_date: str, action_type: str) -> set:
        """Symbols already fetched successfully this ET session."""
        if not self._has_table("paper_corporate_action_checks"):
            return set()
        with session_scope(self.Session) as session:
            rows = (
                session.query(PaperCorporateActionCheck.symbol)
                .filter(PaperCorporateActionCheck.session_date == session_date,
                        PaperCorporateActionCheck.action_type == action_type)
                .all()
            )
        return {str(r[0]).upper() for r in rows if r[0]}

    def mark_corporate_action_checked(self, symbols: Iterable[str], session_date: str, action_type: str) -> int:
        """Record a successful fetch (idempotent). Returns rows written."""
        if self._readonly:
            raise RuntimeError("Cannot write corporate-action checks in readonly mode.")
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        n = 0
        with session_scope(self.Session) as session:
            for sym in {str(s).upper().strip() for s in symbols if s}:
                if session.get(PaperCorporateActionCheck, (sym, session_date, action_type)) is None:
                    session.add(PaperCorporateActionCheck(
                        symbol=sym, session_date=session_date, action_type=action_type, checked_at=now))
                    n += 1
        return n

    def split_full_checks(self, symbols: Iterable[str]) -> Dict[str, Tuple[str, datetime]]:
        """``{SYMBOL: (session_date, anchor_utc)}`` of the last full ``/splits``
        check of each given symbol (see :meth:`corporate_action_full_checks`)."""
        return self.corporate_action_full_checks(symbols, "split")

    def mark_split_full_check(self, symbol: str, session_date: str, anchor: datetime) -> None:
        """Upsert the symbol's last full ``/splits`` check (see
        :meth:`mark_corporate_action_full_check`)."""
        self.mark_corporate_action_full_check(symbol, session_date, anchor, "split")

    def corporate_action_full_checks(self, symbols: Iterable[str],
                                     action_type: str) -> Dict[str, Tuple[str, datetime]]:
        """``{SYMBOL: (session_date, anchor_utc)}`` of the last full per-symbol
        check (``"split"`` -> ``/splits``, ``"dividend"`` -> ``/dividends``) of
        each given symbol (symbols never fully checked are absent). A read-only
        store, a ledger without the table or any read error gives ``{}``, which
        makes every caller take the full per-symbol path."""
        syms = sorted({str(s).upper().strip() for s in symbols if s})
        if not syms or self._readonly or not self._has_table(PaperCorporateActionFullCheck.__tablename__):
            return {}
        try:
            out: Dict[str, Tuple[str, datetime]] = {}
            with session_scope(self.Session) as session:
                for i in range(0, len(syms), 500):
                    for row in (session.query(PaperCorporateActionFullCheck)
                                .filter(PaperCorporateActionFullCheck.action_type == action_type,
                                        PaperCorporateActionFullCheck.symbol.in_(syms[i:i + 500]))
                                .all()):
                        out[str(row.symbol).upper()] = (str(row.session_date), row.anchor_utc)
            return out
        except Exception as exc:  # noqa: BLE001 -- fail closed to the full path
            logger.warning("paper store: full-check records unreadable (%s); full %s checks", exc, action_type)
            return {}

    def mark_corporate_action_full_check(self, symbol: str, session_date: str, anchor: datetime,
                                         action_type: str) -> None:
        """Upsert the symbol's last full check of ``action_type`` (see
        :meth:`corporate_action_full_checks`). Refused in read-only mode."""
        if self._readonly:
            raise RuntimeError("Cannot write corporate-action full checks in readonly mode.")
        sym = str(symbol).upper().strip()
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        with session_scope(self.Session) as session:
            row = session.get(PaperCorporateActionFullCheck, (sym, action_type))
            if row is None:
                session.add(PaperCorporateActionFullCheck(
                    symbol=sym, action_type=action_type, session_date=str(session_date)[:10],
                    anchor_utc=anchor, checked_at=now))
            else:
                row.session_date = str(session_date)[:10]
                row.anchor_utc = anchor
                row.checked_at = now

    def corporate_action_applied(self, symbol: str, ex_date: str, action_type: str) -> bool:
        if not self._has_table("paper_corporate_actions"):
            return False
        with session_scope(self.Session) as session:
            return session.get(
                PaperCorporateAction, (symbol.upper().strip(), str(ex_date)[:10], action_type)
            ) is not None

    def split_ex_dates(self, symbols: Iterable[str]) -> Dict[str, List[str]]:
        """``{SYMBOL: [ex_date, ...]}`` of every split this ledger recorded for
        the given symbols (ascending; symbols with none are absent). Read-only;
        a ledger with no ``paper_corporate_actions`` table has none. Raises on
        a database error (the caller fails closed). Batch review 16 br013: the
        lab marks use it to tell a split the ledger knows from one it never
        applied."""
        syms = sorted({str(s).upper().strip() for s in symbols if s})
        if not syms or not self._has_table("paper_corporate_actions"):
            return {}
        with session_scope(self.Session) as session:
            rows = (
                session.query(PaperCorporateAction.symbol, PaperCorporateAction.ex_date)
                .filter(PaperCorporateAction.action_type == "split",
                        PaperCorporateAction.symbol.in_(syms))
                .all()
            )
        out: Dict[str, List[str]] = {}
        for sym, ex in rows:
            out.setdefault(str(sym).upper(), []).append(str(ex)[:10])
        return {k: sorted(v) for k, v in out.items()}

    # How far back a fully closed position is still checked for a late-listed
    # split or a missed dividend (its closes are corrected / its dividend
    # booked). A design bound, not market data.
    CA_CLOSED_LOOKBACK_DAYS = 45

    def _ca_events_after(self, session, sym: str, sid: str, since: datetime,
                         *, need_price: bool) -> Optional[List[Tuple[datetime, int, str, float, float]]]:
        """``[(ts, order, kind, a, px)]`` oldest first for one (symbol,
        strategy) at/after ``since``: FILLED orders (``kind="fill"``, ``a`` =
        signed qty, ``px`` = fill price) and splits already applied to it
        (``kind="split"``, ``a`` = ratio). A fill stamped at a split's start
        is after it (``order``). None when ``need_price`` and a fill has no
        usable qty/price (the basis cannot be rebuilt from it)."""
        rows = (
            session.query(PaperOrder.timestamp, PaperOrder.side, PaperOrder.filled_qty,
                          PaperOrder.filled_avg_price)
            .filter(PaperOrder.symbol == sym, PaperOrder.strategy_id == sid,
                    func.lower(PaperOrder.status).in_(tuple(_TERMINAL_FILL_STATUSES)),
                    PaperOrder.timestamp >= since)
            .all()
        )
        events: List[Tuple[datetime, int, str, float, float]] = []
        for ts, side, q, px in rows:
            qf, pf = _positive_finite(q), _positive_finite(px)
            if qf is None or (need_price and pf is None):
                if qf is None and not need_price:
                    continue  # a zero-qty FILLED row moves nothing
                return None
            sign = 1.0 if str(side or "").lower().strip() == "buy" else -1.0
            events.append((ts, 1, "fill", sign * qf, pf or 0.0))
        for sx, r in (
            session.query(PaperCorporateAction.ex_date, PaperCorporateAction.ratio)
            .join(PaperCorporateActionEffect,
                  (PaperCorporateActionEffect.symbol == PaperCorporateAction.symbol)
                  & (PaperCorporateActionEffect.ex_date == PaperCorporateAction.ex_date)
                  & (PaperCorporateActionEffect.action_type == PaperCorporateAction.action_type))
            .filter(PaperCorporateAction.symbol == sym,
                    PaperCorporateAction.action_type == CORPORATE_ACTION_SPLIT,
                    PaperCorporateActionEffect.strategy_id == sid,
                    PaperCorporateActionEffect.status == CA_EFFECT_APPLIED)
            .all()
        ):
            s_start, rf = self.ex_date_start_utc(sx), _positive_finite(r)
            if s_start > since and rf is not None:
                events.append((s_start, 0, "split", rf, 0.0))
        events.sort(key=lambda e: (e[0], e[1]))
        return events

    def _ca_candidates(self, session, sym: str, ex_start: datetime) -> Dict[str, Optional["PaperPosition"]]:
        """Every strategy that could have held ``sym`` at the close before
        ``ex_start``: open positions (``{sid: position}``) and strategies with
        FILLED orders on it since (``{sid: None}`` when no longer open)."""
        out: Dict[str, Optional[PaperPosition]] = {
            p.strategy_id: p for p in session.query(PaperPosition)
            .filter(PaperPosition.symbol == sym, PaperPosition.qty != 0).with_for_update().all()
        }
        for (sid,) in (
            session.query(PaperOrder.strategy_id)
            .filter(PaperOrder.symbol == sym, func.lower(PaperOrder.status).in_(tuple(_TERMINAL_FILL_STATUSES)),
                    PaperOrder.timestamp >= ex_start, PaperOrder.strategy_id.isnot(None))
            .distinct().all()
        ):
            out.setdefault(str(sid), None)
        return out

    def _held_at_prior_close(self, session, sym: str, sid: str, pos: Optional["PaperPosition"],
                             ex_start: datetime) -> Tuple[Optional[float], str]:
        """``(qty held at the close before ex_start, how)`` from the order
        history: today's qty (0 when closed) walked back through every later
        FILLED order and applied split. ``qty`` is None with ``how`` =
        ``opened_after`` / ``not_held`` (nothing to do), or ``entry_ts_unknown``
        (an open position with no ``entry_ts`` and no order at all: nothing
        shows when it was opened, so it is never guessed).

        An open position whose ``entry_ts`` is on/after the ex-date is still
        walked back when it has fills since: the strategy may have held the
        symbol at the prior close, closed it after the ex-date and re-opened
        it before this event was processed (``how`` =
        ``reopened_after_ex_date``). Only today's ``entry_ts`` is new; the
        order history still shows the prior-close holding."""
        reopened = pos is not None and pos.entry_ts is not None and pos.entry_ts >= ex_start
        if pos is not None and pos.entry_ts is None:
            any_order = (
                session.query(PaperOrder.client_order_id)
                .filter(PaperOrder.symbol == sym, PaperOrder.strategy_id == sid,
                        func.lower(PaperOrder.status).in_(tuple(_TERMINAL_FILL_STATUSES)))
                .first()
            )
            if any_order is None:
                return None, "entry_ts_unknown"
        events = self._ca_events_after(session, sym, sid, ex_start, need_price=False) or []
        if reopened and not any(k == "fill" for _t, _o, k, _a, _p in events):
            return None, "opened_after"   # no fills to walk back: opened after, nothing else known
        q = float(pos.qty) if pos is not None else 0.0
        for _ts, _o, kind, a, _px in reversed(events):
            q = q / a if kind == "split" else q - a
        if not math.isfinite(q) or abs(q) < _QTY_EPSILON:
            return None, "opened_after" if reopened else "not_held"
        if reopened:
            return q, "reopened_after_ex_date"
        how = "held" if (pos is not None and pos.entry_ts is not None) else "held_per_order_history"
        return q, how

    def _old_basis_closes(self, session, sym: str, sid: str, ex_start: datetime) -> List["PaperClosedTrade"]:
        """Closed trades of this strategy entered before the ex-date and
        exited at/after it, oldest exit first: booked before this split was
        applied, so on the old share basis."""
        return (
            session.query(PaperClosedTrade)
            .filter(PaperClosedTrade.symbol == sym, PaperClosedTrade.strategy_id == sid,
                    PaperClosedTrade.exit_ts >= ex_start,
                    (PaperClosedTrade.entry_ts < ex_start) | PaperClosedTrade.entry_ts.is_(None))
            .order_by(PaperClosedTrade.exit_ts, PaperClosedTrade.trade_id)
            .all()
        )

    def _replay_split(self, session, sym: str, sid: str, pos: Optional["PaperPosition"],
                      ex_start: datetime, ratio: float, q_prev: float) -> Optional[Dict[str, Any]]:
        """Rebuild a position that traded after a split it was not adjusted
        for. Average-cost bookkeeping: an add moves cost ``C = qty x avg`` by
        ``qty x price``; a reduction scales ``C`` by ``qty_after/qty_before``
        and leaves avg alone.

        The basis at the prior close comes from walking today's position back
        (open, unbroken) or, for one that has since closed, from the first
        post-ex close's recorded entry price. The split is applied there
        (``qty x ratio``, ``C`` unchanged) and the fills replayed forward,
        giving each post-ex close its new-basis entry price. Returns
        ``{"final": (qty, avg) | None, "reductions": [{qty, entry, booked}],
        "ended": bool}`` (``final`` None and ``ended`` True when that holding
        was closed out after the ex-date; then ``fills_after_end`` counts the
        fills the ledger booked after that point), or None when it cannot be
        rebuilt exactly."""
        events = self._ca_events_after(session, sym, sid, ex_start, need_price=True)
        if events is None:
            return None
        c_prev: Optional[float] = None
        if pos is not None:                       # walk today's (qty, cost) back
            q, c = float(pos.qty), float(pos.qty) * float(pos.avg_entry_price)
            for _ts, _o, kind, a, px in reversed(events):
                if kind == "split":
                    q /= a
                    continue
                q_before = q - a
                if abs(q_before) < _QTY_EPSILON or abs(q) < _QTY_EPSILON or (q_before > 0) != (q > 0):
                    c = None                      # a different holding: the walk broke
                    break
                c = c - a * px if (a > 0) == (q_before > 0) else c * q_before / q
                q = q_before
            if c is not None and abs(q - q_prev) < max(_QTY_EPSILON, 1e-9 * abs(q_prev)):
                c_prev = c
        if c_prev is None:                        # from the first old-basis close
            closes = self._old_basis_closes(session, sym, sid, ex_start)
            if not closes:
                return None
            e_first = _positive_finite(closes[0].entry_price)
            if e_first is None:
                return None
            q, k = q_prev, 0.0
            for _ts, _o, kind, a, px in events:
                if kind == "split":
                    return None                   # a later split before the first close: give up
                if (a > 0) == (q > 0):
                    k += a * px
                    q += a
                    continue
                c_prev = (e_first * q - k)       # cost of the prior-close shares, on the old basis
                break
            if c_prev is None or not math.isfinite(c_prev):
                return None
        q, c = q_prev * ratio, c_prev
        # One entry per post-ex reduction: ``qty`` really closed, its
        # new-basis ``entry`` (average cost at that point) and the ``booked``
        # qty the ledger sold/covered. ``booked > qty`` only when the ledger
        # closed more shares than really existed (a missed reverse split:
        # it sold the 100 it thought it had of a 1-for-10).
        reductions: List[Dict[str, float]] = []
        ended = False
        after_end = 0
        # The real quantity after each event (batch review #8): the order rows
        # keep the ledger's booked qty, phantom shares included, so a later
        # reader (the dividend rebase) needs this path, not the orders.
        path: List[Tuple[datetime, float]] = []
        unknown_from: Optional[datetime] = None
        for i_ev, (_ts, _o, kind, a, px) in enumerate(events):
            if kind == "split":
                q *= a
                path.append((_ts, q))
                continue
            if (a > 0) == (q > 0):
                c += a * px
                q += a
                path.append((_ts, q))
                continue
            avg_now = c / q
            if not (math.isfinite(avg_now) and avg_now > 0):
                return None
            closed = min(abs(a), abs(q))
            reductions.append({"qty": closed, "entry": avg_now, "booked": abs(a)})
            if abs(a) >= abs(q) - _QTY_EPSILON:   # flat or oversold: this holding ended
                ended = True
                # Fills the ledger booked after the real holding ended: the
                # caller needs to know whether today's position is entirely
                # phantom shares (none) or mixes in later trades.
                after_end = sum(1 for e in events[i_ev + 1:] if e[2] == "fill")
                path.append((_ts, 0.0))
                later = [e[0] for e in events[i_ev + 1:] if e[2] == "fill"]
                unknown_from = later[0] if later else None
                break
            c *= (q + a) / q
            q += a
            path.append((_ts, q))
        q_path = {"start": (ex_start, q_prev * ratio), "after": path, "unknown_from": unknown_from}
        if ended:
            return {"final": None, "reductions": reductions, "ended": True, "fills_after_end": after_end,
                    "qty_path": q_path}
        # Still held after replaying every fill. With ``pos`` None the ledger
        # closed it on the old share count (e.g. it sold the 100 shares it
        # thought it had of a 4-for-1): the other split shares are still owned.
        avg = c / q
        if not (math.isfinite(q) and math.isfinite(avg) and avg > 0 and abs(q) >= _QTY_EPSILON):
            return None
        if pos is not None and (q > 0) != (float(pos.qty) > 0):
            return None
        return {"final": (q, avg), "reductions": reductions, "ended": False, "qty_path": q_path}

    @staticmethod
    def _held_from_qty_path(qty_path: Mapping[str, Any], ex_start: datetime) -> Tuple[Optional[float], bool]:
        """``(real qty held at the close before ex_start, known)`` from a
        replay's ``qty_path``. Unknown once the ledger booked fills after the
        real holding ended (those mix phantom and real shares)."""
        unknown_from = qty_path.get("unknown_from")
        if unknown_from is not None and unknown_from < ex_start:
            return None, False
        start_ts, q = qty_path["start"]
        if ex_start <= start_ts:
            return None, True
        for ts, q_after in qty_path.get("after") or []:
            if ts < ex_start:
                q = q_after
        return (q if abs(q) >= _QTY_EPSILON else 0.0), True

    def _post_ex_closes(self, session, sym: str, sid: str, ex_start: datetime) -> List["PaperClosedTrade"]:
        """Every close of this strategy's ``sym`` exited at/after the ex-date
        start, oldest exit first: the old-basis closes AND the closes of a
        holding re-opened after the ex-date, which the replay sees as one
        continuous holding (batch review #4, item 1)."""
        return (
            session.query(PaperClosedTrade)
            .filter(PaperClosedTrade.symbol == sym, PaperClosedTrade.strategy_id == sid,
                    PaperClosedTrade.exit_ts >= ex_start)
            .order_by(PaperClosedTrade.exit_ts, PaperClosedTrade.trade_id)
            .all()
        )

    @staticmethod
    def _holding_closes(all_closes: List["PaperClosedTrade"], n_reductions: int,
                        ended: bool) -> Tuple[List["PaperClosedTrade"], int]:
        """The post-ex closes (``_post_ex_closes``) that belong to the holding
        the replay rebuilt, and how many of them came AFTER it really ended.

        Not ``ended``: the replay saw one continuous holding through every
        fill, so every post-ex close is one of its reductions. ``ended``: the
        first ``n_reductions`` closes, plus every later close the ledger still
        booked against the same position (same ``entry_ts`` and side as the
        close that ended it: the ledger resets ``entry_ts`` only when it
        re-opens from flat). Such a trailing close sold (or covered) shares
        that no longer existed: a missed reverse split's oversell spread over
        several closes (batch review #6, item 2). A holding re-opened after it
        ended has a new ``entry_ts`` and is left out (item 3)."""
        if not ended or n_reductions <= 0:
            return list(all_closes), 0
        head = list(all_closes[:n_reductions])
        if len(head) < n_reductions:
            return head, 0
        last = head[-1]
        trailing = [t for t in all_closes[n_reductions:]
                    if t.entry_ts == last.entry_ts and str(t.side or "").lower() == str(last.side or "").lower()]
        return head + trailing, len(trailing)

    def _correct_old_basis_closes(self, session, sym: str, sid: str, ex_start: datetime,
                                  reductions: List[Dict[str, float]],
                                  ended: bool = False,
                                  ending_extra_cost: float = 0.0) -> Optional[List[Dict[str, Any]]]:
        """Re-book each post-ex close of this holding as the replay saw it.
        The closes (``_post_ex_closes``) are matched to the replay's
        reductions in time order; a count or booked-quantity mismatch corrects
        nothing (None). Closes after the last reduction of a new holding
        opened after this one ended are left alone; a close the ledger still
        booked against this position after it really ended (an oversell
        spread over several closes) also corrects nothing (None), so the
        caller marks the holding unverified (``_holding_closes``).

        Per close: ``entry_price`` = the new-basis average cost, ``qty`` = the
        qty really closed, ``realized_pnl`` re-derived with the booked costs
        unchanged, ``realized_pnl_pct``. When the ledger closed more shares
        than really existed (a missed reverse split), the excess proceeds are
        taken back out of cash (a sale) or refunded (a short cover), and the
        effect notes it (``oversold_shares_removed``). The exit fee charged on
        the phantom shares is refunded pro rata (``commission x excess /
        booked``, operator decision 2026-11-26): ``commission``, cash and the
        P&L end as if only the true shares had traded, and the entry records
        ``old_commission`` / ``new_commission`` / ``fee_refund`` (the split
        event's ``detail_json``; effect note ``oversold_fees_refunded``). A
        fee that was not recorded (non-finite or negative) is never guessed:
        no refund, ``fee_refund_unrecorded`` True, logged. Each close is tagged
        ``partial_close`` unless it is the one that ended the holding, and
        carries the holding's original ``entry_ts``, so the holding counts as
        ONE round trip (freeze count, probe gate, Kelly; item 3).

        A close already bridged into ``transactions_store`` (the Kelly
        sample) has that row corrected too, in the same transaction (operator
        decision 2026-11-26): ``kelly_row_corrected`` = its trade id. If that
        correction is refused or fails, the paper correction stands and the
        row is reported as ``kelly_row_correction_failed`` (flagged for
        review, never silent).

        ``ending_extra_cost`` is charged to the close that ended the holding
        (its P&L, and its Kelly row): the entry fees still held on a phantom
        remainder the caller removes (batch review #7). They were paid in
        cash on real shares, all of which that close sold."""
        all_closes = self._post_ex_closes(session, sym, sid, ex_start)
        closes = all_closes[:len(reductions)]
        if len(closes) != len(reductions):
            return None
        if self._holding_closes(all_closes, len(reductions), ended)[1]:
            # The ledger booked closes against this position after it really
            # ended (an oversell spread over several closes): those cannot be
            # re-booked from the replay, so nothing is corrected and the
            # holding's closes go to the unverified path (batch review #6).
            return None
        for t, r in zip(closes, reductions):
            if abs(float(t.qty) - r["booked"]) > max(1e-6, 1e-6 * r["booked"]):
                return None
        orig_entry_ts = closes[0].entry_ts if closes else None
        has_partial = self._has_partial_close_column(session)
        acc = None
        out: List[Dict[str, Any]] = []
        for i, (t, r) in enumerate(zip(closes, reductions)):
            old_entry, old_pnl = float(t.entry_price), float(t.realized_pnl)
            booked, qty, new_entry = float(t.qty), float(r["qty"]), float(r["entry"])
            exit_px = float(t.exit_price)
            is_long = str(t.side or "").lower() == "buy"
            # Costs as booked: realized = gross - costs (gross side-aware).
            gross_old = (exit_px - old_entry) * booked if is_long else (old_entry - exit_px) * booked
            costs = gross_old - old_pnl
            is_ending = ended and i == len(reductions) - 1
            extra_cost = float(ending_extra_cost) if is_ending else 0.0
            costs += extra_cost
            gross_new = (exit_px - new_entry) * qty if is_long else (new_entry - exit_px) * qty
            excess = booked - qty
            cash_adj = 0.0
            # Exit fee on the phantom shares (operator decision 2026-11-26):
            # refunded pro rata, ``commission x excess / booked``. The close's
            # ``commission`` is the exit fee charged to cash for the booked qty
            # (apply_fill prorates the order's fee by the closed qty). Entry
            # fees in ``costs`` were paid on real shares and stay charged.
            old_comm = _finite_float(t.commission)
            fee_refund = 0.0
            fee_refund_unrecorded = False
            if excess > _QTY_EPSILON:
                if acc is None:
                    acc = self._lock_account(session)
                if old_comm is None or old_comm < 0.0:
                    # Never a guessed fee (CONSTRAINT #4): nothing recorded, nothing refunded.
                    fee_refund_unrecorded = True
                    logger.warning(
                        "Paper split %s: close %s has no usable recorded exit fee (%r); no fee "
                        "refund for its %.6g phantom shares.", sym, t.trade_id, t.commission, excess)
                elif booked > _QTY_EPSILON:
                    fee_refund = old_comm * excess / booked
                    t.commission = old_comm - fee_refund
                # A sale's excess proceeds come back out of cash, a cover's
                # excess cost goes back in; the phantom fee is refunded either way.
                cash_adj = (-excess if is_long else excess) * exit_px + fee_refund
                if acc is not None:
                    acc.cash_balance = float(acc.cash_balance) + cash_adj
                t.qty = qty
                logger.error(
                    "Paper split %s: close %s sold %.6g shares where only %.6g existed (missed "
                    "reverse split); re-booked at %.6g, phantom exit fee %.2f refunded, cash %+.2f.",
                    sym, t.trade_id, booked, qty, qty, fee_refund, cash_adj)
            new_pnl = gross_new - (costs - fee_refund)
            t.entry_price = new_entry
            t.realized_pnl = new_pnl
            notional = abs(new_entry) * qty
            t.realized_pnl_pct = t.realized_pnl / notional if notional >= 1e-12 else None
            partial = not is_ending
            if has_partial:
                t.partial_close = partial
            new_entry_ts = None
            if orig_entry_ts is not None and t.entry_ts is not None and t.entry_ts != orig_entry_ts:
                new_entry_ts = orig_entry_ts
                t.entry_ts = orig_entry_ts
            kelly_ok, kelly_failed, kelly_error = None, None, None
            if t.bridge_status == "bridged" and t.bridged_trade_id is not None:
                net_exit = (new_entry + new_pnl / qty) if is_long else (new_entry - new_pnl / qty)
                kelly_ok, kelly_error = self._correct_bridged_kelly_row(
                    session, t, sym, ex_start, old_entry, new_entry, booked,
                    new_shares=qty, new_exit=net_exit, new_entry_ts=new_entry_ts, partial=partial)
                if kelly_ok is None:
                    kelly_failed = t.bridged_trade_id
            out.append({"trade_id": t.trade_id, "strategy_id": sid, "old_entry": old_entry,
                        "new_entry": new_entry, "old_realized_pnl": old_pnl,
                        "new_realized_pnl": t.realized_pnl, "old_qty": booked, "new_qty": qty,
                        "cash_adjustment": cash_adj, "old_commission": old_comm,
                        "new_commission": _finite_float(t.commission), "fee_refund": fee_refund,
                        "fee_refund_unrecorded": fee_refund_unrecorded, "partial_close": partial,
                        "phantom_entry_fees_charged": extra_cost,
                        "kelly_row_corrected": kelly_ok,
                        "kelly_row_correction_failed": kelly_failed,
                        "kelly_row_correction_error": kelly_error})
        return out

    def _mark_unverified_closes(self, session, sym: str, ex: str, sid: str, ex_start: datetime,
                                reductions: List[Dict[str, float]], now: datetime,
                                ended: bool = False) -> int:
        """Mark every close of an unmatched holding (``_holding_closes``: not
        those of a holding re-opened after it ended) as UNVERIFIED
        (``PaperTradeExclusion``), in the split's own transaction (operator
        decision 2026-11-26): the replay could not tie them to the order
        history, so their booked qty and P&L (old share basis; possibly a
        missed reverse split's phantom shares) are not evidence. The freeze
        count, the probe gate and Kelly leave them out, with the reason, until
        ``resolve_unverified_close``. An already-marked close keeps its row.
        Returns the number of closes newly marked."""
        holding, trailing = self._holding_closes(
            self._post_ex_closes(session, sym, sid, ex_start), len(reductions), ended)
        oversell = trailing > 0 or any(r["booked"] > r["qty"] + _QTY_EPSILON for r in reductions)
        kind = ("the replay shows an oversell (more shares sold than held: a missed reverse split)"
                if oversell else "the close stays on the pre-split share basis")
        reason = (f"unverified close: late split {sym} ex {ex} could not be matched to the order "
                  f"history; {kind}. Excluded from the track record and Kelly until resolved "
                  "(PaperAccountStore.resolve_unverified_close).")
        marked = 0
        for t in holding:
            if session.get(PaperTradeExclusion, int(t.trade_id)) is not None:
                continue
            session.add(PaperTradeExclusion(
                trade_id=int(t.trade_id), symbol=sym, strategy_id=sid, side=t.side,
                entry_ts=t.entry_ts, reason=reason, source=UNVERIFIED_SOURCE_SPLIT_UNMATCHED,
                created_at=now))
            marked += 1
        session.flush()
        return marked

    def unverified_closes(self, *, include_resolved: bool = False) -> List[Dict[str, Any]]:
        """The unverified-close markers (``PaperTradeExclusion``), oldest
        first; resolved ones too with ``include_resolved``. Empty when the
        table does not exist yet. Raises on a read error."""
        if not self._has_table(PaperTradeExclusion.__tablename__):
            return []
        with session_scope(self.Session) as session:
            q = session.query(PaperTradeExclusion)
            if not include_resolved:
                q = q.filter(PaperTradeExclusion.resolved_at.is_(None))
            return [{"trade_id": m.trade_id, "symbol": m.symbol, "strategy_id": m.strategy_id,
                     "side": m.side, "entry_ts": m.entry_ts, "reason": m.reason, "source": m.source,
                     "created_at": m.created_at, "resolved_at": m.resolved_at,
                     "resolution": m.resolution}
                    for m in q.order_by(PaperTradeExclusion.created_at, PaperTradeExclusion.trade_id)]

    def resolve_unverified_close(self, trade_id: int, resolution: str) -> bool:
        """Resolve one unverified-close marker (operator): the close counts
        again in the track record and Kelly from the next read. ``resolution``
        (required) says how it was verified or fixed; the marker row is kept.
        Returns False when no unresolved marker exists for ``trade_id``."""
        if self._readonly:
            raise RuntimeError("Cannot resolve an unverified close in readonly mode.")
        text_ = str(resolution or "").strip()
        if not text_:
            raise ValueError("a resolution needs a reason")
        with session_scope(self.Session) as session:
            m = session.get(PaperTradeExclusion, int(trade_id))
            if m is None or m.resolved_at is not None:
                return False
            m.resolved_at = datetime.now(timezone.utc).replace(tzinfo=None)
            m.resolution = text_
        logger.warning("Paper close %s: unverified marker resolved (%s); it counts again.",
                       trade_id, text_)
        return True

    def _correct_bridged_kelly_row(self, session, t: "PaperClosedTrade", sym: str, ex_start: datetime,
                                   old_entry: float, new_entry: float, qty: float,
                                   **changes: Any) -> Tuple[Optional[int], Optional[str]]:
        """Correct the ``transactions_store`` row a re-booked paper close was
        bridged into (``(trade_id, None)``), inside a SAVEPOINT so a refusal
        or DB error undoes only this write and leaves the paper correction
        and the outer transaction intact (``(None, error)``, logged).
        ``changes``: ``new_shares`` / ``new_exit`` / ``new_entry_ts`` /
        ``partial`` (``TransactionsStore.correct_split_rebooked_entry``)."""
        tid = int(t.bridged_trade_id)
        if self._transactions_store is None:
            err = "transactions_store bridge unavailable"
        else:
            try:
                with session.begin_nested():
                    self._transactions_store.correct_split_rebooked_entry(
                        tid, symbol=sym, shares=qty, expected_old_entry=old_entry,
                        new_entry=new_entry,
                        reason=(f"late stock split {sym} ex {ex_start.date().isoformat()}: paper close "
                                f"{t.trade_id} re-booked on the new share basis"),
                        session=session, **changes)
                return tid, None
            except Exception as exc:  # noqa: BLE001 -- flagged below, never silent
                err = f"{type(exc).__name__}: {exc}"[:200]
        logger.error(
            "Paper split %s: paper close %s was re-booked but its Kelly ledger row %s "
            "(transactions_store) was NOT corrected: %s. Operator review "
            "(docs/known_issues/paper_corporate_actions_2026_11.md).", sym, t.trade_id, tid, err)
        return None, err

    def _rebase_dividends_for_split(self, session, sym: str, ex: str, sid: str,
                                    pos: Optional["PaperPosition"], now: datetime,
                                    qty_path: Optional[Mapping[str, Any]] = None) -> List[Dict[str, Any]]:
        """Re-derive this strategy's entitlement to every dividend of ``sym``
        with an ex-date AFTER this split's, now that the split is applied
        (batch review #4, item 2). A dividend booked while the split was still
        unlisted used the pre-split share count (100 sh x a post-split $0.25
        = $25 where the holder was owed 400 x $0.25 = $100), or found nothing
        held at all after a stop sold the ledger's shares.

        The held qty is walked back again from the corrected position
        (``_held_at_prior_close``). An accrued effect gets the new qty and
        amount; a paid one also moves the difference in cash; a missing one
        is added as accrued (paid by ``pay_due_dividends``). Each change is
        recorded in the effect's reason (``rebased_for_split_<ex>``). A
        dividend on the split's own ex-date is ambiguous (which share basis
        FMP's per-share amount uses) and left as booked.

        ``qty_path`` (the replay's real quantity path) replaces the order
        walk-back when the replay saw an oversell (batch review #8): the
        order rows still hold the phantom shares, so the walk-back would
        entitle them to the dividend. Where the path cannot know the qty
        (fills booked after the real holding ended), an accrued effect is
        set to skipped for the operator and nothing is paid on a guess."""
        events = (
            session.query(PaperCorporateAction)
            .filter(PaperCorporateAction.symbol == sym,
                    PaperCorporateAction.action_type == CORPORATE_ACTION_DIVIDEND,
                    PaperCorporateAction.ex_date > ex)
            .order_by(PaperCorporateAction.ex_date)
            .all()
        )
        changed: List[Dict[str, Any]] = []
        acc = None
        live = pos if (pos is not None and abs(float(pos.qty or 0.0)) >= _QTY_EPSILON) else None
        for ev in events:
            dps = _positive_finite(ev.amount_per_share)
            if dps is None:
                continue
            ev_start = self.ex_date_start_utc(ev.ex_date)
            if qty_path is not None:
                held, known = self._held_from_qty_path(qty_path, ev_start)
                if not known:
                    unk = (
                        session.query(PaperCorporateActionEffect)
                        .filter(PaperCorporateActionEffect.symbol == sym,
                                PaperCorporateActionEffect.ex_date == ev.ex_date,
                                PaperCorporateActionEffect.action_type == CORPORATE_ACTION_DIVIDEND,
                                PaperCorporateActionEffect.strategy_id == sid)
                        .with_for_update()
                        .first()
                    )
                    reason = f"dividend_qty_unknown_after_split_{ex}_oversell"
                    if unk is not None and unk.status == CA_EFFECT_ACCRUED:
                        unk.status = CA_EFFECT_SKIPPED
                        unk.reason = (((unk.reason + ";") if unk.reason else "") + reason)[-200:]
                    elif unk is not None:
                        unk.reason = (((unk.reason + ";") if unk.reason else "") + reason)[-200:]
                    changed.append({"ex_date": ev.ex_date, "old_qty": float(unk.eligible_qty or 0.0)
                                    if unk is not None else 0.0, "new_qty": None, "amount": None,
                                    "cash_adjustment": 0.0, "unknown": True})
                    logger.error(
                        "Paper split %s %s: the real qty of %s at dividend ex %s cannot be known "
                        "(fills after the oversold holding ended); dividend left for operator review.",
                        sym, ex, sid, ev.ex_date)
                    continue
            else:
                held, _how = self._held_at_prior_close(session, sym, sid, live, ev_start)
            new_q = float(held or 0.0)
            eff = (
                session.query(PaperCorporateActionEffect)
                .filter(PaperCorporateActionEffect.symbol == sym,
                        PaperCorporateActionEffect.ex_date == ev.ex_date,
                        PaperCorporateActionEffect.action_type == CORPORATE_ACTION_DIVIDEND,
                        PaperCorporateActionEffect.strategy_id == sid)
                .with_for_update()
                .first()
            )
            if eff is not None and eff.status not in (CA_EFFECT_ACCRUED, CA_EFFECT_PAID):
                continue  # skipped (operator review) stays as it is
            old_q = float(eff.eligible_qty or 0.0) if eff is not None else 0.0
            if abs(new_q - old_q) < max(_QTY_EPSILON, 1e-9 * abs(new_q)):
                continue
            new_amt = new_q * dps
            tag = f"rebased_for_split_{ex}:{old_q:.6g}->{new_q:.6g}"
            cash_adj = 0.0
            if eff is None:
                session.add(PaperCorporateActionEffect(
                    symbol=sym, ex_date=ev.ex_date, action_type=CORPORATE_ACTION_DIVIDEND, strategy_id=sid,
                    pilot_id=getattr(pos, "pilot_id", None), experiment_arm=getattr(pos, "experiment_arm", None),
                    status=CA_EFFECT_ACCRUED, eligible_qty=new_q, amount=new_amt, pay_date=ev.pay_date,
                    qty_before=float(pos.qty) if pos is not None else 0.0,
                    avg_before=float(pos.avg_entry_price) if pos is not None else None,
                    reason=tag[:200], created_at=now))
            else:
                old_amt = float(eff.amount or 0.0)
                if eff.status == CA_EFFECT_PAID:
                    if acc is None:
                        acc = self._lock_account(session)
                    cash_adj = new_amt - old_amt
                    if acc is not None:
                        acc.cash_balance = float(acc.cash_balance) + cash_adj
                    tag += f";cash_adjusted={cash_adj:+.2f}"
                eff.eligible_qty, eff.amount = new_q, new_amt
                eff.reason = ((eff.reason + ";") if eff.reason else "") + tag
                eff.reason = eff.reason[-200:]
            changed.append({"ex_date": ev.ex_date, "old_qty": old_q, "new_qty": new_q,
                            "amount": new_amt, "cash_adjustment": cash_adj})
            logger.warning("Paper split %s %s: dividend ex %s of %s rebased %.6g -> %.6g sh (cash %+.2f).",
                           sym, ex, ev.ex_date, sid, old_q, new_q, cash_adj)
        return changed

    @staticmethod
    def _adjust_entry_snapshot_for_split(session, snapshot_id: Optional[str], ratio: float,
                                         symbol: str, ex_date: str) -> bool:
        """Put a split-adjusted position's entry snapshot on the new share
        basis: ``entry_price / r``, ``qty * r`` and the per-share ATR the ATR
        stops read (``atr_at_entry / r``). The originals are kept under
        ``key_indicators.corporate_actions`` so the decision record stays
        recoverable. Returns True when a snapshot was changed."""
        if not snapshot_id:
            return False
        snap = session.query(PaperEntrySnapshot).filter_by(snapshot_id=snapshot_id).first()
        if snap is None:
            return False
        note: Dict[str, Any] = {"action": CORPORATE_ACTION_SPLIT, "ex_date": ex_date, "ratio": ratio,
                                "entry_price_before": snap.entry_price, "qty_before": snap.qty}
        try:
            snap.entry_price = float(snap.entry_price) / ratio
            snap.qty = float(snap.qty) * ratio
        except (TypeError, ValueError):
            return False
        indicators: Optional[Dict[str, Any]] = None
        if snap.key_indicators_json:
            try:
                parsed = json.loads(snap.key_indicators_json)
                indicators = parsed if isinstance(parsed, dict) else None
            except (TypeError, ValueError):
                indicators = None
        if indicators is not None:
            from execution.paper_entry_rules import ENTRY_ATR_KEY

            atr = _positive_finite(indicators.get(ENTRY_ATR_KEY))
            if atr is not None:
                note["atr_at_entry_before"] = atr
                indicators[ENTRY_ATR_KEY] = atr / ratio
            indicators.setdefault("corporate_actions", []).append(note)
            snap.key_indicators_json = json.dumps(indicators, default=str)
        return True

    def _bind_ts(self, ts: datetime) -> Any:
        """A naive-UTC datetime bound for a raw ``text()`` comparison: SQLite
        stores SQLAlchemy ``DateTime`` as ``YYYY-MM-DD HH:MM:SS.ffffff`` text,
        so the bound value uses that exact format (string order = time order);
        other dialects take the datetime."""
        if self.engine.dialect.name == "sqlite":
            return ts.strftime("%Y-%m-%d %H:%M:%S.%f")
        return ts

    def _adjust_shadow_legs_for_split(self, session, symbol: str, ratio: float, ex_start: datetime) -> int:
        """Open ``rule_shadow_legs`` of ``symbol`` opened before the ex-date
        start move to the new share basis (anchor price, ATR / r, qty * r), in
        the caller's transaction. Their exits compare post-split rows to the
        anchor; left alone a 4:1 split reads as a -75% leg and trips its ATR
        stop. Returns legs changed (0 when the table is not in this DB)."""
        if not self._has_table("rule_shadow_legs"):
            return 0
        # S5 legs' high-water mark (rule_shadow_store's added column, D2 S5
        # PR 1) moves too when it was last raised before the ex-date: left
        # alone it reads every post-split price as far below the mark and
        # trips arm B's trailing stop. Only when the column exists (a table
        # the shadow store has not migrated yet has no mark to move).
        try:
            cols = {c["name"] for c in inspect(session.connection()).get_columns("rule_shadow_legs")}
        except Exception:  # noqa: BLE001 -- unknown columns: leave the mark alone
            cols = set()
        hw = (
            "high_water_price = CASE WHEN high_water_price IS NOT NULL "
            "AND (high_water_at IS NULL OR high_water_at < :ex) "
            "THEN high_water_price / :r ELSE high_water_price END, "
            if {"high_water_price", "high_water_at"} <= cols else ""
        )
        res = session.execute(
            text(
                "UPDATE rule_shadow_legs SET "  # nosec B608 -- fixed column names, values bound
                "source_entry_price = source_entry_price / :r, "
                "qty = CASE WHEN qty IS NULL THEN NULL ELSE qty * :r END, "
                "entry_atr = CASE WHEN entry_atr IS NULL THEN NULL ELSE entry_atr / :r END, "
                + hw +
                "last_price = CASE WHEN last_price IS NOT NULL AND last_seen_at < :ex "
                "THEN last_price / :r ELSE last_price END "
                "WHERE status = 'open' AND symbol = :s AND opened_at < :ex"
            ),
            {"r": float(ratio), "s": symbol, "ex": self._bind_ts(ex_start)},
        )
        return int(res.rowcount or 0)

    def _adjust_exit_state_for_split(self, session, symbol: str, ratio: float, ex_start: datetime,
                                     strategy_ids: Iterable[str]) -> int:
        """``paper_position_exit_state`` marks of ``symbol``'s entries made
        before the ex-date start, last raised before it, move to the new share
        basis (``high_water_price / r``), in the caller's transaction, as the
        position's ``avg_entry_price`` does. Left alone, a 4:1 split would
        read every post-split price as far below the mark and trip the
        trailing stop. Only ``strategy_ids`` (the strategies whose position
        this split actually adjusted, ``apply_split``'s ``applied``) move: a
        skipped position stays on its old basis, so its mark does too (batch
        review #12, F3). Returns rows changed (0 when the table is absent or
        no strategy was adjusted)."""
        sids = sorted({str(s) for s in strategy_ids})
        if not sids or not self._has_table(PaperPositionExitState.__tablename__):
            return 0
        from sqlalchemy import bindparam

        res = session.execute(
            text(
                "UPDATE paper_position_exit_state SET high_water_price = high_water_price / :r "
                "WHERE symbol = :s AND entry_ts < :ex AND high_water_price IS NOT NULL "
                "AND (high_water_at IS NULL OR high_water_at < :ex) AND strategy_id IN :sids"
            ).bindparams(bindparam("sids", expanding=True)),
            {"r": float(ratio), "s": symbol, "ex": self._bind_ts(ex_start), "sids": sids},
        )
        return int(res.rowcount or 0)

    def _apply_split_to_strategy(self, session, sym: str, ex: str, ex_start: datetime, ratio: float,
                                 sid: str, pos: Optional["PaperPosition"], now: datetime,
                                 out: Dict[str, Any], type_note: Optional[str] = None) -> None:
        """One strategy's share of ``apply_split`` (inside its transaction)."""
        latest = None if pos is not None else (
            session.query(PaperOrder.pilot_id, PaperOrder.experiment_arm)
            .filter(PaperOrder.symbol == sym, PaperOrder.strategy_id == sid)
            .order_by(PaperOrder.timestamp.desc()).first())
        base = dict(symbol=sym, ex_date=ex, action_type=CORPORATE_ACTION_SPLIT, strategy_id=sid,
                    pilot_id=pos.pilot_id if pos is not None else (latest[0] if latest else None),
                    experiment_arm=pos.experiment_arm if pos is not None else (latest[1] if latest else None),
                    created_at=now,
                    qty_before=float(pos.qty) if pos is not None else 0.0,
                    avg_before=float(pos.avg_entry_price) if pos is not None else None)

        def _skip(reason: str) -> None:
            session.add(PaperCorporateActionEffect(status=CA_EFFECT_SKIPPED, reason=reason, **base))
            out["skipped"].append({"strategy_id": sid, "reason": reason})
            logger.error(
                "Paper split %s %s (ratio %.6g) NOT applied to %s/%s: %s. Its qty/avg stay on the "
                "old share basis; operator review needed "
                "(docs/known_issues/paper_corporate_actions_2026_11.md).", sym, ex, ratio, sid, sym, reason)

        q_prev, how = self._held_at_prior_close(session, sym, sid, pos, ex_start)
        if q_prev is None:
            if how == "entry_ts_unknown":
                _skip(how)
            return  # opened after the ex-date, or not held at the prior close
        notes: List[str] = [] if how == "held" else [how]
        if type_note:
            notes.append(type_note)
        traded_since = any(k == "fill" for _t, _o, k, _a, _p in
                           (self._ca_events_after(session, sym, sid, ex_start, need_price=False) or []))
        corrected: List[Dict[str, Any]] = []
        div_qty_path: Optional[Mapping[str, Any]] = None
        if not traded_since:
            if pos is None:
                return
            pos.qty = float(pos.qty) * ratio
            pos.avg_entry_price = float(pos.avg_entry_price) / ratio
            final_open = True
        else:
            replay = self._replay_split(session, sym, sid, pos, ex_start, ratio, q_prev)
            if replay is None:
                _skip("fills_after_ex_date_unreconstructable")
                return
            notes.append("rebased_through_post_ex_fills")
            if any(r["booked"] > r["qty"] + _QTY_EPSILON for r in replay["reductions"]):
                # The ledger sold or covered shares that did not exist: its
                # order rows overstate the holding, so dividends after this
                # split are re-derived from the replay's real quantities.
                div_qty_path = replay.get("qty_path")
            # The real holding ended (a missed reverse split sold every real
            # share) but the ledger still holds shares: those do not exist,
            # and selling them later would book fabricated P&L that nothing
            # marks (batch review #7). A long remainder with no fills after
            # the end is all phantom: the closes are re-booked, its leftover
            # entry fees go to the ending close, and the position is removed.
            # Anything else (a short, or later fills mixed in) cannot be
            # separated, so nothing is re-booked and the closes go to the
            # unverified path; the position stays for the operator.
            phantom_qty = (float(pos.qty) if (replay.get("ended") and pos is not None
                                              and abs(float(pos.qty)) >= _QTY_EPSILON) else 0.0)
            phantom_clean = phantom_qty > 0.0 and not replay.get("fills_after_end")
            phantom_fees = 0.0
            if phantom_clean:
                phantom_fees = _finite_float(pos.entry_fees)
                phantom_fees = phantom_fees if phantom_fees is not None and phantom_fees > 0.0 else 0.0
            if phantom_qty and not phantom_clean:
                notes.append(f"ledger_holds_shares_after_holding_ended={phantom_qty:.6g}")
            if replay["reductions"]:
                fixed = None
                if not (phantom_qty and not phantom_clean):
                    fixed = self._correct_old_basis_closes(session, sym, sid, ex_start, replay["reductions"],
                                                           ended=bool(replay.get("ended")),
                                                           ending_extra_cost=phantom_fees)
                if fixed is None and phantom_clean:
                    # Re-booking failed: keep the position, mark the closes
                    # (same as a short or mixed remainder).
                    notes.append(f"ledger_holds_shares_after_holding_ended={phantom_qty:.6g}")
                    phantom_clean = False
                if fixed is None:
                    notes.append(f"closed_trades_unmatched={len(replay['reductions'])}")
                    ended = bool(replay.get("ended"))
                    trailing = self._holding_closes(
                        self._post_ex_closes(session, sym, sid, ex_start),
                        len(replay["reductions"]), ended)[1]
                    if trailing:
                        notes.append(f"closes_after_holding_ended={trailing}")
                    marked = self._mark_unverified_closes(session, sym, ex, sid, ex_start,
                                                          replay["reductions"], now, ended=ended)
                    notes.append(f"unverified_closes_excluded={marked}")
                    logger.error(
                        "Paper split %s %s: %d close(s) of %s after the ex-date could not be matched "
                        "to the order history and stay on the old basis; %d close(s) excluded from "
                        "the track record and Kelly until resolved (operator review).",
                        sym, ex, len(replay["reductions"]), sid, marked)
                else:
                    corrected = fixed
                    notes.append(f"closed_trades_corrected={len(fixed)}")
                    kelly_ok = [c["kelly_row_corrected"] for c in fixed if c["kelly_row_corrected"]]
                    kelly_bad = [c["kelly_row_correction_failed"] for c in fixed
                                 if c["kelly_row_correction_failed"]]
                    if kelly_ok:
                        notes.append(f"kelly_ledger_rows_corrected={len(kelly_ok)}")
                        logger.warning(
                            "Paper split %s %s: %d Kelly ledger row(s) of %s corrected with the "
                            "re-booked closes (transactions_store trades %s; audit in "
                            "trade_corrections).", sym, ex, len(kelly_ok), sid, kelly_ok)
                    if kelly_bad:
                        notes.append(f"kelly_ledger_rows_correction_failed={len(kelly_bad)}")
                    oversold = [c for c in fixed if c["new_qty"] < c["old_qty"] - _QTY_EPSILON]
                    if oversold:
                        notes.append(f"oversold_shares_removed={sum(c['old_qty'] - c['new_qty'] for c in oversold):.6g}")
                        refunded = sum(c["fee_refund"] for c in oversold)
                        if refunded > 0.0:
                            notes.append(f"oversold_fees_refunded={refunded:.2f}")
                        if any(c["fee_refund_unrecorded"] for c in oversold):
                            notes.append("oversold_fee_unrecorded")
            if phantom_clean:
                notes.append(f"phantom_shares_removed={phantom_qty:.6g}")
                if phantom_fees > 0.0:
                    notes.append(f"phantom_entry_fees_charged={phantom_fees:.2f}")
                logger.error(
                    "Paper split %s %s: %s still held %.6g shares after the real holding ended "
                    "(missed reverse split); they do not exist and were removed (entry fees %.2f "
                    "charged to the ending close).", sym, ex, sid, phantom_qty, phantom_fees)
                session.delete(pos)
                pos = None
            elif phantom_qty:
                logger.error(
                    "Paper split %s %s: %s still holds %.6g shares after the real holding ended, "
                    "and they cannot be separated from later trades; position left for operator "
                    "review, closes excluded until resolved.", sym, ex, sid, phantom_qty)
            final_open = replay["final"] is not None
            if final_open and pos is None:
                # Reinstate the split shares the old share count closed out of
                # the ledger: same strategy, its original open time and entry
                # snapshot (from the first old-basis close), no entry fees
                # (they were all charged to the closes already).
                first = (self._old_basis_closes(session, sym, sid, ex_start) or [None])[0]
                pos = PaperPosition(
                    symbol=sym, strategy_id=sid, pilot_id=base["pilot_id"],
                    experiment_arm=base["experiment_arm"], qty=0.0, avg_entry_price=0.0,
                    entry_ts=getattr(first, "entry_ts", None),
                    entry_snapshot_id=getattr(first, "entry_snapshot_id", None), entry_fees=0.0)
                session.add(pos)
                notes.append("split_shares_reinstated")
                logger.warning(
                    "Paper split %s %s: %s had closed on the pre-split share count; the remaining "
                    "split shares are reinstated as an open position.", sym, ex, sid)
            if final_open:
                pos.qty, pos.avg_entry_price = replay["final"]
        if final_open and pos.entry_ts is not None and pos.entry_ts >= ex_start:
            # Re-opened after the ex-date: its entry snapshot was taken at a
            # post-split price already; dividing it again would corrupt it.
            notes.append("entry_snapshot_post_ex_unchanged")
            # The split shows one continuous holding: it keeps the original
            # entry time, like its re-booked closes, so its round trip counts
            # once (batch review #4, item 3).
            if corrected:
                first = (self._old_basis_closes(session, sym, sid, ex_start) or [None])[0]
                if first is not None and first.entry_ts is not None:
                    pos.entry_ts = first.entry_ts
        elif final_open and not self._adjust_entry_snapshot_for_split(
                session, pos.entry_snapshot_id, ratio, sym, ex):
            notes.append("no_entry_snapshot")
        session.flush()
        rebased = self._rebase_dividends_for_split(session, sym, ex, sid, pos, now, qty_path=div_qty_path)
        if rebased:
            notes.append(f"dividends_rebased={len(rebased)}")
            out.setdefault("dividends_rebased", []).extend({"strategy_id": sid, **r} for r in rebased)
        out["closed_trades_corrected"].extend(corrected)
        session.add(PaperCorporateActionEffect(
            status=CA_EFFECT_APPLIED,
            qty_after=float(pos.qty) if final_open else None,
            avg_after=float(pos.avg_entry_price) if final_open else None,
            eligible_qty=q_prev, reason=";".join(notes)[:200] or None, **base))
        out["applied"].append({"strategy_id": sid, "qty_before": base["qty_before"],
                               "qty_after": float(pos.qty) if final_open else None,
                               "avg_before": base["avg_before"],
                               "avg_after": float(pos.avg_entry_price) if final_open else None,
                               "held_at_prior_close": q_prev, "note": ";".join(notes) or None,
                               "closed_trades_corrected": len(corrected)})

    def apply_split(self, symbol: str, ex_date: str, numerator: float, denominator: float,
                    *, source: str = "fmp", split_type: Optional[str] = "stock-split") -> Dict[str, Any]:
        """Apply one stock split to every paper holding that spanned it,
        exactly once (``paper_corporate_actions`` primary key).

        Who held it at the prior close comes from the order history
        (``_held_at_prior_close``), so a position with no ``entry_ts`` is
        handled when its orders show it, and a holding that has since closed
        is found too. A holding that traded after the ex-date before the
        split was applied is rebuilt from its fills (``_replay_split``) and its
        post-ex closes re-booked on the new basis
        (``_correct_old_basis_closes``).

        ``ratio = numerator / denominator`` (4-for-1 = 4, 1-for-10 = 0.1).
        A position whose ``entry_ts`` is before the ex-date start gets
        ``qty * ratio`` and ``avg_entry_price / ratio``: cost basis, market
        value and the short-proceeds reserve are unchanged, a short keeps its
        sign, entry fees and realized P&L are untouched. No cash in lieu: a
        fractional result is kept as a fractional paper qty.

        Not adjusted (an effect row records why): an option symbol, a position
        opened at/after the ex-date (no row: it already traded post-split), an
        unknown ``entry_ts``, and a position with FILLED orders at/after the
        ex-date start (the split was missed while it traded: its pre- and
        post-split cost cannot be told apart, so it is left for the operator
        and logged at ERROR).

        Returns ``{"status": "applied"|"already_applied"|"invalid", "ratio",
        "applied": [...], "skipped": [...], "shadow_legs": n}``."""
        from sqlalchemy.exc import IntegrityError

        if self._readonly:
            raise RuntimeError("Cannot apply a corporate action in readonly mode.")
        sym = str(symbol or "").upper().strip()
        ex = str(ex_date or "")[:10]
        out: Dict[str, Any] = {"status": "invalid", "symbol": sym, "ex_date": ex, "ratio": None,
                               "applied": [], "skipped": [], "shadow_legs": 0,
                               "closed_trades_corrected": []}
        num, den = _positive_finite(numerator), _positive_finite(denominator)
        try:
            ex_start = self.ex_date_start_utc(ex)
        except (TypeError, ValueError):
            out["reason"] = "ex_date_unparseable"
            return out
        if not sym or num is None or den is None or _is_option_symbol(sym):
            out["reason"] = "invalid_split_inputs"
            return out
        ratio = num / den
        out["ratio"] = ratio
        if abs(ratio - 1.0) < 1e-12:
            out["reason"] = "ratio_is_one"
            return out
        st = str(split_type).strip().lower() if split_type else None
        out["split_type"] = st
        if st is not None and st not in SPLIT_LIKE_TYPES and st not in NOT_A_SPLIT_TYPES:
            st_note = f"split_type_unrecognised:{st}"
        elif st is None:
            st_note = "split_type_blank"
        else:
            st_note = None
        not_a_split = st in NOT_A_SPLIT_TYPES or (st_note or "").startswith("split_type_unrecognised")
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        try:
            with session_scope(self.Session) as session:
                # The account lock serialises this with fills; the event row
                # is the real guard against applying it twice.
                self._lock_account(session)
                if session.get(PaperCorporateAction, (sym, ex, CORPORATE_ACTION_SPLIT)) is not None:
                    out["status"] = "already_applied"
                    return out
                event = PaperCorporateAction(
                    symbol=sym, ex_date=ex, action_type=CORPORATE_ACTION_SPLIT,
                    numerator=num, denominator=den, ratio=ratio, source=source, applied_at=now,
                )
                session.add(event)
                session.flush()  # a concurrent writer's row raises here
                for sid, pos in sorted(self._ca_candidates(session, sym, ex_start).items()):
                    if not_a_split:
                        # Recorded for review, never applied: multiplying the
                        # quantity by a spin-off's adjustment factor would
                        # invent shares (CONSTRAINT #4).
                        q_prev, _how = self._held_at_prior_close(session, sym, sid, pos, ex_start)
                        if q_prev is None:
                            continue
                        reason = f"not_a_split:{st}" if st in NOT_A_SPLIT_TYPES else st_note
                        session.add(PaperCorporateActionEffect(
                            symbol=sym, ex_date=ex, action_type=CORPORATE_ACTION_SPLIT, strategy_id=sid,
                            status=CA_EFFECT_SKIPPED, reason=reason, eligible_qty=q_prev, created_at=now,
                            qty_before=float(pos.qty) if pos is not None else 0.0,
                            avg_before=float(pos.avg_entry_price) if pos is not None else None))
                        out["skipped"].append({"strategy_id": sid, "reason": reason})
                        logger.error(
                            "Paper corporate action %s %s (%s, ratio %.6g) is not a share-count change "
                            "and is NOT applied to %s: its value effect (new shares of another "
                            "company) is not modelled. Operator review.", sym, ex, st, ratio, sid)
                        continue
                    self._apply_split_to_strategy(session, sym, ex, ex_start, ratio, sid, pos, now, out,
                                                  type_note=st_note)
                # A not-a-split event (spin-off, unrecognised type) adjusts no
                # position, so it moves no shadow leg and no exit-state mark
                # either (batch review #12, F3 / F3b): dividing them by a
                # spin-off's factor would put them on a basis nothing else uses.
                if not_a_split:
                    out["shadow_legs"] = 0
                    out["exit_state_rows"] = 0
                else:
                    out["shadow_legs"] = self._adjust_shadow_legs_for_split(session, sym, ratio, ex_start)
                    out["exit_state_rows"] = self._adjust_exit_state_for_split(
                        session, sym, ratio, ex_start, [a["strategy_id"] for a in out["applied"]])
                event.positions_applied = len(out["applied"])
                event.positions_skipped = len(out["skipped"])
                event.shadow_legs_adjusted = out["shadow_legs"]
                event.detail_json = json.dumps(
                    {"split_type": st, "applied": out["applied"], "skipped": out["skipped"],
                     "closed_trades_corrected": out["closed_trades_corrected"]}, default=str)
                out["status"] = "applied"
        except IntegrityError:
            out.update(status="already_applied", applied=[], skipped=[], shadow_legs=0,
                       closed_trades_corrected=[])
            return out
        logger.info(
            "Paper split %s ex %s ratio %.6g applied: %d position(s) adjusted, %d skipped, "
            "%d shadow leg(s).", sym, ex, ratio, len(out["applied"]), len(out["skipped"]),
            out["shadow_legs"],
        )
        return out

    def open_stock_position_symbols(self) -> set:
        """Upper-cased symbols of open non-option paper positions (any strategy)."""
        if not self._has_table("paper_positions"):
            return set()
        with session_scope(self.Session) as session:
            rows = session.query(PaperPosition.symbol).filter(PaperPosition.qty != 0).distinct().all()
        return {str(r[0]).upper().strip() for r in rows
                if r[0] and not _is_option_symbol(str(r[0]).upper().strip())}

    def accrue_dividend(self, symbol: str, ex_date: str, amount_per_share: float,
                        pay_date: Optional[str] = None, *, source: str = "fmp") -> Dict[str, Any]:
        """Book one cash dividend for every paper holding at the close before
        the ex-date (open now or closed since), exactly once per (symbol,
        ex_date).

        Entitlement = qty at the prior close (``_held_at_prior_close``) x the
        raw declared ``amount_per_share``: positive for a long (receivable),
        negative for a short (it owes the dividend). The cash moves on
        ``pay_date`` (``pay_due_dividends``); with no pay date it is the
        ex-date. Until paid the amount counts in account equity (a broker's
        dividend accrual) but not in buying power. Attributed to the holding
        ``strategy_id``. Not a trade: no paper_orders row, no closed trade, no
        transactions_store row, so Kelly and trade counts never see it."""
        from sqlalchemy.exc import IntegrityError

        if self._readonly:
            raise RuntimeError("Cannot apply a corporate action in readonly mode.")
        sym = str(symbol or "").upper().strip()
        ex = str(ex_date or "")[:10]
        out: Dict[str, Any] = {"status": "invalid", "symbol": sym, "ex_date": ex,
                               "amount_per_share": None, "pay_date": None,
                               "accrued": [], "skipped": []}
        dps = _positive_finite(amount_per_share)
        try:
            ex_start = self.ex_date_start_utc(ex)
            pay = date.fromisoformat(str(pay_date)[:10]).isoformat() if pay_date else ex
        except (TypeError, ValueError):
            out["reason"] = "date_unparseable"
            return out
        if not sym or dps is None or _is_option_symbol(sym):
            out["reason"] = "invalid_dividend_inputs"
            return out
        if pay < ex:
            pay = ex  # a pay date before the ex-date is a vendor error; never pay early
        out.update(amount_per_share=dps, pay_date=pay)
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        try:
            with session_scope(self.Session) as session:
                self._lock_account(session)
                if session.get(PaperCorporateAction, (sym, ex, CORPORATE_ACTION_DIVIDEND)) is not None:
                    out["status"] = "already_applied"
                    return out
                event = PaperCorporateAction(
                    symbol=sym, ex_date=ex, action_type=CORPORATE_ACTION_DIVIDEND,
                    amount_per_share=dps, pay_date=pay,
                    pay_date_source="fmp_payment_date" if pay_date else "ex_date_fallback",
                    source=source, applied_at=now,
                )
                session.add(event)
                session.flush()
                for sid, pos in sorted(self._ca_candidates(session, sym, ex_start).items()):
                    latest = None if pos is not None else (
                        session.query(PaperOrder.pilot_id, PaperOrder.experiment_arm)
                        .filter(PaperOrder.symbol == sym, PaperOrder.strategy_id == sid)
                        .order_by(PaperOrder.timestamp.desc()).first())
                    base = dict(symbol=sym, ex_date=ex, action_type=CORPORATE_ACTION_DIVIDEND,
                                strategy_id=sid,
                                pilot_id=pos.pilot_id if pos is not None else (latest[0] if latest else None),
                                experiment_arm=(pos.experiment_arm if pos is not None
                                                else (latest[1] if latest else None)),
                                created_at=now, pay_date=pay,
                                qty_before=float(pos.qty) if pos is not None else 0.0,
                                avg_before=float(pos.avg_entry_price) if pos is not None else None)
                    # Held at the prior close per the order history: covers a
                    # position with no entry_ts that has orders, and a holding
                    # closed since the ex-date (it still earned the dividend).
                    held, how = self._held_at_prior_close(session, sym, sid, pos, ex_start)
                    if held is None:
                        if how != "entry_ts_unknown":
                            continue  # bought on/after the ex-date, or not held then
                        session.add(PaperCorporateActionEffect(status=CA_EFFECT_SKIPPED, reason=how, **base))
                        out["skipped"].append({"strategy_id": sid, "reason": how})
                        logger.error(
                            "Paper dividend %s ex %s NOT booked for %s/%s: %s (operator review; "
                            "docs/known_issues/paper_corporate_actions_2026_11.md).",
                            sym, ex, sid, sym, how,
                        )
                        continue
                    amount = held * dps
                    session.add(PaperCorporateActionEffect(
                        status=CA_EFFECT_ACCRUED, eligible_qty=held, amount=amount,
                        reason=None if how == "held" else how, **base))
                    out["accrued"].append({"strategy_id": sid, "eligible_qty": held,
                                           "amount": amount})
                event.positions_applied = len(out["accrued"])
                event.positions_skipped = len(out["skipped"])
                event.detail_json = json.dumps({"accrued": out["accrued"], "skipped": out["skipped"]},
                                               default=str)
                out["status"] = "applied"
        except IntegrityError:
            out.update(status="already_applied", accrued=[], skipped=[])
            return out
        logger.info("Paper dividend %s ex %s $%.6g/sh booked for %d position(s) (pay %s), %d skipped.",
                    sym, ex, dps, len(out["accrued"]), pay, len(out["skipped"]))
        return out

    def pay_due_dividends(self, today: str) -> List[Dict[str, Any]]:
        """Move the cash of every accrued dividend whose pay date is on or
        before ``today`` (ET date): long +amount, short -amount (a short pays
        it). Idempotent: an effect flips ``accrued`` -> ``paid`` in the same
        transaction as the cash, so a retry pays nothing twice."""
        if self._readonly:
            raise RuntimeError("Cannot pay dividends in readonly mode.")
        if not self._has_table("paper_corporate_action_effects"):
            return []
        today = str(today)[:10]
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        paid: List[Dict[str, Any]] = []
        with session_scope(self.Session) as session:
            acc = self._lock_account(session)
            if acc is None:
                return []
            due = (
                session.query(PaperCorporateActionEffect)
                .filter(PaperCorporateActionEffect.action_type == CORPORATE_ACTION_DIVIDEND,
                        PaperCorporateActionEffect.status == CA_EFFECT_ACCRUED,
                        PaperCorporateActionEffect.pay_date <= today)
                .with_for_update()
                .all()
            )
            for eff in due:
                amt = eff.amount
                if amt is None or not math.isfinite(float(amt)):
                    continue
                acc.cash_balance = float(acc.cash_balance) + float(amt)
                eff.status = CA_EFFECT_PAID
                eff.paid_at = now
                paid.append({"symbol": eff.symbol, "ex_date": eff.ex_date, "strategy_id": eff.strategy_id,
                             "amount": float(amt), "pay_date": eff.pay_date})
        if paid:
            logger.info("Paper dividends paid: %d payment(s), net $%.2f.", len(paid),
                        sum(p["amount"] for p in paid))
        return paid

    def _accrued_dividends_in(self, session) -> float:
        """Signed total of booked-but-unpaid dividends (receivable - payable)."""
        if not self._ca_effects_table_ready():
            return 0.0
        total = (
            session.query(func.sum(PaperCorporateActionEffect.amount))
            .filter(PaperCorporateActionEffect.action_type == CORPORATE_ACTION_DIVIDEND,
                    PaperCorporateActionEffect.status == CA_EFFECT_ACCRUED)
            .scalar()
        )
        try:
            t = float(total or 0.0)
        except (TypeError, ValueError):
            return 0.0
        return t if math.isfinite(t) else 0.0

    def _ca_effects_table_ready(self) -> bool:
        """True once ``paper_corporate_action_effects`` exists (write mode
        creates it; a read-only store on an older DB may not have it). A True
        answer is cached; a False one is re-checked."""
        if getattr(self, "_ca_effects_ready", False):
            return True
        ready = self._has_table("paper_corporate_action_effects")
        self._ca_effects_ready = ready
        return ready

    def corporate_action_income_by_strategy(
        self, strategy_ids: Iterable[str], since_ex_date: Optional[str] = None
    ) -> Dict[str, float]:
        """``{strategy_id: signed dividend income}`` booked (accrued or paid)
        for the given ids, optionally only ex-dates on/after ``since_ex_date``.
        Database only; {} when the ledger does not exist."""
        ids = [str(s) for s in strategy_ids]
        if not ids or not self._ca_effects_table_ready():
            return {}
        with session_scope(self.Session) as session:
            q = (
                session.query(PaperCorporateActionEffect.strategy_id,
                              func.sum(PaperCorporateActionEffect.amount))
                .filter(PaperCorporateActionEffect.strategy_id.in_(ids),
                        PaperCorporateActionEffect.action_type == CORPORATE_ACTION_DIVIDEND,
                        PaperCorporateActionEffect.status.in_([CA_EFFECT_ACCRUED, CA_EFFECT_PAID]))
            )
            if since_ex_date:
                q = q.filter(PaperCorporateActionEffect.ex_date >= str(since_ex_date)[:10])
            rows = q.group_by(PaperCorporateActionEffect.strategy_id).all()
        return {str(sid): float(v or 0.0) for sid, v in rows if sid}

    def corporate_action_effects_after(
        self, strategy_ids: Iterable[str], after_ex_date: str
    ) -> List[Dict[str, Any]]:
        """Effects that changed a position or booked income for the given ids
        (status applied, accrued or paid) whose ex-date is AFTER
        ``after_ex_date``: a split or dividend effective after that session's
        close. The paper lab's nightly mark reads it, because a mark values the
        positions at that session's close and must not mix in a later action
        (``docs/known_issues/lab_live_review_fixes_2026_11.md``, lr018).
        Database only; [] when the ledger has no effects table yet. Raises on a
        read error (the caller fails closed)."""
        ids = [str(s) for s in strategy_ids]
        if not ids or not self._ca_effects_table_ready():
            return []
        with session_scope(self.Session) as session:
            rows = (
                session.query(PaperCorporateActionEffect)
                .filter(PaperCorporateActionEffect.strategy_id.in_(ids),
                        PaperCorporateActionEffect.ex_date > str(after_ex_date)[:10],
                        PaperCorporateActionEffect.status.in_(
                            [CA_EFFECT_APPLIED, CA_EFFECT_ACCRUED, CA_EFFECT_PAID]))
                .order_by(PaperCorporateActionEffect.id)
                .all()
            )
            return [{"strategy_id": r.strategy_id, "symbol": r.symbol, "ex_date": r.ex_date,
                     "action_type": r.action_type, "status": r.status} for r in rows]

    def corporate_action_attention(self, limit: int = 50) -> List[Dict[str, Any]]:
        """Ledger rows the operator must look at, newest first: skipped
        effects (position NOT adjusted / dividend NOT booked), late splits
        whose post-ex closes could not be matched to the order history, and
        corrected closes whose Kelly-ledger copy was left as booked. Read every cycle into the
        state snapshot so they stay visible until fixed, not only in the log of
        the cycle that found them. [] when the ledger does not exist."""
        if not self._ca_effects_table_ready():
            return []
        with session_scope(self.Session) as session:
            rows = (
                session.query(PaperCorporateActionEffect)
                .filter((PaperCorporateActionEffect.status == CA_EFFECT_SKIPPED)
                        | PaperCorporateActionEffect.reason.like("%closed_trades_unmatched%")
                        | PaperCorporateActionEffect.reason.like("%kelly_ledger_rows_not_corrected%")
                        | PaperCorporateActionEffect.reason.like("%kelly_ledger_rows_correction_failed%")
                        | PaperCorporateActionEffect.reason.like("%split_type_blank%"))
                .order_by(PaperCorporateActionEffect.ex_date.desc(), PaperCorporateActionEffect.id.desc())
                .limit(int(limit))
                .all()
            )
            return [{"symbol": r.symbol, "ex_date": r.ex_date, "action_type": r.action_type,
                     "strategy_id": r.strategy_id, "status": r.status, "reason": r.reason}
                    for r in rows]

    def get_corporate_actions(self, limit: int = 100) -> List[Dict[str, Any]]:
        """Applied corporate actions, newest ex-date first, each with its
        per-position effects. Database only; [] when the ledger does not exist."""
        if not self._has_table("paper_corporate_actions"):
            return []
        with session_scope(self.Session) as session:
            events = (
                session.query(PaperCorporateAction)
                .order_by(PaperCorporateAction.ex_date.desc(), PaperCorporateAction.symbol)
                .limit(int(limit))
                .all()
            )
            out: List[Dict[str, Any]] = []
            for e in events:
                effects = (
                    session.query(PaperCorporateActionEffect)
                    .filter_by(symbol=e.symbol, ex_date=e.ex_date, action_type=e.action_type)
                    .order_by(PaperCorporateActionEffect.id)
                    .all()
                )
                out.append({
                    "symbol": e.symbol, "ex_date": e.ex_date, "action_type": e.action_type,
                    "ratio": e.ratio, "numerator": e.numerator, "denominator": e.denominator,
                    "amount_per_share": e.amount_per_share, "pay_date": e.pay_date,
                    "pay_date_source": e.pay_date_source, "source": e.source,
                    "applied_at": e.applied_at.isoformat() if e.applied_at else None,
                    "positions_applied": e.positions_applied, "positions_skipped": e.positions_skipped,
                    "shadow_legs_adjusted": e.shadow_legs_adjusted,
                    "effects": [{
                        "strategy_id": f.strategy_id, "status": f.status, "reason": f.reason,
                        "qty_before": f.qty_before, "qty_after": f.qty_after,
                        "avg_before": f.avg_before, "avg_after": f.avg_after,
                        "eligible_qty": f.eligible_qty, "amount": f.amount, "pay_date": f.pay_date,
                        "paid_at": f.paid_at.isoformat() if f.paid_at else None,
                    } for f in effects],
                })
        return out

    def retag_position(self, symbol: str, from_strategy_id: str, to_strategy_id: str) -> bool:
        """
        One-off backfill primitive: move a ``PaperPosition`` row from
        ``from_strategy_id`` to ``to_strategy_id`` (e.g. re-tagging a
        legacy ``'untagged'`` position onto its real strategy once known).

        Bug 7 (PR 872 remediation): this is the explicit, deliberate
        replacement for the old implicit fallback that used to
        auto-borrow an ``'untagged'`` position at FILL time (removed --
        see ``apply_fill``'s docstring). Not wired into any caller yet;
        this only provides the primitive.

        If a ``(symbol, to_strategy_id)`` position already exists, the
        source position is MERGED into it rather than raising a
        primary-key collision:
          - Same-sign merge (both long or both short): a weighted average
            of the two cost bases, using each side's own |qty| as its
            weight -- the identical formula this file already uses when
            averaging a new fill into an existing position.
          - Perfectly offsetting merge (combined qty ~0): both rows are
            deleted -- nothing is left open.
          - Otherwise-opposite-sign merge: the larger side's own basis
            survives unchanged (mirrors a real fill's flip-through-zero
            handling, which resets basis to the new fill rather than
            blending it with the closed-out side's basis); if the smaller
            side happens to be ``dest``, its basis is replaced by
            ``src``'s instead of being blended.

        ``entry_ts``: the earlier of the two known entry_ts values
        survives. ``None`` (unknown) never overrides a known timestamp on
        the other side -- CONSTRAINT #4, never fabricate certainty out of
        an unknown.

        Returns ``True`` if a ``(symbol, from_strategy_id)`` position was
        found and moved/merged, ``False`` if no such position exists.
        """
        if self._readonly:
            raise RuntimeError("Cannot retag position in readonly mode.")
        for _sid in (from_strategy_id, to_strategy_id):
            _refusal = self._structural_sleeve_refusal(_sid)
            if _refusal is not None:
                raise ValueError(f"paper {self._ledger} ledger: {_refusal}")

        symbol_u = symbol.upper().strip()

        with session_scope(self.Session) as session:
            src = (
                session.query(PaperPosition)
                .filter_by(symbol=symbol_u, strategy_id=from_strategy_id)
                .with_for_update()
                .first()
            )
            if not src:
                return False

            dest = (
                session.query(PaperPosition)
                .filter_by(symbol=symbol_u, strategy_id=to_strategy_id)
                .with_for_update()
                .first()
            )

            if not dest:
                src.strategy_id = to_strategy_id
                return True

            combined_qty = dest.qty + src.qty

            if abs(combined_qty) < _QTY_EPSILON:
                # Perfectly offsetting merge -- nothing left open.
                session.delete(dest)
                session.delete(src)
                return True

            if (dest.qty >= 0) == (src.qty >= 0):
                # Same-sign merge: weighted average of the two cost bases.
                dest.avg_entry_price = (
                    (abs(dest.qty) * dest.avg_entry_price) + (abs(src.qty) * src.avg_entry_price)
                ) / abs(combined_qty)
            elif abs(dest.qty) < abs(src.qty):
                # Opposite-sign merge where src ends up the larger side --
                # basis resets to src's own, mirroring a real fill's
                # flip-through-zero handling rather than blending the two.
                dest.avg_entry_price = src.avg_entry_price
            # else: dest remains the larger side -- its own basis survives
            # unchanged.

            dest.qty = combined_qty

            if dest.entry_ts is None:
                dest.entry_ts = src.entry_ts
            elif src.entry_ts is not None and src.entry_ts < dest.entry_ts:
                dest.entry_ts = src.entry_ts

            session.delete(src)
            return True

    @staticmethod
    def _reserved_short_proceeds_in(session) -> float:
        """:func:`_reserved_short_proceeds` over the open positions visible to
        ``session`` (called under the account lock in ``apply_fill``)."""
        rows = session.query(PaperPosition).filter(PaperPosition.qty < -_QTY_EPSILON).all()
        return _reserved_short_proceeds(rows)

    @staticmethod
    def _already_filled(session, client_order_id) -> bool:
        """True when ``client_order_id`` already has a FILLED or PARTIALLY_FILLED
        paper_orders row. A paper partial fill is terminal (the participation
        cap cancels the remainder, there is no resting book), so cash and the
        position already moved for it and a retry must not fill again."""
        if not client_order_id:
            return False
        po = session.query(PaperOrder).filter_by(client_order_id=client_order_id).first()
        return po is not None and str(getattr(po.status, "value", po.status)) in _TERMINAL_FILL_STATUSES

    def _insert_order(self, session, client_order_id, symbol, side, qty, filled_qty, fill_price, status, target_qty=None, strategy_id=None, pilot_id=None, experiment_arm=None, leg_group_id=None, order_kind=None, fill_context_json=None):
        # We use a derived broker_order_id
        broker_order_id = f"FMP-{client_order_id}"
        
        po = session.query(PaperOrder).filter_by(client_order_id=client_order_id).first()
        if not po:
            po = PaperOrder(
                client_order_id=client_order_id,
                broker_order_id=broker_order_id,
                symbol=symbol.upper(),
                side=side,
                qty=qty,
                target_qty=target_qty,
                filled_qty=filled_qty,
                filled_avg_price=fill_price,
                status=status,
                strategy_id=strategy_id,
                pilot_id=pilot_id,
                experiment_arm=experiment_arm,
                leg_group_id=leg_group_id,
                order_kind=order_kind,
                fill_context_json=fill_context_json,
                timestamp=datetime.now(timezone.utc).replace(tzinfo=None)
            )
            session.add(po)
        else:
            # A FILLED row is terminal: cash and the position already moved for
            # it, so no later write (every reject branch lands here) may turn it
            # back into something _already_filled() would not recognise.
            if (
                str(getattr(po.status, "value", po.status)) in _TERMINAL_FILL_STATUSES
                and str(getattr(status, "value", status)) not in _TERMINAL_FILL_STATUSES
            ):
                logger.warning(
                    "Paper order %s is already FILLED; refusing to overwrite it "
                    "with %s.", client_order_id, getattr(status, "value", status),
                )
                return
            po.status = status
            po.filled_qty = filled_qty
            po.filled_avg_price = fill_price
            if strategy_id: po.strategy_id = strategy_id
            if pilot_id: po.pilot_id = pilot_id
            if experiment_arm: po.experiment_arm = experiment_arm
            if leg_group_id: po.leg_group_id = leg_group_id
            if order_kind: po.order_kind = order_kind
            if fill_context_json: po.fill_context_json = fill_context_json

    @staticmethod
    def _bridge_exclusion_reason(pos: PaperPosition, trade_id: Any = None) -> Optional[str]:
        """Why a closed paper trade must NOT be bridged into the
        transactions_store 'trades' ledger, or ``None`` if it is eligible.

        That ledger is what production Kelly, the scoring Edge Ratio and the
        ML paper_* features learn from, so only MODEL outcomes may enter it
        (``execution/model_trade_policy.py``, an allowlist since 2026-11-23:
        a new strategy id is not evidence until it is named in
        ``settings.MODEL_TRADE_STRATEGIES``). Each case has its own reason:
          * option contracts -- per-contract premium returns are a different
            distribution from the equity trades Kelly is sizing;
          * ``settings.PAPER_TRADES_BRIDGE_EXCLUDED_STRATEGIES`` (default:
            'Manual Trade', 'Delta Hedge', 'untagged') -- kept as an extra
            deny list for backward compatibility;
          * forward-test sleeves, signal-module sleeves and rule-study arms --
            their own strategies' outcomes;
          * any strategy id not in the ``MODEL_TRADE_STRATEGIES`` allowlist;
          * a trade the operator ruled out (``EXCLUDED_TRADES``), matched on
            the paper ``trade_id`` when it is known, else on
            ``(symbol, entry_ts)``.
        """
        from execution.model_trade_policy import excluded_trade_reason, is_model_strategy

        if _is_option_symbol(str(pos.symbol or "")):
            return "excluded: option contract (equity-only model feed)"
        excluded = {
            str(x).strip().lower()
            for x in (getattr(settings, "PAPER_TRADES_BRIDGE_EXCLUDED_STRATEGIES", None) or [])
        }
        sid = str(pos.strategy_id or "untagged").strip()
        if sid.lower() in excluded:
            return (
                f"excluded: strategy_id {sid!r} is not a model-driven strategy "
                "(PAPER_TRADES_BRIDGE_EXCLUDED_STRATEGIES)"
            )
        # Forward-test sleeves (execution/forward_test_sleeves.py) are their
        # own strategies' outcomes, not main_pipeline's: bridging them would
        # feed SPY-timing trades into production Kelly and the scoring Edge
        # Ratio. They are measured on the paper ledger itself.
        from execution.forward_test_ids import is_forward_test_strategy

        if is_forward_test_strategy(sid):
            return f"excluded: strategy_id {sid!r} is a forward-test sleeve"
        # Signal-module sleeves (execution/module_sleeves.py): one module's
        # own top-K picks, measured on the paper ledger, never model outcomes.
        from execution.module_sleeve_ids import is_module_sleeve_strategy

        if is_module_sleeve_strategy(sid):
            return f"excluded: strategy_id {sid!r} is a signal-module sleeve"
        # A/B/C rule-study arms (execution/rule_arm_ids.py): an alternative exit
        # rule's own outcomes, never model outcomes for the Kelly ledger.
        from execution.rule_arm_ids import is_rule_arm_strategy

        if is_rule_arm_strategy(sid):
            return "excluded: rule-arm paper trade: isolated from the Kelly ledger"
        # Paper-lab sleeves (execution/lab_sleeve_ids.py) trade their own ledger,
        # which never starts the bridge; refused here too, by name.
        from execution.lab_sleeve_ids import is_lab_strategy

        if is_lab_strategy(sid):
            return "excluded: paper-lab sleeve: lab trades never reach the Kelly ledger"
        # Agent-test arms (execution/agent_paper_ids.py): own ledger, no bridge;
        # refused here too, by name.
        from execution.agent_paper_ids import is_agent_paper_id

        if is_agent_paper_id(sid):
            return "excluded: agent-test arm: its trades never reach the Kelly ledger"
        if not is_model_strategy(pos.strategy_id):
            return f"excluded: strategy_id {sid!r} is not in the MODEL_TRADE_STRATEGIES allowlist"
        ruled_out = excluded_trade_reason(
            pos.symbol, pos.entry_ts, trade_id, match_trade_id=trade_id is not None,
        )
        if ruled_out is not None:
            return f"excluded: operator-excluded trade ({ruled_out})"
        return None

    @staticmethod
    def _normalize_close_reason(value: Optional[str], default: str = "flatten") -> str:
        """Validated close_reason: None -> default; must match ^[a-z][a-z0-9_]{0,19}$
        (fits String(20)); anything else -> default with a warning. Never raises."""
        if value is None:
            return default
        if isinstance(value, str) and _CLOSE_REASON_RE.fullmatch(value):
            return value
        logger.warning("Ignoring invalid close_reason %r; using %r", value, default)
        return default

    def _has_exit_context_column(self) -> bool:
        """Whether paper_closed_trades has exit_context_json (added 2026-10).

        A write-mode store migrates the column on construction, but a
        readonly store never migrates. Against a DB no write-mode store has
        opened since the upgrade, selecting the column would raise "no such
        column" (the same incident class as paper_positions.entry_snapshot_id),
        so readers check first. Not cached: a concurrent writer may migrate
        the DB while this store is alive. Fails closed to False.
        """
        try:
            cols = {c["name"] for c in inspect(self.engine).get_columns("paper_closed_trades")}
        except Exception:  # noqa: BLE001
            return False
        return "exit_context_json" in cols

    def query_closed_trades(self, session):
        """``session.query(PaperClosedTrade)`` that is safe on a pre-2026-10
        schema: when exit_context_json is missing it is deferred (never
        selected). Read it only via ``closed_trade_exit_context()``."""
        q = session.query(PaperClosedTrade)
        if not self._has_exit_context_column():
            q = q.options(defer(PaperClosedTrade.exit_context_json, raiseload=True))
        return q

    @staticmethod
    def closed_trade_exit_context(row) -> Optional[str]:
        """exit_context_json of a row from ``query_closed_trades``; None when
        the column was deferred because the DB predates it (never loaded)."""
        if "exit_context_json" in inspect(row).unloaded:
            return None
        return row.exit_context_json

    def _record_closed_trade(self, session, pos: PaperPosition, closed_qty: float, exit_price: float, close_reason: str, commission: float = 0.0, exit_context_json: Optional[str] = None):
        closed_qty_abs = abs(closed_qty)
        is_long = pos.qty > 0
        if is_long:
            realized_pnl = (exit_price - pos.avg_entry_price) * closed_qty_abs
        else:
            realized_pnl = (pos.avg_entry_price - exit_price) * closed_qty_abs

        # NOTE (bug fix, PR 872 remediation): no ×100 option multiplier here.
        # Every writer in this codebase stores option entry/exit prices already
        # as a per-CONTRACT dollar amount -- apply_roll_fill's own docstring
        # states it explicitly: "fill_price is always already a per-contract
        # dollar amount". Both entry_price (pos.avg_entry_price) and
        # exit_price are per-contract for options and per-share for equities;
        # qty (contracts vs. shares) is what varies, not the price convention.
        # Re-applying ×100 here double-counts the multiplier and inflated
        # realized_pnl 100x for every closed option trade.
        realized_pnl -= commission

        # Entry costs: the share of the position's cumulative entry fees that
        # belongs to the closed qty (charged to cash at entry, but never on
        # the P&L before). The remainder stays on the still-open qty. Every
        # caller runs this BEFORE it reduces pos.qty, so pos.qty is the
        # pre-close open quantity here.
        open_qty_abs = abs(float(pos.qty or 0.0))
        entry_fees_total = float(pos.entry_fees or 0.0)
        if not math.isfinite(entry_fees_total) or entry_fees_total < 0.0:
            entry_fees_total = 0.0
        if open_qty_abs >= _QTY_EPSILON:
            entry_fee_share = min(1.0, closed_qty_abs / open_qty_abs)
        else:
            entry_fee_share = 1.0
        prorated_entry_fees = entry_fees_total * entry_fee_share
        realized_pnl -= prorated_entry_fees
        pos.entry_fees = max(0.0, entry_fees_total - prorated_entry_fees)

        # CONSTRAINT #4 / "Degenerate-std guard convention" (CLAUDE.md): guard
        # with `>= 1e-12`, never an exact `> 0`/`== 0` check, and the
        # undefined case must be None, never a fabricated 0.0. Real production
        # rows can have avg_entry_price <= 0 (see
        # scripts/purge_corrupt_paper_options.py) -- those must not close as a
        # fabricated "flat trade".
        # The percentage is NET of entry and exit costs: realized P&L over the
        # closed qty's entry notional (avg_entry_price x qty). It used to be
        # the price-only return, which ignored every cost.
        entry_notional = abs(pos.avg_entry_price) * closed_qty_abs
        if abs(pos.avg_entry_price) >= 1e-12 and entry_notional >= 1e-12:
            realized_pnl_pct = realized_pnl / entry_notional
        else:
            realized_pnl_pct = None

        now = datetime.now(timezone.utc).replace(tzinfo=None)

        # Real entry time when known (set at position-open time on
        # PaperPosition.entry_ts); None only for a genuinely unknown
        # (legacy/migrated) position -- never fabricated as "now".
        entry_ts = pos.entry_ts
        holding_period_days = (
            (now - entry_ts).total_seconds() / 86400.0 if entry_ts is not None else None
        )

        entry_snapshot_id = getattr(pos, "entry_snapshot_id", None)
        # Every caller runs this BEFORE it reduces pos.qty: a close smaller
        # than the open qty leaves part of the position open.
        partial_close = closed_qty_abs < open_qty_abs - _QTY_EPSILON
        bridge_enabled = bool(getattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", False))
        # Decided after the flush below, once the paper trade_id exists (the
        # EXCLUDED_TRADES match uses it).
        exclusion_reason: Optional[str] = None

        # Only set the tag when the column exists: a failed migration (logged
        # at WARNING above) must not make every close in this process fail
        # on an INSERT naming a missing column. Untagged = never merged.
        tag_kwargs = {"partial_close": partial_close} if self._has_partial_close_column(session) else {}
        pct = PaperClosedTrade(
            strategy_id=pos.strategy_id,
            pilot_id=pos.pilot_id,
            experiment_arm=pos.experiment_arm,
            symbol=pos.symbol,
            side="buy" if is_long else "sell",
            qty=closed_qty_abs,
            entry_ts=entry_ts,
            entry_price=pos.avg_entry_price,
            exit_ts=now,
            exit_price=exit_price,
            commission=commission,
            realized_pnl=realized_pnl,
            realized_pnl_pct=realized_pnl_pct,
            holding_period_days=holding_period_days,
            close_reason=close_reason,
            leg_group_id=None,
            exit_context_json=exit_context_json,
            **tag_kwargs,
            entry_snapshot_id=entry_snapshot_id,
            bridge_status="disabled" if not bridge_enabled else "not_attempted",
            bridged_trade_id=None,
            bridge_error=None,
            bridged_at=None,
        )
        session.add(pct)
        session.flush()
        if bridge_enabled:
            exclusion_reason = self._bridge_exclusion_reason(pos, trade_id=pct.trade_id)
            if exclusion_reason:
                pct.bridge_status = "excluded"
                pct.bridge_error = exclusion_reason

        conviction_val = None
        if entry_snapshot_id:
            try:
                snap = session.query(PaperEntrySnapshot).filter_by(snapshot_id=str(entry_snapshot_id)).first()
                if snap is not None:
                    if snap.trade_id is None:
                        snap.trade_id = str(pct.trade_id)
                    if snap.conviction is not None:
                        conviction_val = float(snap.conviction)
            except Exception as snap_err:
                logger.debug("Failed to query PaperEntrySnapshot for bridge conviction: %s", snap_err)

        # transactions_store bridge (PR 872 remediation, Task 1; Retrospective Learning Loop M1).
        if bridge_enabled and exclusion_reason:
            # Recorded as 'excluded' (reason in bridge_error) -- a deliberate
            # policy outcome, not a failure, and never counted as attempted.
            session.flush()
        elif bridge_enabled:
            if self._transactions_store is None:
                self._transactions_bridge_failures += 1
                pct.bridge_status = "failed"
                pct.bridge_error = "transactions_store bridge companion store is None"
                logger.warning(
                    f"transactions_store bridge failed (fails OPEN -- paper "
                    f"close still succeeded; bridge uninitialized; "
                    f"{self._transactions_bridge_failures} failure(s)): {pct.bridge_error}"
                )
            else:
                try:
                    # SAVEPOINT isolation, not a bare try/except around the raw
                    # session calls: an exception raised mid-flush on a SHARED
                    # SQLAlchemy Session (e.g. an IntegrityError, or any other
                    # DBAPI error) leaves that Session's transaction marked
                    # inactive until an explicit rollback happens. `with
                    # session.begin_nested()` issues a SAVEPOINT for just this
                    # block; on the exception path below it rolls back to that
                    # SAVEPOINT (undoing only the bridge's own partial writes)
                    # and leaves the outer transaction fully usable.
                    with session.begin_nested():
                        bridge_side = "long" if is_long else "short"
                        # The trades ledger stores prices only, and production
                        # Kelly derives each trade's return from them. Bridge a
                        # NET-of-cost effective exit price -- the price at which
                        # (exit - entry) x qty (sign-flipped for a short)
                        # reproduces realized_pnl above, entry and exit costs
                        # included -- so Kelly's p and b are net of costs. The
                        # real fill stays on paper_closed_trades.exit_price and
                        # in this row's notes. A cost larger than the entry
                        # notional gives a non-positive price, which
                        # record_trade/close_trade refuse: the bridge then
                        # fails open (recorded as failed below) and never
                        # writes a bad row.
                        if closed_qty_abs >= _QTY_EPSILON:
                            bridge_exit_price = (
                                pos.avg_entry_price + realized_pnl / closed_qty_abs
                                if is_long
                                else pos.avg_entry_price - realized_pnl / closed_qty_abs
                            )
                        else:
                            bridge_exit_price = exit_price
                        trade_id = self._transactions_store.record_trade(
                            symbol=pos.symbol,
                            side=bridge_side,
                            entry_ts=entry_ts,
                            entry_price=pos.avg_entry_price,
                            shares=closed_qty_abs,
                            strategy=pos.strategy_id,
                            notes=(
                                ("Paper bridge (partial close), " if partial_close else "Paper bridge, ")
                                + f"reason: {close_reason}; exit_price is net "
                                f"of costs (fill {float(exit_price):.6g})"
                            )[:255],
                            conviction=conviction_val,
                            session=session,
                        )
                        self._transactions_store.close_trade(trade_id, now, bridge_exit_price, session=session)
                        pct.bridge_status = "bridged"
                        pct.bridged_trade_id = trade_id
                        pct.bridged_at = now
                        pct.bridge_error = None
                except Exception as exc:
                    self._transactions_bridge_failures += 1
                    pct.bridge_status = "failed"
                    pct.bridged_trade_id = None
                    pct.bridged_at = None
                    pct.bridge_error = str(exc)[:500]
                    logger.warning(
                        f"transactions_store bridge failed (fails OPEN -- paper "
                        f"close still succeeded; only this bridge write did not "
                        f"land; {self._transactions_bridge_failures} failure(s) "
                        f"on this store instance so far): {exc}"
                    )
            session.flush()
        else:
            pct.bridge_status = "disabled"
            session.flush()

    def get_orders(self, status: Optional[str] = None, limit: int = 100) -> List[OrderResult]:
        if self._readonly:
            try:
                insp = inspect(self.engine)
                if not insp.has_table("paper_orders"):
                    return []
            except Exception:
                return []

        results = []
        with session_scope(self.Session) as session:
            q = session.query(PaperOrder)
            if status:
                q = q.filter_by(status=status)
            q = q.order_by(PaperOrder.timestamp.desc()).limit(limit)
            
            for po in q.all():
                ts = po.timestamp.replace(tzinfo=timezone.utc)
                results.append(OrderResult(
                    client_order_id=po.client_order_id,
                    broker_order_id=po.broker_order_id,
                    status=OrderStatus(po.status),
                    filled_qty=po.filled_qty,
                    filled_avg_price=po.filled_avg_price,
                    submitted_at=ts,
                    filled_at=ts if po.filled_qty > 0 else None,
                    error_message=None
                ))
        return results

    def get_filled_order(self, client_order_id: str) -> Optional[OrderResult]:
        """The stored FILLED (or terminal PARTIALLY_FILLED) ``OrderResult`` for
        ``client_order_id``, or None.

        None when the id is empty, unknown, not filled, or the table does not
        exist yet. ``FMPPaperBroker.submit_order`` uses it so a resubmitted
        FILLED id returns the fill the ledger booked (price, qty, time) instead
        of a fresh quote (docs/known_issues/paper_filled_retry_repriced_2026_11.md).
        """
        if not client_order_id:
            return None
        if self._readonly:
            try:
                if not inspect(self.engine).has_table("paper_orders"):
                    return None
            except Exception:
                return None
        with session_scope(self.Session) as session:
            po = session.query(PaperOrder).filter_by(client_order_id=client_order_id).first()
            if po is None or str(getattr(po.status, "value", po.status)) not in _TERMINAL_FILL_STATUSES:
                return None
            ts = po.timestamp.replace(tzinfo=timezone.utc) if po.timestamp is not None else None
            return OrderResult(
                client_order_id=po.client_order_id,
                broker_order_id=po.broker_order_id,
                status=OrderStatus(str(getattr(po.status, "value", po.status))),
                filled_qty=po.filled_qty,
                filled_avg_price=po.filled_avg_price,
                submitted_at=ts,
                filled_at=ts,
            )

    def get_full_orders(self, status: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        """Newest-first paper orders as dicts. ``fill_context`` is the broker's
        stored per-order fill context (``paper_orders.fill_context_json``:
        participation cap, ADV, impact bps, notes) parsed, with every
        non-finite number null; None when the order has none (an older order,
        a reject) or the ledger has no such column yet."""
        if self._readonly:
            try:
                insp = inspect(self.engine)
                if not insp.has_table("paper_orders"):
                    return []
            except Exception:
                return []

        results = []
        with session_scope(self.Session) as session:
            has_fc = self._has_fill_context_column(session)
            q = session.query(PaperOrder)
            if has_fc:
                q = q.options(undefer(PaperOrder.fill_context_json))
            if status:
                q = q.filter_by(status=status)
            q = q.order_by(PaperOrder.timestamp.desc()).limit(limit)
            
            for po in q.all():
                ts = po.timestamp.replace(tzinfo=timezone.utc)
                results.append({
                    "order_id": po.client_order_id,
                    "symbol": po.symbol,
                    "side": po.side.upper(),
                    "qty": po.qty,
                    "price": po.filled_avg_price,  # None when unfilled/rejected, never $0.00
                    "status": po.status,
                    "filled_qty": po.filled_qty,
                    "filled_avg_price": po.filled_avg_price,
                    "created_at": ts.isoformat(),
                    "strategy_id": po.strategy_id,
                    "pilot_id": po.pilot_id,
                    "experiment_arm": po.experiment_arm,
                    "leg_group_id": po.leg_group_id,
                    "order_kind": po.order_kind,
                    "fill_context": _parse_fill_context(po.fill_context_json) if has_fc else None,
                })
        return results

    def _has_fill_context_column(self, session) -> bool:
        """Whether ``paper_orders.fill_context_json`` exists, probed on
        ``session``'s own connection (see ``_has_partial_close_column``). Only
        a positive answer is cached: a read-only store sees the column once a
        writer has migrated the ledger. False on a probe error."""
        if getattr(self, "_fill_context_col_cache", False):
            return True
        try:
            cols = {c["name"] for c in inspect(session.connection()).get_columns("paper_orders")}
        except Exception as exc:  # noqa: BLE001 - list orders without it, never fail the read
            logger.warning("paper_orders.fill_context_json probe failed: %s", exc)
            return False
        found = "fill_context_json" in cols
        if found:
            self._fill_context_col_cache = True
        return found

    def _has_partial_close_column(self, session) -> bool:
        """Whether ``paper_closed_trades.partial_close`` exists (probed once
        per store, then cached). Probed on ``session``'s own connection: a
        second pooled connection (a single shared SQLite connection under
        StaticPool) would roll back the open fill transaction when returned.
        False on a probe error: the close is then written untagged rather
        than failing."""
        cached = getattr(self, "_partial_close_col_cache", None)
        if cached is not None:
            return cached
        try:
            cols = {c["name"] for c in inspect(session.connection()).get_columns("paper_closed_trades")}
            found = "partial_close" in cols
        except Exception as exc:  # noqa: BLE001 - write untagged, never fail the close
            logger.warning("paper_closed_trades.partial_close probe failed: %s", exc)
            return False
        if not found:
            logger.warning(
                "paper_closed_trades.partial_close is missing (migration failed?); "
                "closes are written untagged until the store is reopened"
            )
        self._partial_close_col_cache = found
        return found

    def _partial_close_flags(self, session, trade_ids: List[Any]) -> Dict[Any, Optional[bool]]:
        """``{trade_id: partial_close}`` for ``trade_ids``; empty when the
        column does not exist yet (a read-only store on an unmigrated
        database) or cannot be read -- rows then read as untagged (None),
        which only ever means "not merged", never a wrong merge."""
        if not trade_ids:
            return {}
        try:
            cols = {c["name"] for c in inspect(self.engine).get_columns("paper_closed_trades")}
            if "partial_close" not in cols:
                return {}
            out: Dict[Any, Optional[bool]] = {}
            ids = list(trade_ids)
            for i in range(0, len(ids), 500):
                for tid, flag in (
                    session.query(PaperClosedTrade.trade_id, PaperClosedTrade.partial_close)
                    .filter(PaperClosedTrade.trade_id.in_(ids[i:i + 500]))
                ):
                    out[tid] = None if flag is None else bool(flag)
            return out
        except Exception as exc:  # noqa: BLE001 - untagged, never a fabricated tag
            logger.debug("paper_closed_trades.partial_close unreadable: %s", exc)
            return {}

    def get_full_closed_trades(self, symbol: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        """Realized-PnL history for flattened/expired/rolled paper positions.

        Read path for ``paper_closed_trades`` (written by ``_record_closed_trade``).
        Mirrors ``get_full_orders``'s shape exactly: readonly-safe cold start
        when the table doesn't exist yet, most-recent-first, capped at
        ``limit``. ``realized_pnl_pct`` is passed through raw -- never
        coerced from ``None`` to ``0.0`` (CONSTRAINT #4; see the column's
        own comment on ``PaperClosedTrade``).
        """
        if self._readonly:
            try:
                insp = inspect(self.engine)
                if not insp.has_table("paper_closed_trades"):
                    return []
            except Exception:
                return []

        results = []
        with session_scope(self.Session) as session:
            q = self.query_closed_trades(session)
            if symbol:
                q = q.filter_by(symbol=symbol.upper())
            q = q.order_by(PaperClosedTrade.exit_ts.desc()).limit(limit)
            rows = q.all()
            partial_by_id = self._partial_close_flags(session, [t.trade_id for t in rows])
            # Unresolved unverified-close markers (model_trade_policy): the
            # freeze count and the post-mortem exclude these rows. An
            # unreadable table is disclosed on every row, never a silent count.
            from execution.model_trade_policy import UnverifiedMarkersUnreadable, read_unverified_closes

            markers_unreadable = False
            try:
                unverified = read_unverified_closes(session.connection(), key="paper") if rows else {}
            except UnverifiedMarkersUnreadable as exc:
                logger.error("paper_closed_trades: unverified-close markers unreadable (%s); "
                             "readers disclose exclusions_unreadable", exc)
                unverified, markers_unreadable = {}, True

            for t in rows:
                entry_ts = t.entry_ts.replace(tzinfo=timezone.utc).isoformat() if t.entry_ts else None
                exit_ts = t.exit_ts.replace(tzinfo=timezone.utc).isoformat()
                results.append({
                    "trade_id": t.trade_id,
                    "strategy_id": t.strategy_id,
                    "pilot_id": t.pilot_id,
                    "experiment_arm": t.experiment_arm,
                    "symbol": t.symbol,
                    "side": t.side.upper(),
                    "qty": t.qty,
                    "entry_ts": entry_ts,
                    "entry_price": t.entry_price,
                    "exit_ts": exit_ts,
                    "exit_price": t.exit_price,
                    "commission": t.commission,
                    "realized_pnl": t.realized_pnl,
                    "realized_pnl_pct": t.realized_pnl_pct,
                    "holding_period_days": t.holding_period_days,
                    "close_reason": t.close_reason,
                    "exit_context_json": self.closed_trade_exit_context(t),
                    "partial_close": partial_by_id.get(t.trade_id),
                    "leg_group_id": t.leg_group_id,
                    "entry_snapshot_id": t.entry_snapshot_id,
                    "bridge_status": t.bridge_status,
                    "bridged_trade_id": t.bridged_trade_id,
                    "bridge_error": t.bridge_error,
                    "bridged_at": t.bridged_at.replace(tzinfo=timezone.utc).isoformat() if t.bridged_at else None,
                })
                if t.trade_id in unverified:
                    results[-1]["unverified_reason"] = unverified[t.trade_id]
                if markers_unreadable:
                    results[-1]["unverified_markers_unreadable"] = True
        return results

    def get_entry_snapshot(self, snapshot_id: Optional[str]) -> Optional[Dict[str, Any]]:
        """Retrieve an entry-time decision snapshot by snapshot_id.

        Returns None if snapshot_id is None, empty, or not found in `paper_entry_snapshots`.
        Never attempts retroactive inference or reconstruction for historical rows (ANTI-FABRICATION).
        """
        if not snapshot_id:
            return None

        if self._readonly:
            try:
                insp = inspect(self.engine)
                if not insp.has_table("paper_entry_snapshots"):
                    return None
            except Exception:
                return None

        with session_scope(self.Session) as session:
            try:
                snap = session.query(PaperEntrySnapshot).filter_by(snapshot_id=str(snapshot_id)).first()
                if snap is None:
                    return None
                return snap.to_dict()
            except Exception as exc:
                logger.warning("get_entry_snapshot query error for snapshot_id=%s: %s", snapshot_id, exc)
                return None

    def get_bridge_completeness_metrics(self) -> Dict[str, Any]:
        """Return queryable completeness and reliability metrics for the paper-to-transactions bridge.

        Queries the durable `paper_closed_trades` table to compute aggregate bridge
        telemetry: total closed trades, bridged count, failed count, disabled count,
        completeness percentage, and system health status.

        CONSTRAINT #4 / #6: `completeness_pct`/`status` are NEVER reported as a
        fabricated "100.0 / healthy" for a state this method could not actually
        measure -- that is exactly the failure mode this metric exists to catch
        (WP-D). The one case where `100.0`/`"disabled"` IS the honest answer is
        when the bridge is deliberately turned off (`bridge_enabled=False`) --
        there is genuinely nothing to bridge, so "100% of nothing" is a
        defensible convention, not a fabrication, and is preserved unchanged.
        Everywhere else -- the table doesn't exist yet, the query itself
        raised, or the bridge is ON but zero trades have actually been
        attempted through it -- reports `completeness_pct=None`/
        `status="unknown"` rather than a fabricated all-clear.
        """
        bridge_enabled = bool(getattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", False))

        if self._readonly:
            try:
                insp = inspect(self.engine)
                if not insp.has_table("paper_closed_trades"):
                    return {
                        "bridge_enabled": bridge_enabled,
                        "total_closed_trades": 0,
                        "attempted_count": 0,
                        "bridged_count": 0,
                        "failed_count": 0,
                        "disabled_count": 0,
                        "excluded_count": 0,
                        "completeness_pct": 100.0 if not bridge_enabled else None,
                        "status": "disabled" if not bridge_enabled else "unknown",
                        "last_failure": None,
                    }
            except Exception:
                pass

        with session_scope(self.Session) as session:
            try:
                total_closed = session.query(func.count(PaperClosedTrade.trade_id)).scalar() or 0
                counts = dict(
                    session.query(
                        PaperClosedTrade.bridge_status,
                        func.count(PaperClosedTrade.trade_id),
                    ).group_by(PaperClosedTrade.bridge_status).all()
                )
            except Exception as exc:
                logger.warning("get_bridge_completeness_metrics query error: %s", exc)
                return {
                    "bridge_enabled": bridge_enabled,
                    "total_closed_trades": 0,
                    "attempted_count": 0,
                    "bridged_count": 0,
                    "failed_count": 0,
                    "disabled_count": 0,
                    "excluded_count": 0,
                    "completeness_pct": 100.0 if not bridge_enabled else None,
                    "status": "disabled" if not bridge_enabled else "unknown",
                    "last_failure": None,
                }

            bridged_count = counts.get("bridged", 0)
            failed_count = counts.get("failed", 0)
            disabled_count = (
                counts.get("disabled", 0)
                + counts.get("not_attempted", 0)
                + counts.get(None, 0)
            )
            # Deliberately not bridged (options / manual / hedge / untagged)
            # -- neither attempted nor a failure.
            excluded_count = counts.get("excluded", 0)
            attempted_count = bridged_count + failed_count

            if attempted_count > 0:
                completeness_pct = round((bridged_count / attempted_count) * 100.0, 2)
            elif not bridge_enabled:
                # Bridge deliberately off -- "100% of nothing" is the
                # honest, pre-existing convention (test_bridge_disabled_
                # sets_disabled_status / test_bridge_completeness_metrics_
                # zero_closed_trades), not a fabrication.
                completeness_pct = 100.0
            else:
                # Bridge is ON but nothing has actually been attempted yet
                # (a cold-start store, or every closed trade landed in the
                # disabled/not_attempted bucket) -- genuinely unmeasured,
                # never a fabricated all-clear.
                completeness_pct = None

            if not bridge_enabled:
                status = "disabled"
            elif attempted_count == 0:
                status = "unknown"
            elif failed_count > 0:
                status = "degraded"
            else:
                status = "healthy"

            last_failure_record = None
            if failed_count > 0:
                try:
                    last_fail = (
                        self.query_closed_trades(session)
                        .filter(PaperClosedTrade.bridge_status == "failed")
                        .order_by(PaperClosedTrade.exit_ts.desc())
                        .first()
                    )
                    if last_fail:
                        last_failure_record = {
                            "trade_id": last_fail.trade_id,
                            "symbol": last_fail.symbol,
                            "timestamp": last_fail.exit_ts.isoformat() if last_fail.exit_ts else None,
                            "error": last_fail.bridge_error,
                        }
                except Exception:
                    pass

            return {
                "bridge_enabled": bridge_enabled,
                "total_closed_trades": total_closed,
                "attempted_count": attempted_count,
                "bridged_count": bridged_count,
                "failed_count": failed_count,
                "disabled_count": disabled_count,
                "excluded_count": excluded_count,
                "completeness_pct": completeness_pct,
                "status": status,
                "last_failure": last_failure_record,
            }

    def settle_expired_options(
        self,
        market_provider=None,
        current_date: Optional[date] = None,
    ) -> List[Dict[str, Any]]:
        """
        Scans all open option positions, detects contracts that have reached or passed
        expiration (DTE <= 0), calculates intrinsic value settlement, credits/debits
        cash balance, deletes settled positions, and records settlement orders.
        """
        if self._readonly:
            return []

        now_d = current_date or datetime.now(timezone.utc).date()
        settled_records = []

        with session_scope(self.Session) as session:
            acc = self._lock_account(session)
            if not acc:
                return []

            positions = session.query(PaperPosition).filter(PaperPosition.qty != 0).all()

            # First pass: parse every option position and identify which
            # ones are actually expired, so the full set of underlying
            # tickers needing a spot quote is known BEFORE fetching any of
            # them (F6, docs/module_efficiency_redundancy_audit.md) -- lets
            # every expired position's underlying be resolved in ONE
            # get_quotes_batch() call instead of one get_latest_quote() call
            # per expired position.
            expired_candidates: List[tuple] = []
            expired_tickers: set = set()
            for pos in positions:
                m = _OPTION_SYMBOL_REGEX.match(pos.symbol)
                if not m:
                    continue

                ticker = m.group(1).upper()
                exp_str = m.group(2)
                strike = float(m.group(3))
                opt_type = m.group(4).upper()

                try:
                    exp_d = datetime.strptime(exp_str, "%Y-%m-%d").date()
                except Exception:
                    continue

                if exp_d <= now_d:
                    expired_candidates.append((pos, ticker, exp_str, strike, opt_type))
                    expired_tickers.add(ticker)

            # Batched (F6): one get_quotes_batch() call for every distinct
            # expired underlying instead of N get_latest_quote() calls. Same
            # never-raises/dead-letter-per-symbol contract as the prior
            # per-position try/except -- a ticker that fails to resolve, or
            # that a total batch failure leaves absent, maps to spot=None
            # below exactly as a caught exception from the old per-position
            # call did (CONSTRAINT #6).
            quotes: Dict[str, Any] = {}
            if market_provider and expired_tickers:
                try:
                    quotes = market_provider.get_quotes_batch(list(expired_tickers))
                except Exception:
                    quotes = {}

            for pos, ticker, exp_str, strike, opt_type in expired_candidates:
                # Resolve underlying spot price
                spot = None
                quote = quotes.get(ticker.upper())
                if quote is not None:
                    try:
                        _spot_raw = float(getattr(quote, "price", None))
                    except (TypeError, ValueError):
                        _spot_raw = None
                    # A NaN spot is truthy and `max(0.0, nan - strike)` is
                    # 0.0, so it used to settle an in-the-money option
                    # EXPIRED worthless. Non-finite or <= 0 is "spot unknown"
                    # (bug sweep 2026-11, P4).
                    if _spot_raw is not None and math.isfinite(_spot_raw) and _spot_raw > 0.0:
                        spot = _spot_raw
                if spot is None:
                    # No honest spot price available -- do NOT fabricate one
                    # (CONSTRAINT #4). Leave the position open so a later
                    # call, once a real quote is available again, can
                    # settle it at its actual intrinsic value instead of
                    # silently forcing it to zero.
                    logger.warning(
                        "settle_expired_options: no usable (finite, > 0) quote for %s "
                        "(expired %s); skipping settlement rather than "
                        "fabricating spot=strike.",
                        ticker, exp_str,
                    )
                    continue

                # Calculate intrinsic value
                if opt_type == "CALL":
                    intrinsic = max(0.0, spot - strike)
                else:
                    intrinsic = max(0.0, strike - spot)

                contracts = abs(float(pos.qty))
                is_long = pos.qty > 0

                # Cash settlement
                if is_long:
                    cash_settlement = intrinsic * contracts * 100.0
                    acc.cash_balance += cash_settlement
                else:
                    cash_settlement = -(intrinsic * contracts * 100.0)
                    acc.cash_balance += cash_settlement  # cash_settlement is negative

                # Record closed trade. `intrinsic` above is a per-SHARE
                # dollar amount (proven by cash_settlement's own *100.0
                # conversion just above), but pos.avg_entry_price is
                # already a per-CONTRACT dollar amount (this codebase's
                # option-price convention -- see apply_roll_fill's
                # docstring) and _record_closed_trade expects exit_price
                # on that same per-contract basis. Convert before passing
                # so the ledger row's realized_pnl agrees, by
                # construction, with the real cash_settlement applied to
                # acc.cash_balance above -- an apples-to-oranges
                # subtraction here previously produced a fake, wildly
                # wrong PnL (or, after removing the ×100 multiplier in
                # _record_closed_trade alone, a mismatched sign/magnitude
                # against the real cash credit).
                intrinsic_per_contract = intrinsic * 100.0
                self._record_closed_trade(session, pos, contracts, intrinsic_per_contract, "expiry_settlement", 0.0)

                # Delete position
                session.delete(pos)

                # Record settlement order
                settle_order_id = f"SETTLE_{pos.symbol}_{now_d.strftime('%Y%m%d')}"
                self._insert_order(
                    session=session,
                    client_order_id=settle_order_id,
                    symbol=pos.symbol,
                    side="SELL" if is_long else "BUY",
                    qty=contracts,
                    filled_qty=contracts,
                    fill_price=intrinsic,
                    status="SETTLED" if intrinsic > 0 else "EXPIRED",
                    target_qty=contracts,
                )

                settled_records.append({
                    "symbol": pos.symbol,
                    "ticker": ticker,
                    "expiration": exp_str,
                    "strike": strike,
                    "option_type": opt_type,
                    "contracts": contracts,
                    "is_long": is_long,
                    "spot_price": spot,
                    "intrinsic_per_share": intrinsic,
                        "cash_settlement": cash_settlement,
                        "status": "SETTLED" if intrinsic > 0 else "EXPIRED",
                    })

        return settled_records

