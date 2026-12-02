"""Agent 3 (Portfolio & Risk Manager) preflight for the Robinhood queue: a pure, veto-only check of every queued intent against the LIVE Agentic account (cumulative buying power, concentration, portfolio heat, notional cap, sellable shares, pending approvals, staleness, kill switch, and the live HMM regime). It never adds, enlarges or flips an order; it only removes them, with a stable reason code."""

# =============================================================================
# MODULE: AGENTIC PREFLIGHT  (four-agent Robinhood plan, Phase 2)
# File: execution/agentic_preflight.py
#
# Plan: .claude/robinhood_four_agent_phase2_implementation_plan.md
#
# The daemon's queue (execution/queue_builder.py) is gated against the
# daemon's own account SNAPSHOT. Between that snapshot and the moment an order
# is sent, the live Robinhood Agentic account can differ (cash spent, shares
# sold, an approval from an earlier run still pending). This module re-checks
# every intent against live state the rh-risk-manager agent fetched over the
# Robinhood MCP, and resolves the exact share quantity / limit price the
# Trader (rh-trader / the robinhood-execution skill) will send.
#
# Shape: parsers (`AccountState.from_mcp`, `quotes_from_mcp`,
# `read_approvals`) turn raw MCP JSON into small frozen dataclasses;
# `preflight()` is a PURE function of those inputs (no I/O, no MCP, no clock
# reads — `now` is a parameter), so every rule is unit-testable;
# `write_preflight()` is the one atomic writer; `main()` is a thin CLI.
#
# 2026-11-14 review fixes (.claude/agentic_trading_review_fixes_implementation_plan.md,
# contracts C2/C3): unreadable approvals block the run; terminal approval
# states don't count; pending BUY dollars are reserved; quote age, input-file
# age and market hours are checked (the pure function leaves each off unless
# passed — `main()` always passes them); SELLs size by `exit_kind` against the
# Agentic holding; spread / quote age / drift vs the signal are measured.
#
# 2026-11-14 trade-quality vetoes (.claude/agentic_trade_quality_vetoes_implementation_plan.md,
# operator-approved): six BUY-only vetoes — spread, buy zone / drift vs the
# signal, open BUY orders (reserved too), a recent operator decline, positions
# per sector, and the account's day P&L. Like the freshness checks, each is off
# in the pure function unless its parameter is passed; ``main()`` always
# enforces all six. SELLs are never vetoed by them.
#
# 2026-11-16 review fixes (.claude/agentic_review_fixes_implementation_plan.md):
# quotes parse a list of page responses (freshest row per symbol wins); a
# symbol repeated across position pages makes the positions unreadable; the
# day P&L prefers the portfolio's own previous-close equity (not returned by
# today's MCP, so the per-position estimate runs: overnight shares vs the
# previous close, today's shares (``intraday_quantity``) vs their cost; basis
# in ``limits.daily_pnl_source``);
# unknown-sector exposure is its own bucket instead of counting worst-case in
# every sector; unpriced open orders are named in ``limits.open_orders_unpriced``.
#
# 2026-11-16 regime re-check (.claude/agent_tools_regime_explainer_and_preflight_check_implementation_plan.md,
# operator-approved): the daemon's hmm_regime gate only runs when the queue is
# built (~hourly), and pipeline losses came from BUY batches placed on HMM
# risk-on readings the model abandoned within a day
# (docs/known_issues/paper_pipeline_losses_regime_flip_entries_2026_11.md).
# With ``regime_now`` passed (the CLI passes it only when
# settings.AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED, default False), every BUY is
# vetoed on HMM risk-off above HMM_RISK_OFF_BLOCK_THRESHOLD, on a regime that
# worsened since the intent was queued (``context.regime``), or when either
# reading is unavailable. 2026-11-17: also when the SPY bars the live HMM was
# fitted on end more than REGIME_DATA_MAX_AGE_DAYS before ``now`` or their end
# date is unknown (``RegimeNow.data_as_of``; a stale bars cache used to be
# labelled with the read's wall-clock time). SELLs are never vetoed by it. The CLI reads the
# regime before taking ``now`` (the read can take minutes, and every age is
# measured from ``now``), skips the read when the queue holds no BUY, and
# accepts the reading's ``RegimeNow`` from either copy of this module (under
# ``python -m`` this file is ``__main__`` and regime_explainer imports a second
# copy; see :func:`_regime_now_classes`).
#
# 2026-11-18 review fixes (.claude/agentic_agent_review_2026_11_18_fixes_implementation_plan.md):
# the kill switch's SOFT_HALT (risk_gate blocks risk-increasing BUYs under it)
# now vetoes every BUY here too (``soft_halt_active`` → SOFT_HALT_ACTIVE; SELLs
# pass, they reduce risk; an unreadable sentinel reads as active), and a placed
# or approvals ledger that exists but can't be read blocks the run
# (``ledger_readable=False`` → LEDGER_UNREADABLE) instead of reading as empty,
# which silently disabled the same-day dedup, the pending reservation and the
# decline cooldown. ``write_preflight`` writes through a unique temp file.
#
# 2026-11-23 burn-in rehearsal (.claude/agentic_burnin_rehearsal_implementation_plan.md,
# operator-approved): with ``rehearsal=True`` in a ``review`` queue (the CLI
# reads it from the run's ``cycle.json``, which only ``agentic_cycle.gate()``
# sets), check 1's GATE_BLOCKED for an intent blocked ONLY by checks in
# REHEARSAL_WAIVABLE_GATE_CHECKS (the daemon's ``hmm_regime``) and that
# intent's regime re-check (R) reasons go to ``rehearsal_waived`` instead of
# ``reasons``. Every other check still vetoes, and sizing runs as normal so the
# Trader previews real sizes. ``passed`` stays honest (False whenever anything
# was waived) and so does ``placeable``; ``rehearsal_selected`` marks the
# intents the rest of the cycle researches and previews. Nothing is placed.
#
# Honesty (CONSTRAINT #4) / fail-closed (CONSTRAINT #6): a value that cannot
# be read is None, never 0.0; any check that needs a missing value VETOES the
# intent with a reason instead of passing it. Parsers never raise.
#
# This file defines no function or class named like an order-submission call
# (pinned by tests/test_pipeline_smoke.py::_EXECUTION_ZONE_GUARDED_FILES).
# =============================================================================

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import sys
import tempfile
from dataclasses import asdict, dataclass, field
from dataclasses import fields as dataclass_fields
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from execution.receipts_store import make_dedup_key

logger = logging.getLogger(__name__)

PREFLIGHT_FILENAME = "preflight.json"
# Queue staleness budget, shared with ``execution.agentic_cycle.gate`` (which
# imports it, so the cycle never starts a run this veto would stop). The
# daemon rewrites ``execution_queue.json`` once an hour (queue_mode=primary;
# observed 2026-11-16: 60 min apart with under a minute of drift), so a
# 45-minute-old queue is the current signal, not an old one. 75 = 60 (cadence)
# + 5 (a slow daemon cycle) + 10 (the gate's QUEUE_STALE_HEADROOM_MINUTES, so a
# cycle started at the last allowed moment still reaches this check in time).
# The other freshness checks are not loosened by it: every intent still needs
# a quote no older than DEFAULT_MAX_QUOTE_AGE_MINUTES and inputs no older than
# DEFAULT_MAX_INPUT_AGE_MINUTES. For BUYs only, the spread veto (MAX_SPREAD_BPS)
# and the drift veto still apply; the drift veto is one-sided: it vetoes a BUY
# whose ask ran up more than MAX_DRIFT_PCT above the queue's decision_price, and
# never vetoes a fall below it (nor any SELL). Was 30 until 2026-11-16, which
# skipped about half of the in-session ticks as ``queue_stale``.
DEFAULT_STALE_AFTER_MINUTES = 75.0
# CLI defaults for the freshness checks (review finding #3). The pure
# ``preflight()`` leaves each check off unless its caller passes a value, like
# the earnings blackout; ``main()`` (what the rh-risk-manager agent runs)
# always passes them.
DEFAULT_MAX_QUOTE_AGE_MINUTES = 15.0
DEFAULT_MAX_INPUT_AGE_MINUTES = 10.0
# Trade-quality veto thresholds (operator-approved 2026-11-14). The CLI
# enforces every one; ``--max-spread-bps`` / ``--max-drift-pct`` override the
# first two.
MAX_SPREAD_BPS = 50.0           # BUY vetoed when (ask - bid) / mid > this (basis points)
MAX_DRIFT_PCT = 3.0             # BUY vetoed when the ask ran > this % above context.decision_price
DECLINE_COOLDOWN_DAYS = 5       # BUY vetoed when the operator declined a BUY of it this recently
MAX_POSITIONS_PER_SECTOR = 2    # open Agentic positions per sector after the BUY
MAX_DAILY_LOSS_PCT = 2.0        # BUYs vetoed when the account's day P&L is below -this %
_EPS = 1e-9
# Degenerate-denominator guard (CLAUDE.md: ``< 1e-12``, never ``== 0``).
_DEGENERATE = 1e-12

# --- Stable reason codes (the operator and the tests both read these) --------
# Run-level blockers: veto every intent.
KILL_SWITCH_ACTIVE = "kill_switch_active"
QUEUE_STALE = "queue_stale"
QUEUE_TIMESTAMP_UNAVAILABLE = "queue_timestamp_unavailable"
MODE_OFF = "mode_off"
PENDING_APPROVAL_UNIDENTIFIED = "pending_approval_unidentified"
# The saved get_trade_approvals payload has no recognizable approvals list
# (an error dict, null, an unknown key): pending approvals are UNKNOWN, never
# read as "nothing pending".
APPROVALS_UNREADABLE = "approvals_unreadable"
# One of the four live-input files (portfolio, positions, quotes, approvals) is
# older than --max-input-age-minutes, or its age can't be read.
INPUTS_STALE = "inputs_stale"
# Outside regular US hours (holiday-aware, shared/market_hours.py).
MARKET_CLOSED = "market_closed"
# The placed ledger (execution_placed.jsonl) or the approvals ledger
# (execution_approvals.jsonl) exists but can't be read: the same-day dedup,
# the pending-BUY dollar reservation and the decline cooldown would all read
# "nothing recorded", so nothing may pass (receipts_store.*_checked readers).
LEDGER_UNREADABLE = "ledger_unreadable"
# Per-intent vetoes.
GATE_BLOCKED = "gate_blocked"
# The kill switch's SOFT_HALT sentinel is set (execution/kill_switch.py): like
# the daemon's risk gate, every risk-increasing BUY is vetoed; SELLs pass.
SOFT_HALT_ACTIVE = "soft_halt_active"
ALREADY_SUBMITTED_TODAY = "already_submitted_today"
APPROVAL_ALREADY_PENDING = "approval_already_pending"
QUOTE_UNAVAILABLE = "quote_unavailable"
# The quote's freshest timestamp is missing or older than max_quote_age_minutes.
QUOTE_STALE = "quote_stale"
# A pending BUY approval whose dollar amount can't be found (approval item,
# else the placed ledger): the reservation can't be computed, so EVERY BUY is
# vetoed rather than risk spending buying power the phone may already claim.
PENDING_NOTIONAL_UNAVAILABLE = "pending_notional_unavailable"
INTENT_MALFORMED = "intent_malformed"
QTY_BELOW_ONE_SHARE = "qty_below_one_share"
NOTIONAL_CAP_UNSET = "notional_cap_unset"
OVER_NOTIONAL_CAP = "over_notional_cap"
POSITIONS_UNAVAILABLE = "positions_unavailable"
SELL_EXCEEDS_SELLABLE = "sell_exceeds_sellable"
EARNINGS_WITHIN_BLACKOUT = "earnings_within_blackout"
EARNINGS_DATE_UNAVAILABLE = "earnings_date_unavailable"
ACCOUNT_VALUES_UNAVAILABLE = "account_values_unavailable"
OVER_POSITION_WEIGHT = "over_position_weight"
BUYING_POWER_EXHAUSTED = "buying_power_exhausted"
OVER_PORTFOLIO_GROSS = "over_portfolio_gross"
# Portfolio heat on the AGENTIC account (BUYs only). The daemon's queue no
# longer runs the risk gate's heat check: its snapshot is the main account.
PORTFOLIO_HEAT_OVER_LIMIT = "portfolio_heat_over_limit"
PORTFOLIO_HEAT_UNAVAILABLE = "portfolio_heat_unavailable"
# Plan check 10 (Phase 3) — only when the caller passes critical_gap_fields.
THESIS_MISSING = "thesis_missing"
THESIS_INVALID = "thesis_invalid"
CRITICAL_DATA_GAP = "critical_data_gap"
# Trade-quality vetoes (BUYs only; each needs its parameter, the CLI passes all).
SPREAD_TOO_WIDE = "spread_too_wide"
SPREAD_UNAVAILABLE = "spread_unavailable"
ABOVE_BUY_ZONE = "above_buy_zone"
PRICE_RAN_UP = "price_ran_up"
SIGNAL_PRICE_UNAVAILABLE = "signal_price_unavailable"
OPEN_BUY_ORDER_EXISTS = "open_buy_order_exists"
OPEN_ORDERS_UNAVAILABLE = "open_orders_unavailable"
DECLINED_RECENTLY = "declined_recently"
SECTOR_LIMIT = "sector_limit"
SECTOR_UNAVAILABLE = "sector_unavailable"
DAILY_LOSS_LIMIT = "daily_loss_limit"
DAILY_LOSS_UNAVAILABLE = "daily_loss_unavailable"
# Regime re-check (BUYs only; off unless ``regime_now`` is passed).
REGIME_UNAVAILABLE = "regime_unavailable"
REGIME_RISK_OFF = "regime_risk_off"
REGIME_FLIPPED_RISK_OFF = "regime_flipped_risk_off"
REGIME_FLIP_UNVERIFIABLE = "regime_flip_unverifiable"
# The live HMM probability was fitted on SPY bars whose last trading date is
# more than REGIME_DATA_MAX_AGE_DAYS old (a stale bars cache), or that date is
# unknown. ``RegimeNow.as_of`` is only the wall-clock time the reading was
# taken; ``RegimeNow.data_as_of`` is what the reading actually describes.
REGIME_DATA_STALE = "regime_data_stale"
REGIME_DATA_AGE_UNKNOWN = "regime_data_age_unknown"

#: Oldest acceptable last SPY bar behind the live HMM reading, in calendar days
#: before today (US/Eastern). 5 covers a normal weekend (Friday's bar read on
#: Monday = 3), a Monday-holiday weekend read before Tuesday's open (4) and a
#: Good Friday weekend (Thursday's bar on Monday = 4), with one day of slack;
#: by 6 at least three regular sessions have no bar, which is a stale cache or
#: a dead feed, not a calendar gap. Calendar days rather than a trading-day
#: count because no exchange calendar is a dependency here (pandas'
#: USFederalHolidayCalendar is not the NYSE calendar). A module constant, not a
#: setting (feature freeze).
REGIME_DATA_MAX_AGE_DAYS = 5

#: Burn-in rehearsal (see the module header): the daemon risk-gate checks a
#: rehearsal may waive. Only the HMM regime check; anything else (the macro kill
#: switch, stress, a notional cap, ...) still stops the cycle. One source:
#: ``execution.agentic_cycle.gate`` imports it.
REHEARSAL_WAIVABLE_GATE_CHECKS = frozenset({"hmm_regime"})

#: ``gate_reasons`` entries the queue builder appends that are NOT risk-gate
#: checks (``execution/queue_builder.py::_intent_dict``: ``notional_cap_unset``
#: is appended to every live intent when no per-order cap is configured,
#: whatever ``gate_allowed`` says). They explain ``allow_place``, never a gate
#: block. ``execution.agentic_cycle`` re-exports it.
#:
#: ``decision_price_not_live`` (batch review 16, operator 2026-12-02): the
#: advisory priced the decision off a stored bar close (or no price source is
#: recorded), so ``decision_price`` -- the anchor of this preflight's drift
#: veto -- is not a live quote; the queue builder then holds ``allow_place``
#: false whatever the gate says, and the next cycle retries on a live quote.
DECISION_PRICE_NOT_LIVE = "decision_price_not_live"
NON_RISK_GATE_REASONS = frozenset({"notional_cap_unset", DECISION_PRICE_NOT_LIVE})

#: The macro regime labels ``dto_models.MacroEconomicDTO.market_regime`` can
#: return, ranked from most risk-on (0) to most risk-off. A label not in this
#: map is unknown, never guessed into a rank.
REGIME_RANK: Dict[str, int] = {"RISK ON": 0, "NEUTRAL": 1, "CREDIT EVENT": 2, "RECESSION": 3}


# ---------------------------------------------------------------------------
# Small coercion helpers (never raise, never fabricate)
# ---------------------------------------------------------------------------

def _num(x: Any) -> Optional[float]:
    """Finite float, or None. ``"12.3"`` → 12.3; ``None``/``""``/NaN/garbage → None."""
    if x is None or x == "" or isinstance(x, bool):
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _pos(x: Any) -> Optional[float]:
    """Strictly positive finite float, or None (a 0.0 price is 'no price')."""
    v = _num(x)
    return v if v is not None and v > 0 else None


def _unwrap(payload: Any) -> Any:
    """MCP tools return ``{"data": {...}, "guide": ...}``; accept either shape."""
    if isinstance(payload, Mapping) and "data" in payload and isinstance(payload["data"], (Mapping, list)):
        return payload["data"]
    return payload


def _pages(payload: Any) -> List[Any]:
    """A paginated tool may be saved as one response or a list of page responses."""
    if isinstance(payload, list) and payload and all(isinstance(p, Mapping) and "data" in p for p in payload):
        return [_unwrap(p) for p in payload]
    return [_unwrap(payload)]


def _parse_dt(ts: Any) -> Optional[datetime]:
    if not ts:
        return None
    if isinstance(ts, datetime):
        return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Live inputs
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Holding:
    qty: Optional[float]
    sellable: Optional[float]   # Robinhood's shares_available_for_sells
    avg_cost: Optional[float] = None  # per-share cost basis; None = not reported
    # Shares bought today (Robinhood ``intraday_quantity``; the MCP's guide:
    # "Yesterday's quantity = quantity - intraday_quantity") and their average
    # cost (``intraday_average_buy_price``, unconfirmed). None = not reported,
    # never 0.0.
    intraday_qty: Optional[float] = None
    intraday_avg_cost: Optional[float] = None


#: Robinhood portfolio fields holding the account's total equity (cash +
#: positions) at the previous close, best first. The ``adjusted_`` variants
#: come first because Robinhood adjusts them for intraday account events; this
#: module does not rely on (and cannot verify) what exactly they adjust for.
#: Each is the counterpart of ``total_value`` — NOT of ``equity_value``
#: (positions only), against which every cash-funded buy would read as a gain.
#: NOTE: the current Robinhood MCP ``get_portfolio`` returns none of these
#: (only total/equity/options/crypto/... values, cash and buying power), so
#: today the day P&L always runs on the per-position estimate; the portfolio
#: path is kept for when the field appears.
_PORTFOLIO_PREV_CLOSE_FIELDS = ("adjusted_equity_previous_close", "equity_previous_close",
                                "adjusted_portfolio_equity_previous_close",
                                "portfolio_equity_previous_close")


@dataclass(frozen=True)
class AccountState:
    """The live Agentic account, as read over the MCP.

    ``positions is None`` means the positions could not be read (distinct from
    ``{}`` = read fine, holds nothing). ``previous_close_value`` is the
    account's total value at the previous close from the portfolio payload
    (the first usable of :data:`_PORTFOLIO_PREV_CLOSE_FIELDS`, named in
    ``previous_close_field``); ``None`` when the payload carries none.
    """
    total_value: Optional[float]
    equity_value: Optional[float]
    buying_power: Optional[float]
    positions: Optional[Dict[str, Holding]]
    previous_close_value: Optional[float] = None
    previous_close_field: Optional[str] = None

    @classmethod
    def from_mcp(cls, portfolio: Any, positions: Any) -> "AccountState":
        """Parse ``get_portfolio`` + ``get_equity_positions`` (one response or a
        list of pages). Never raises. Positions are unreadable (``None``,
        logged) when a page has no ``positions`` list, a row has no symbol, or
        a symbol appears twice: pagination never repeats a symbol, so a repeat
        means two reads (or two accounts) were merged, and a silent overwrite
        would keep whichever came last."""
        p = _unwrap(portfolio) if portfolio is not None else None
        total = equity = bp = prev_close = None
        prev_field: Optional[str] = None
        if isinstance(p, Mapping):
            total = _num(p.get("total_value"))
            equity = _num(p.get("equity_value"))
            raw_bp = p.get("buying_power")
            bp = _num(raw_bp.get("buying_power")) if isinstance(raw_bp, Mapping) else _num(raw_bp)
            for key in _PORTFOLIO_PREV_CLOSE_FIELDS:
                v = _num(p.get(key))
                if v is not None:
                    prev_close, prev_field = v, key
                    break

        holdings: Optional[Dict[str, Holding]] = None
        if positions is not None:
            try:
                holdings = {}
                for page in _pages(positions):
                    rows = page.get("positions") if isinstance(page, Mapping) else None
                    if not isinstance(rows, list):
                        raise ValueError("no positions list")
                    for row in rows:
                        sym = str((row or {}).get("symbol") or "").upper()
                        if not sym:
                            raise ValueError("position without symbol")
                        if sym in holdings:
                            raise ValueError(f"symbol {sym} appears twice in the positions")
                        avg = _pos(row.get("average_buy_price"))
                        if avg is None:
                            avg = _pos(row.get("average_cost"))
                        holdings[sym] = Holding(
                            qty=_num(row.get("quantity")),
                            sellable=_num(row.get("shares_available_for_sells")),
                            avg_cost=avg,
                            intraday_qty=_num(row.get("intraday_quantity")),
                            intraday_avg_cost=_pos(row.get("intraday_average_buy_price")),
                        )
            except Exception as exc:  # unreadable → unknown, never "holds nothing"
                logger.warning("agentic_preflight: positions unreadable (%s)", exc)
                holdings = None
        return cls(total_value=total, equity_value=equity, buying_power=bp, positions=holdings,
                   previous_close_value=prev_close, previous_close_field=prev_field)


@dataclass(frozen=True)
class Quote:
    bid: Optional[float]
    ask: Optional[float]
    last: Optional[float]
    as_of: Optional[str]
    # Robinhood's ``adjusted_previous_close`` (split-safe), else ``previous_close``.
    previous_close: Optional[float] = None

    def price_for(self, side: str) -> Optional[float]:
        """BUY prices off the ask, SELL off the bid (the conservative side), else last."""
        if side == "buy":
            return self.ask or self.last
        return self.bid or self.last


def _quote_pages(payload: Any) -> List[Any]:
    """``get_equity_quotes`` saved as one response, a list of page responses
    (``{"data": {"results": [...]}}``, what ``agentic_inputs assemble`` writes
    for 2+ calls), or a list of bare payloads (``{"results": [...]}``). A list
    whose elements aren't all pages is ONE page of bare rows."""
    if isinstance(payload, list) and payload and all(
            isinstance(p, Mapping) and ("data" in p or isinstance(p.get("results"), list)) for p in payload):
        return [_unwrap(p) for p in payload]
    return [_unwrap(payload)]


def quotes_from_mcp(payload: Any) -> Dict[str, Quote]:
    """Parse ``get_equity_quotes`` output (one response or a list of pages, see
    :func:`_quote_pages`). Halted / never-traded / unpriced rows are dropped.

    A symbol on several pages (or rows) keeps its FRESHEST row by quote
    timestamp (:func:`_freshest_ts`); a row with no timestamp loses to one with
    a timestamp, and a tie goes to the later row (pages are saved oldest
    capture first). The freshest row decides even when it is halted: a newer
    "halted" drops the symbol rather than keep an older active price.
    """
    best: Dict[str, Tuple[Optional[datetime], Optional[Quote]]] = {}
    for data in _quote_pages(payload):
        rows = data.get("results") if isinstance(data, Mapping) else data
        if not isinstance(rows, list):
            continue
        for row in rows:
            q = row.get("quote", row) if isinstance(row, Mapping) else None
            if not isinstance(q, Mapping):
                continue
            sym = str(q.get("symbol") or "").upper()
            if not sym:
                continue
            as_of = _freshest_ts(q)
            ts = _parse_dt(as_of)
            quote: Optional[Quote] = None   # None = halted / never traded
            if q.get("state") in (None, "active") and q.get("has_traded") is not False:
                prev = _pos(q.get("adjusted_previous_close"))
                if prev is None:
                    prev = _pos(q.get("previous_close"))
                quote = Quote(bid=_pos(q.get("bid_price")), ask=_pos(q.get("ask_price")),
                              last=_pos(q.get("last_trade_price")),
                              as_of=as_of, previous_close=prev)
                if not (quote.bid or quote.ask or quote.last):
                    continue   # an unpriced active row says nothing; it never displaces a priced one
            prior = best.get(sym)
            if prior is not None and prior[0] is not None and (ts is None or ts < prior[0]):
                continue
            best[sym] = (ts, quote)
    return {sym: quote for sym, (_, quote) in best.items() if quote is not None}


# Robinhood quote timestamp fields. ``venue_last_trade_time`` alone goes stale
# on a thinly traded name while its bid/ask keep updating, so the quote's age
# is its FRESHEST real timestamp. Unparseable values are ignored, never guessed.
_QUOTE_TS_FIELDS = ("updated_at", "venue_last_trade_time", "venue_bid_time", "venue_ask_time")


def _freshest_ts(q: Mapping[str, Any]) -> Optional[str]:
    best: Optional[Tuple[datetime, str]] = None
    for key in _QUOTE_TS_FIELDS:
        raw = q.get(key)
        dt = _parse_dt(raw)
        if dt is not None and (best is None or dt > best[0]):
            best = (dt, str(raw))
    return best[1] if best else None


# --- Trade approvals -----------------------------------------------------------

#: Keys a get_trade_approvals page may carry its item list under.
_APPROVAL_LIST_KEYS = ("approvals", "results")
#: States after which an approval request no longer blocks or holds money
#: (approved → it became a real order, which Robinhood's buying power already
#: reflects). Anything NOT here, including a missing or unrecognized state,
#: counts as pending (fail closed).
_APPROVAL_TERMINAL_STATES = frozenset({
    "approved", "auto_approved", "declined", "denied", "rejected", "expired",
    "cancelled", "canceled", "filled", "executed", "completed", "failed",
})
_APPROVAL_NESTED_KEYS = ("order", "equity_order", "trade", "details")
#: Dollar-amount fields looked for on an approval item (undocumented shape).
#: A bare ``amount`` key is deliberately NOT read: it could be a share count,
#: and reading shares as dollars would UNDER-reserve (fail open).
_APPROVAL_AMOUNT_KEYS = ("dollar_amount", "notional", "est_notional", "estimated_notional",
                         "estimated_total", "estimated_cost", "total_notional")


@dataclass(frozen=True)
class PendingApproval:
    """One still-pending approval request, tied to a symbol and side.

    ``notional`` is the request's dollar amount when the item (or, in the CLI,
    the placed ledger) states it; ``None`` = unknown — never 0.0.
    """
    symbol: str
    side: str
    notional: Optional[float] = None
    approval_id: Optional[str] = None
    state: Optional[str] = None
    # Order ids / ref_ids known to belong to this request (from the approval
    # item, or the placed-ledger record matched by approval_id). Used only to
    # recognise the same request in the open-orders list, so it is reserved once.
    linked_ids: Tuple[str, ...] = ()


@dataclass(frozen=True)
class ApprovalsRead:
    """Parsed ``get_trade_approvals``. ``readable=False`` means some page had
    no recognizable approvals list: pending approvals are UNKNOWN (the caller
    blocks the run with :data:`APPROVALS_UNREADABLE`)."""
    pending: Tuple[PendingApproval, ...]
    unidentified: int
    readable: bool
    n_terminal: int = 0


def _normalise_state(raw: Any) -> Optional[str]:
    if raw is None or raw == "":
        return None
    s = str(raw).strip().lower().replace("-", "_").replace(" ", "_")
    for prefix in ("trade_approval_state_", "approval_state_", "state_", "status_"):
        if s.startswith(prefix):
            s = s[len(prefix):]
            break
    return "auto_approved" if s == "autoapproved" else s


def read_approvals(payload: Any) -> ApprovalsRead:
    """Parse ``get_trade_approvals`` output, failing CLOSED on an unreadable shape.

    Every page must be a mapping with a list under ``approvals`` or
    ``results``; otherwise (an error dict, ``null``, an unknown key) the result
    is ``readable=False`` and nothing is treated as known. Items in a terminal
    state (:data:`_APPROVAL_TERMINAL_STATES`) are skipped; an item with no
    recognizable state stays pending. An item that can't be tied to a symbol
    and side is COUNTED as unidentified, never ignored.
    """
    pages = _pages(payload)
    pending: List[PendingApproval] = []
    unidentified = 0
    terminal = 0
    readable = bool(pages)
    for page in pages:
        items = None
        if isinstance(page, Mapping):
            for key in _APPROVAL_LIST_KEYS:
                if isinstance(page.get(key), list):
                    items = page[key]
                    break
        if items is None:
            readable = False
            continue
        for item in items:
            state = _approval_state(item)
            if state in _APPROVAL_TERMINAL_STATES:
                terminal += 1
                continue
            sym, side = _approval_symbol_side(item)
            if sym and side:
                aid = (item.get("approval_id") or item.get("id")) if isinstance(item, Mapping) else None
                pending.append(PendingApproval(sym, side, _approval_amount(item),
                                               str(aid) if aid else None, state,
                                               _approval_linked_ids(item)))
            else:
                unidentified += 1
    if not readable:
        logger.warning("agentic_preflight: get_trade_approvals payload has no approvals list; "
                       "pending approvals unknown (run blocked)")
        return ApprovalsRead(pending=(), unidentified=0, readable=False, n_terminal=0)
    return ApprovalsRead(pending=tuple(pending), unidentified=unidentified, readable=True,
                         n_terminal=terminal)


def approvals_from_mcp(payload: Any) -> Tuple[List[Tuple[str, str]], int]:
    """Back-compat view of :func:`read_approvals`: ``([(SYMBOL, side)], n_unidentified)``.

    Fails closed for 2-tuple callers too: an unreadable payload is reported as
    one unidentified approval (→ ``pending_approval_unidentified`` blocker),
    never as ``([], 0)`` = "nothing pending". New callers should use
    :func:`read_approvals`, which names the cause (``approvals_unreadable``)
    and carries each request's dollar amount.
    """
    r = read_approvals(payload)
    if not r.readable:
        return [], 1
    return [(p.symbol, p.side) for p in r.pending], r.unidentified


def _approval_candidates(item: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    return [item] + [v for k, v in item.items() if isinstance(v, Mapping) and k in _APPROVAL_NESTED_KEYS]


def _approval_state(item: Any) -> Optional[str]:
    if not isinstance(item, Mapping):
        return None
    for c in _approval_candidates(item):
        for key in ("state", "status", "approval_state"):
            st_ = _normalise_state(c.get(key))
            if st_:
                return st_
    return None


def _money(x: Any) -> Optional[float]:
    """A positive dollar figure from ``"12.3"`` / ``12.3`` / ``{"amount": "12.3"}``."""
    if isinstance(x, Mapping):
        x = x.get("amount")
    return _pos(x)


def _approval_amount(item: Any) -> Optional[float]:
    """The request's dollar amount if the item states one, else ``None``.

    An explicit dollar field wins; otherwise ``quantity × price`` when the item
    itself carries both (a limit/stated price, not a quote we looked up)."""
    if not isinstance(item, Mapping):
        return None
    cands = _approval_candidates(item)
    for c in cands:
        for key in _APPROVAL_AMOUNT_KEYS:
            v = _money(c.get(key))
            if v is not None:
                return v
    for c in cands:
        qty = _pos(c.get("quantity") if c.get("quantity") is not None else c.get("qty"))
        price = _money(c.get("limit_price") if c.get("limit_price") is not None else c.get("price"))
        if qty is not None and price is not None:
            return qty * price
    return None


def _approval_symbol_side(item: Any) -> Tuple[Optional[str], Optional[str]]:
    if not isinstance(item, Mapping):
        return None, None
    sym = side = None
    for c in _approval_candidates(item):
        sym = sym or (str(c.get("symbol")).upper() if c.get("symbol") else None)
        raw_side = c.get("side")
        if raw_side and not side:
            s = str(raw_side).lower().replace("side_", "")
            side = s if s in ("buy", "sell") else None
    return sym, side


def _approval_linked_ids(item: Any) -> Tuple[str, ...]:
    """Order ids / ref_ids an approval item names (never its own approval id)."""
    if not isinstance(item, Mapping):
        return ()
    out: List[str] = []
    for c in _approval_candidates(item):
        keys = ("order_id", "ref_id") if c is item else ("id", "order_id", "ref_id")
        for key in keys:
            if c.get(key):
                out.append(str(c[key]))
    return tuple(dict.fromkeys(out))


def _as_pending(x: Any) -> Optional[PendingApproval]:
    """Accept a :class:`PendingApproval`, ``(sym, side)`` or ``(sym, side, notional)``."""
    if isinstance(x, PendingApproval):
        return PendingApproval(x.symbol.upper(), x.side.lower(), _pos(x.notional), x.approval_id, x.state,
                               tuple(x.linked_ids))
    if isinstance(x, (tuple, list)) and len(x) >= 2:
        return PendingApproval(str(x[0]).upper(), str(x[1]).lower(), _pos(x[2]) if len(x) > 2 else None)
    return None


# --- Recent declines (veto 4) ----------------------------------------------------

#: Approval states that mean the operator said no. ``expired`` / ``rejected``
#: are not the operator's decision and do not start a cooldown.
_DECLINED_STATES = frozenset({"declined", "denied"})
#: Timestamp fields looked for on a declined approval item. The LATEST one is
#: used (a creation time is earlier than the decline, so it would only shorten
#: the cooldown — the latest real timestamp never does).
_DECLINE_TS_KEYS = ("declined_at", "decided_at", "resolved_at", "updated_at", "created_at")


def recent_declines_from(events: Iterable[Mapping[str, Any]] = (),
                         approvals_payload: Any = None) -> List[Tuple[str, str, datetime]]:
    """``[(SYMBOL, side, ts)]`` for every recorded decline.

    Sources: the approvals ledger (``receipts_store.read_approval_events`` rows
    with ``state == "declined"``; ``ts`` is when the decline was observed, never
    earlier than the decline itself) and the saved ``get_trade_approvals``
    payload's declined items that carry a timestamp. An item without a
    parseable timestamp, symbol or side is skipped — it can't be placed in time.
    Never raises.
    """
    out: List[Tuple[str, str, datetime]] = []
    for ev in events or ():
        try:
            if not isinstance(ev, Mapping) or _normalise_state(ev.get("state")) not in _DECLINED_STATES:
                continue
            sym = str(ev.get("symbol") or "").upper()
            side = str(ev.get("side") or "").lower()
            ts = _parse_dt(ev.get("ts"))
            if sym and side in ("buy", "sell") and ts is not None:
                out.append((sym, side, ts))
        except Exception:  # noqa: BLE001 -- one bad row never breaks the read
            continue
    if approvals_payload is not None:
        for page in _pages(approvals_payload):
            items: Any = None
            if isinstance(page, Mapping):
                items = next((page[k] for k in _APPROVAL_LIST_KEYS if isinstance(page.get(k), list)), None)
            for item in items or []:
                if _approval_state(item) not in _DECLINED_STATES:
                    continue
                sym, side = _approval_symbol_side(item)
                stamps = [dt for c in _approval_candidates(item) for k in _DECLINE_TS_KEYS
                          for dt in (_parse_dt(c.get(k)),) if dt is not None]
                if sym and side and stamps:
                    out.append((sym, side, max(stamps)))
    return out


# --- Open equity orders (veto 3) -------------------------------------------------

#: Robinhood equity-order states that can still buy shares.
_OPEN_ORDER_STATES = frozenset({"queued", "unconfirmed", "confirmed", "partially_filled"})
#: States that can't. Anything in neither set (a missing or new state, e.g.
#: ``pending_cancel``) is treated as OPEN — fail closed.
_CLOSED_ORDER_STATES = frozenset({"filled", "cancelled", "canceled", "rejected", "failed",
                                  "expired", "voided", "deleted"})
_ORDER_LIST_KEYS = ("orders", "results")


@dataclass(frozen=True)
class OpenOrder:
    """One not-finished equity order that may buy shares (side buy or unknown).

    ``symbol``/``side`` None = can't be tied to a ticker / direction (the
    preflight then treats the open BUY amount as unknown). ``remaining_qty``
    is ``quantity − cumulative_quantity``; ``limit_price`` is set only for a
    limit-type order; ``stated_price`` is the order's own ``price`` field (a
    market order's collar), used only when no quote is available.
    """
    symbol: Optional[str]
    side: Optional[str]
    state: Optional[str]
    remaining_qty: Optional[float]
    limit_price: Optional[float] = None
    stated_price: Optional[float] = None
    dollar_amount: Optional[float] = None
    order_id: Optional[str] = None
    ref_id: Optional[str] = None


@dataclass(frozen=True)
class OpenOrdersRead:
    """Parsed ``get_equity_orders``. ``readable=False`` = the open orders are
    unknown, and every BUY is vetoed :data:`OPEN_ORDERS_UNAVAILABLE`."""
    orders: Tuple[OpenOrder, ...]
    readable: bool
    n_closed: int = 0


def _order_state(raw: Any) -> Optional[str]:
    s = _normalise_state(raw)
    if s and s.startswith("order_state_"):
        s = s[len("order_state_"):]
    return s


def read_open_orders(payload: Any) -> OpenOrdersRead:
    """Parse raw ``get_equity_orders`` output (one response or a list of pages).

    Every page must carry a list under ``orders`` / ``results`` (or be a bare
    list), else the read is unreadable. Finished orders
    (:data:`_CLOSED_ORDER_STATES`) and SELLs are dropped; everything else is an
    :class:`OpenOrder`. An order with nothing left to buy (remaining ≤ 0) is
    dropped too. Never raises.
    """
    if payload is None:
        return OpenOrdersRead((), False)
    try:
        pages = _pages(payload)
        orders: List[OpenOrder] = []
        closed = 0
        for page in pages:
            rows: Any = None
            if isinstance(page, list):
                rows = page
            elif isinstance(page, Mapping):
                rows = next((page[k] for k in _ORDER_LIST_KEYS if isinstance(page.get(k), list)), None)
            if rows is None:
                logger.warning("agentic_preflight: get_equity_orders page has no orders list; "
                               "open orders unknown (every BUY vetoed)")
                return OpenOrdersRead((), False)
            for row in rows:
                if not isinstance(row, Mapping):
                    return OpenOrdersRead((), False)
                state = _order_state(row.get("state"))
                if state in _CLOSED_ORDER_STATES:
                    closed += 1
                    continue
                raw_side = str(row.get("side") or "").lower().replace("side_", "")
                side = raw_side if raw_side in ("buy", "sell") else None
                if side == "sell":
                    continue
                qty = _pos(row.get("quantity"))
                cum = _num(row.get("cumulative_quantity"))
                remaining = None if qty is None else qty - (cum if cum is not None and cum > 0 else 0.0)
                dollars = _money(row.get("dollar_based_amount"))
                if remaining is not None and remaining <= _EPS:
                    continue
                otype = str(row.get("type") or row.get("order_type") or "").lower()
                limit = _money(row.get("limit_price"))
                if limit is None and "limit" in otype:
                    limit = _money(row.get("price"))
                sym = str(row.get("symbol") or "").strip().upper() or None
                orders.append(OpenOrder(
                    symbol=sym, side=side, state=state, remaining_qty=remaining,
                    limit_price=limit, stated_price=_money(row.get("price")),
                    dollar_amount=dollars if remaining is None else None,
                    order_id=str(row["id"]) if row.get("id") else None,
                    ref_id=str(row["ref_id"]) if row.get("ref_id") else None))
        return OpenOrdersRead(tuple(orders), True, closed)
    except Exception as exc:  # noqa: BLE001 -- unreadable → unknown, never "nothing open"
        logger.warning("agentic_preflight: open orders unreadable (%s)", exc)
        return OpenOrdersRead((), False)


def _open_order_notional(o: OpenOrder, quotes: Mapping[str, Quote]) -> Optional[float]:
    """Dollars an open BUY can still spend: remaining × limit price, else ×
    this cycle's ask (else last), else × the order's own stated price; a
    dollar-based order with no share count → its dollar amount. ``None`` when
    unknown (the caller fails closed)."""
    if o.remaining_qty is None:
        return o.dollar_amount
    q = quotes.get(o.symbol or "")
    price = o.limit_price or (q.price_for("buy") if q is not None else None) or o.stated_price
    return o.remaining_qty * price if price is not None else None


# --- Buy zone (veto 2) ------------------------------------------------------------

_NUM_PAT = r"(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
# "$a - $b" with -, en/em dash or "to"; the first number must not follow a
# minus sign / digit / dot (so "$-5.00 - $10.00" is not read as 5..10).
_RANGE_RE = re.compile(r"(?<![\d.,\-])" + _NUM_PAT + r"\s*(?:-|\u2013|\u2014|to)\s*\$?\s*" + _NUM_PAT,
                       re.IGNORECASE)


def parse_buy_range(raw: Any) -> Optional[Tuple[float, float]]:
    """``(low, high)`` from the advisory's ``buy_range`` string, else None.

    The strategy engine writes ``"Buy Zone: $10.00 - $10.50"`` (or ``"Hold
    Range: …"``); ``"10-10.5"``, ``"$1,234.50 – $1,300"`` and ``"a to b"``
    parse too. Exactly one range must be present, both ends positive and
    low ≤ high; anything else (``"Trim @ $x | Stop @ $y"``, two ranges, garbage)
    is None — never a guessed band.
    """
    if not isinstance(raw, str):
        return None
    matches = _RANGE_RE.findall(raw)
    if len(matches) != 1:
        return None
    lo, hi = (_pos(m.replace(",", "")) for m in matches[0])
    if lo is None or hi is None or lo > hi:
        return None
    return lo, hi


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------

def gate_block_check_names(intent: Mapping[str, Any]) -> Set[str]:
    """The daemon risk-gate checks named in ``intent``'s ``gate_reasons``. Pure.

    A name is the text before the first ``:`` of an entry (the queue builder
    writes ``"<check_name>: <reason>"``); :data:`NON_RISK_GATE_REASONS` are
    left out. Empty when none is readable (never guessed).
    """
    reasons = intent.get("gate_reasons") if isinstance(intent, Mapping) else None
    names: Set[str] = set()
    if isinstance(reasons, (list, tuple)):
        for r in reasons:
            name = str(r).split(":", 1)[0].strip() if r is not None else ""
            if name and name not in NON_RISK_GATE_REASONS:
                names.add(name)
    return names


def rehearsal_waivable(intent: Mapping[str, Any]) -> bool:
    """True when ``intent`` failed the daemon's risk gate ONLY on checks a
    burn-in rehearsal may waive (:data:`REHEARSAL_WAIVABLE_GATE_CHECKS`). Pure.

    Fail closed: a gate-allowed intent, or a blocked one with no readable
    check name, is not waivable.
    """
    if not isinstance(intent, Mapping) or intent.get("gate_allowed") is True:
        return False
    names = gate_block_check_names(intent)
    return bool(names) and names <= REHEARSAL_WAIVABLE_GATE_CHECKS


def covered_verdicts(preflight_doc: Optional[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    """The verdicts the rest of the cycle works on (research, theses, the Trader). Pure.

    Normally the ``passed`` ones. In a burn-in rehearsal (the document's
    top-level ``rehearsal`` is ``True``) the ``rehearsal_selected`` ones
    instead: they are researched and previewed like passed orders and never
    placed (their ``passed`` and ``placeable`` stay False). An unreadable
    document covers nothing.
    """
    if not isinstance(preflight_doc, Mapping) or not isinstance(preflight_doc.get("verdicts"), list):
        return []
    key = "rehearsal_selected" if preflight_doc.get("rehearsal") is True else "passed"
    return [v for v in preflight_doc["verdicts"] if isinstance(v, Mapping) and v.get(key) is True]


@dataclass
class IntentVerdict:
    client_order_id: str
    symbol: str
    side: str
    conviction: Optional[float]
    passed: bool = False
    placeable: bool = False
    reasons: List[str] = field(default_factory=list)
    qty: Optional[float] = None
    order_type: Optional[str] = None
    limit_price: Optional[float] = None
    ref_price: Optional[float] = None
    # The side's live quote before any limit padding (``Quote.price_for``: ask
    # for a BUY, bid for a SELL, else last); None when the quote has none.
    # agentic_review measures fill slippage against it, not the padded limit.
    quote_price: Optional[float] = None
    quote_as_of: Optional[str] = None
    est_notional: Optional[float] = None
    target_notional: Optional[float] = None
    exit_kind: Optional[str] = None
    # Measurement only (finding #10) — never a veto. None = unmeasurable.
    spread_bps: Optional[float] = None          # (ask - bid) / mid, basis points
    quote_age_s: Optional[float] = None         # now - quote_as_of, seconds
    drift_vs_signal_pct: Optional[float] = None  # side price vs context.decision_price, percent
    # Trade-quality fields (additive). ``strategy`` = the intent's
    # ``strategy_id``, else ``strategy`` (None when absent) — agentic_review
    # buckets outcomes by it. ``sector`` = queue ``symbol_sectors`` entry.
    # ``buy_zone_high`` = top of the parsed ``context.buy_range``;
    # ``above_buy_zone`` = the ask is above it (measurement only, never a veto).
    strategy: Optional[str] = None
    sector: Optional[str] = None
    buy_zone_high: Optional[float] = None
    above_buy_zone: Optional[bool] = None
    # The intent's decision-time ``context.regime`` (None when absent). Set and
    # serialised ONLY when the opt-in regime re-check ran: with it off,
    # ``PreflightReport.to_dict()`` drops the key so preflight.json is exactly
    # the pre-2026-11-16 output (golden test in
    # tests/test_agentic_preflight_regime_check.py).
    regime_at_decision: Optional[str] = None
    # Burn-in rehearsal only (serialised only when the report is a rehearsal,
    # so a normal preflight.json keeps its exact shape): the vetoes the
    # rehearsal waived (GATE_BLOCKED for an hmm_regime-only block, the REGIME_*
    # reasons), and whether the intent survived every OTHER check. A rehearsal
    # verdict is never ``passed`` nor ``placeable``.
    rehearsal_waived: List[str] = field(default_factory=list)
    rehearsal_selected: bool = False


@dataclass(frozen=True)
class RegimeNow:
    """The live regime reading the preflight re-checks BUYs against.

    ``hmm_risk_on_probability`` is the HMM's probability of the risk-ON state
    (risk-off = 1 - it); ``market_regime`` is ``MacroEconomicDTO.market_regime``,
    None when the macro data behind it was unavailable (its fail-closed
    "RECESSION" is not a measurement). Either None vetoes every BUY.
    """
    hmm_risk_on_probability: Optional[float]
    market_regime: Optional[str]
    # Wall-clock time the reading was TAKEN (not what it describes).
    as_of: Optional[str] = None
    source: Optional[str] = None
    error: Optional[str] = None
    # ISO trading date of the last SPY bar the HMM was fitted on
    # (``MacroEconomicDTO.hmm_data_as_of``); None = unknown. Read by
    # :func:`regime_level_reasons`' staleness veto. Last field, with a default,
    # so existing positional/keyword constructions are unchanged; it flows
    # through ``_live_regime_now``'s field-by-field rebuild like every field.
    data_as_of: Optional[str] = None


def _probability(x: Any) -> Optional[float]:
    """A finite probability in [0, 1], or None (outside the range is not a probability)."""
    v = _num(x)
    return v if v is not None and 0.0 <= v <= 1.0 else None


def _regime_label(x: Any) -> Optional[str]:
    """A known :data:`REGIME_RANK` label (case/space-normalised), or None."""
    if not isinstance(x, str):
        return None
    label = " ".join(x.split()).upper()
    return label if label in REGIME_RANK else None


def _bar_date(x: Any) -> Optional[date]:
    """A trading date from ``"YYYY-MM-DD"``, a date, or a timestamp (taken in
    US/Eastern); None when unparseable. Never raises."""
    if isinstance(x, datetime):
        return _et_date(x if x.tzinfo else x.replace(tzinfo=timezone.utc))
    if isinstance(x, date):
        return x
    if not isinstance(x, str) or not x.strip():
        return None
    text = x.strip()
    try:
        return date.fromisoformat(text)          # a plain date: already a trading day
    except ValueError:
        pass
    dt = _parse_dt(text)
    return _et_date(dt) if dt is not None else None


def _et_date(dt: datetime) -> date:
    """*dt*'s calendar date in America/New_York (UTC's if the zone is unavailable)."""
    try:
        from zoneinfo import ZoneInfo
        return dt.astimezone(ZoneInfo("America/New_York")).date()
    except Exception:  # noqa: BLE001 -- no tz database: UTC is the honest fallback
        return dt.astimezone(timezone.utc).date()


def regime_data_age_days(data_as_of: Any, now: Optional[datetime] = None) -> Optional[int]:
    """Calendar days from the reading's last SPY bar (``data_as_of``) to *now*'s
    US/Eastern date; None when the date is missing, unparseable or in the future."""
    bar = _bar_date(data_as_of)
    if bar is None:
        return None
    now = now if now is not None else datetime.now(timezone.utc)
    age = (_et_date(now if now.tzinfo else now.replace(tzinfo=timezone.utc)) - bar).days
    return age if age >= 0 else None


def regime_size_down_mode() -> bool:
    """True when ``settings.HMM_REGIME_GATE_MODE == "size_down"`` (the default since
    2026-11-23): a high HMM risk-off reading sizes BUYs down instead of vetoing them.
    Unreadable settings → False (the stricter "block" behavior: fail closed)."""
    try:
        from settings import settings
        return getattr(settings, "HMM_REGIME_GATE_MODE", "block") == "size_down"
    except Exception as exc:  # noqa: BLE001
        logger.error("agentic_preflight: HMM_REGIME_GATE_MODE unreadable (%s); "
                     "treated as 'block'", exc)
        return False


def regime_level_reasons(regime_now: RegimeNow, block_threshold: Optional[float], *,
                         now: Optional[datetime] = None,
                         max_data_age_days: int = REGIME_DATA_MAX_AGE_DAYS,
                         size_down: Optional[bool] = None) -> List[str]:
    """BUY vetoes from the live HMM reading alone (no decision context).

    Same comparison as ``PreTradeRiskGate.hmm_regime_check`` (strict ``>``), but
    an unavailable probability or threshold vetoes (:data:`REGIME_UNAVAILABLE`)
    where the daemon's gate skips the check. A usable probability also vetoes,
    fail closed, when the SPY bars it was fitted on end more than
    ``max_data_age_days`` before *now* (:data:`REGIME_DATA_STALE`) or their end
    date is unknown (:data:`REGIME_DATA_AGE_UNKNOWN`): an old reading labelled
    with today's wall clock is not today's regime. *now* defaults to the wall
    clock.

    Bear-regime size-down (``size_down``; None reads
    :func:`regime_size_down_mode`): a risk-off reading above the threshold is
    not a veto, because the daemon already sized the BUY down by the regime
    multiplier and its own ``hmm_regime`` check passed it. Every fail-closed
    reason (unavailable, stale, age unknown) still applies, and so do the flip
    checks in :func:`regime_flip_reasons`.
    """
    if size_down is None:
        size_down = regime_size_down_mode()
    p_now = _probability(regime_now.hmm_risk_on_probability)
    thr = _num(block_threshold)
    if p_now is None or thr is None:
        return [REGIME_UNAVAILABLE]
    reasons = [REGIME_RISK_OFF] if (not size_down and (1.0 - p_now) > thr) else []
    age = regime_data_age_days(getattr(regime_now, "data_as_of", None), now)
    if age is None:
        reasons.append(REGIME_DATA_AGE_UNKNOWN)
    elif age > max_data_age_days:
        reasons.append(REGIME_DATA_STALE)
    return reasons


def regime_flip_reasons(context: Any, regime_now: RegimeNow,
                        flip_threshold: Optional[float]) -> List[str]:
    """BUY vetoes from a regime move since the intent was queued.

    Flipped (:data:`REGIME_FLIPPED_RISK_OFF`) when the live ``market_regime``
    ranks more risk-off than the intent's ``context.regime``, or, when the
    context carries a decision-time ``hmm_risk_on_probability`` (the queue does
    not write one today), when that probability was at or above
    ``flip_threshold`` and the live one is below it. Unverifiable
    (:data:`REGIME_FLIP_UNVERIFIABLE`) when either label is missing or unknown.
    """
    ctx = context if isinstance(context, Mapping) else {}
    reasons: List[str] = []
    then_label = _regime_label(ctx.get("regime"))
    now_label = _regime_label(regime_now.market_regime)
    if then_label is None or now_label is None:
        reasons.append(REGIME_FLIP_UNVERIFIABLE)
    elif REGIME_RANK[now_label] > REGIME_RANK[then_label]:
        reasons.append(REGIME_FLIPPED_RISK_OFF)
    p_then = _probability(ctx.get("hmm_risk_on_probability"))
    if p_then is not None:
        p_now = _probability(regime_now.hmm_risk_on_probability)
        flip = _num(flip_threshold)
        if p_now is None or flip is None:
            reasons.append(REGIME_UNAVAILABLE)
        elif p_then >= flip and p_now < flip:
            reasons.append(REGIME_FLIPPED_RISK_OFF)
    return list(dict.fromkeys(reasons))


def regime_veto_reasons(context: Any, regime_now: RegimeNow, *,
                        block_threshold: Optional[float],
                        flip_threshold: Optional[float],
                        now: Optional[datetime] = None,
                        size_down: Optional[bool] = None) -> List[str]:
    """Every regime veto for one BUY: :func:`regime_level_reasons` + :func:`regime_flip_reasons`."""
    return list(dict.fromkeys(regime_level_reasons(regime_now, block_threshold, now=now,
                                                   size_down=size_down)
                              + regime_flip_reasons(context, regime_now, flip_threshold)))


@dataclass
class PreflightReport:
    queue_generated_at: Optional[str]
    mode: str
    evaluated_at: str
    run_blockers: List[str]
    verdicts: List[IntentVerdict]
    limits: Dict[str, Any]
    # Burn-in rehearsal run (see the module header). Serialised only when True.
    rehearsal: bool = False

    @property
    def n_passed(self) -> int:
        return sum(1 for v in self.verdicts if v.passed)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        if "regime_check_enabled" not in self.limits:
            # Regime re-check off: keep the pre-change verdict shape exactly.
            for v in d["verdicts"]:
                v.pop("regime_at_decision", None)
        if self.rehearsal:
            d["n_rehearsal_selected"] = sum(1 for v in self.verdicts if v.rehearsal_selected)
        else:
            # Not a rehearsal: no rehearsal keys at all (the pre-change shape).
            d.pop("rehearsal", None)
            for v in d["verdicts"]:
                v.pop("rehearsal_waived", None)
                v.pop("rehearsal_selected", None)
        d["n_intents"] = len(self.verdicts)
        d["n_passed"] = self.n_passed
        return d


# ---------------------------------------------------------------------------
# The preflight
# ---------------------------------------------------------------------------

def _settings_default(name: str) -> Optional[float]:
    try:
        from settings import settings  # local import — keep the module import-light
        return _num(getattr(settings, name))
    except Exception as exc:
        logger.warning("agentic_preflight: settings.%s unavailable (%s)", name, exc)
        return None


def portfolio_heat(account: AccountState, quotes: Mapping[str, Quote]) -> Optional[float]:
    """Adverse open P&L on the live account as a fraction of its total value.

    The same measure as ``PreTradeRiskGate.portfolio_heat_check``: the sum of
    the losses on losing positions (winners don't offset), divided by account
    value. Priced off the last trade, else the bid. ``0.0`` when the account
    holds nothing. ``None`` (unmeasurable, the caller vetoes) when the
    positions or the account value can't be read, or any held position with
    shares lacks a cost basis or a quote. A heat computed over only some
    positions would understate it, so a single gap makes it unknown.
    """
    if account.positions is None:
        return None
    adverse = 0.0
    for sym, h in account.positions.items():
        if h.qty is None:
            return None
        if h.qty <= _EPS:
            continue
        q = quotes.get(sym)
        price = (q.last or q.bid) if q is not None else None
        if h.avg_cost is None or price is None:
            return None
        adverse += max(0.0, (h.avg_cost - price) * h.qty)
    if adverse <= 0.0:
        return 0.0
    if account.total_value is None or account.total_value <= 0:
        return None
    return adverse / account.total_value


#: ``limits["daily_pnl_source"]`` values: which basis :func:`daily_pnl` used.
DAILY_PNL_FROM_PORTFOLIO = "portfolio_previous_close"
DAILY_PNL_FROM_POSITIONS = "positions_vs_previous_close"


def daily_pnl(account: AccountState, quotes: Mapping[str, Quote]) -> Tuple[Optional[float], Optional[str]]:
    """The Agentic account's day P&L in percent, and the basis used (veto 6).

    Preferred — :data:`DAILY_PNL_FROM_PORTFOLIO` (NOT returned by the
    current MCP ``get_portfolio``, so in practice the fallback below is what
    runs; kept for when Robinhood adds the field): the portfolio's own day
    change, ``(total_value − previous_close_value) / previous_close_value ×
    100``. Like is compared with like: Robinhood's ``*equity_previous_close``
    is the account's total equity (cash + positions) at the close, the same
    quantity as ``total_value`` (``equity_value`` is positions only, so a
    cash-funded buy would read as a gain). Total-vs-total marks shares bought
    today at their fill (cash out = cost in) and keeps today's realized P&L
    from positions already sold. Disclosed limit: a deposit or withdrawal made
    today moves the total too and shows as P&L (a withdrawal can trip the
    veto; a deposit can mask a loss), unless Robinhood's ``adjusted_`` field
    already nets it out.

    Fallback — :data:`DAILY_PNL_FROM_POSITIONS` (no usable previous-close
    field, or one below the ``1e-12`` degenerate guard, or no total value to
    compare it with — today, always): :func:`daily_pnl_pct_from_positions`,
    which marks overnight shares vs the previous close and today's shares vs
    their intraday cost; today's realized P&L is missing — an estimate,
    recorded as such.

    ``(None, None)`` when neither basis can be measured (the caller vetoes BUYs).
    """
    pct, source, _ = _daily_pnl_detail(account, quotes)
    return pct, source


def _daily_pnl_detail(account: AccountState, quotes: Mapping[str, Quote]
                      ) -> Tuple[Optional[float], Optional[str], Optional[bool]]:
    """:func:`daily_pnl` plus ``intraday_known`` from the same single pass over
    the positions: ``(pct, source, intraday_known)``. ``intraday_known`` is
    only meaningful for :data:`DAILY_PNL_FROM_POSITIONS` (else ``None``)."""
    prev, total = account.previous_close_value, account.total_value
    if prev is not None and total is not None and prev >= _DEGENERATE:
        return (total - prev) / prev * 100.0, DAILY_PNL_FROM_PORTFOLIO, None
    est, intraday_known = _positions_day_pnl(account, quotes)
    if est is None:
        return None, None, None
    return est, DAILY_PNL_FROM_POSITIONS, intraday_known


def daily_pnl_pct(account: AccountState, quotes: Mapping[str, Quote]) -> Optional[float]:
    """:func:`daily_pnl`'s percentage alone (``None`` = unmeasurable)."""
    return daily_pnl(account, quotes)[0]


def _intraday_cost(h: Holding, q: Quote) -> Optional[float]:
    """Per-share cost of the shares bought today: ``intraday_avg_cost`` if
    reported; else, when the whole position was bought today, ``avg_cost``;
    else ``max(avg_cost, previous_close)`` — the higher basis gives the larger
    loss, so the loss veto can't fail open. ``None`` when that needs a missing
    value."""
    if h.intraday_avg_cost is not None:
        return h.intraday_avg_cost
    if h.qty is not None and h.intraday_qty is not None and abs(h.qty - h.intraday_qty) <= _EPS:
        return h.avg_cost
    if h.avg_cost is None or q.previous_close is None:
        return None
    return max(h.avg_cost, q.previous_close)


def _positions_day_pnl(account: AccountState, quotes: Mapping[str, Quote]
                       ) -> Tuple[Optional[float], Optional[bool]]:
    """``(pct, intraday_known)`` for :func:`daily_pnl_pct_from_positions`;
    ``intraday_known`` = every held position carried ``intraday_quantity``
    (``None`` when the P&L is unmeasurable)."""
    if account.positions is None or account.total_value is None or account.total_value < _DEGENERATE:
        return None, None
    pnl = 0.0
    intraday_known = True
    for sym, h in account.positions.items():
        if h.qty is None:
            return None, None
        if h.qty <= _EPS:
            continue
        q = quotes.get(sym)
        if q is None or q.last is None:
            return None, None
        today = h.intraday_qty
        if today is None:
            intraday_known = False
            today = 0.0                      # treated as all overnight (the old estimate)
        elif today < -_EPS or today > h.qty + _EPS:
            return None, None                # impossible split → unmeasurable
        today = min(max(today, 0.0), h.qty)
        overnight = h.qty - today
        if overnight > _EPS:
            if q.previous_close is None:
                return None, None
            pnl += overnight * (q.last - q.previous_close)
        if today > _EPS:
            cost = _intraday_cost(h, q)
            if cost is None:
                return None, None
            pnl += today * (q.last - cost)
    return pnl / account.total_value * 100.0, intraday_known


def daily_pnl_pct_from_positions(account: AccountState, quotes: Mapping[str, Quote]) -> Optional[float]:
    """Day-P&L estimate in percent of total value — what actually runs today
    (the MCP's ``get_portfolio`` carries no previous-close equity).

    Per held position, split by Robinhood's ``intraday_quantity`` ("yesterday's
    quantity = quantity − intraday_quantity"): overnight shares are marked
    ``last − previous_close``; today's shares ``last − intraday cost``
    (:func:`_intraday_cost`: ``intraday_average_buy_price`` if reported, else
    ``avg_cost`` when the whole position was bought today, else the
    conservative ``max(avg_cost, previous_close)``). Summed over every position
    with shares, ÷ ``total_value`` × 100. ``0.0`` when nothing is held (a real
    reading).

    ``intraday_quantity`` absent → all shares treated as overnight (the old
    estimate; disclosed per run in ``limits["daily_pnl_intraday_known"]``).
    ``None`` (unmeasurable → BUYs vetoed) when the positions or a usable total
    value can't be read, a held position lacks a last trade, a previous close
    its overnight shares need, or an intraday cost its today shares need, or
    ``intraday_quantity`` is < 0 or > the quantity — a P&L over only some
    positions could hide a loss. Still not counted: realized P&L from positions
    sold (fully or partly) today.
    """
    return _positions_day_pnl(account, quotes)[0]


# The one "no sector" rule, shared with the producer (execution/queue_builder.py
# imports it for ``symbol_sectors`` and ``context.sector``) so the two can't drift.
UNKNOWN_SECTOR_NAMES = frozenset({"", "unknown", "n/a", "na", "none", "null"})


def _sector_name(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    s = str(raw).strip()
    return None if s.lower() in UNKNOWN_SECTOR_NAMES else s


def _strategy_of(intent: Mapping[str, Any]) -> Optional[str]:
    for key in ("strategy_id", "strategy"):
        raw = intent.get(key)
        if raw is not None and str(raw).strip():
            return str(raw).strip()
    return None


def _exit_kind(intent: Mapping[str, Any]) -> Optional[str]:
    raw = intent.get("exit_kind")
    return None if raw is None or raw == "" else str(raw).strip().lower()


def _measure(v: "IntentVerdict", intent: Mapping[str, Any], quote: Quote, now: datetime) -> None:
    """Fill the measurement-only fields (finding #10). Never vetoes; any value
    that can't be measured honestly stays ``None``."""
    if quote.bid is not None and quote.ask is not None:
        mid = (quote.bid + quote.ask) / 2.0
        if abs(mid) >= _DEGENERATE:
            v.spread_bps = round((quote.ask - quote.bid) / mid * 10_000.0, 2)
    as_of = _parse_dt(quote.as_of)
    if as_of is not None:
        v.quote_age_s = round((now - as_of).total_seconds(), 1)
    ctx = intent.get("context")
    decision = _pos(ctx.get("decision_price")) if isinstance(ctx, Mapping) else None
    current = quote.price_for(v.side)
    if decision is not None and abs(decision) >= _DEGENERATE and current is not None:
        v.drift_vs_signal_pct = round((current - decision) / decision * 100.0, 4)


def _resolve_quantity(intent: Mapping[str, Any], side: str, quote: Quote,
                      holding: Optional[Holding]) -> Tuple[Optional[float], Optional[float], Optional[float], List[str]]:
    """Return ``(qty, price_used, limit_price, reasons)`` — the skill's sizing rules, in code.

    BUY: ``floor(target_notional / price)``, price = the limit price for a
    limit intent (sized off the limit, so the cap check stays honest) else the
    ask. SELL full exit: the queue's ``qty``. SELL trim (qty null): sized like a
    BUY, then capped at the sellable shares (the skill's rule; a trim is never
    allowed to oversell).

    SELL with ``exit_kind`` (contract C2; the queue's ``qty`` is the MAIN
    account's, so it is never used for these): ``"full"`` → the Agentic
    holding's ``sellable`` shares, fractional kept; ``"fraction"`` →
    ``floor(sellable × exit_fraction)`` whole shares. A missing holding or
    ``sellable`` → :data:`SELL_EXCEEDS_SELLABLE` (fail closed). ``"trim"`` (or
    no ``exit_kind``) keeps the rules above. An unknown ``exit_kind`` or an
    ``exit_fraction`` outside (0, 1) is :data:`INTENT_MALFORMED`.
    """
    reasons: List[str] = []
    ref = quote.price_for(side)
    if ref is None:
        return None, None, None, [QUOTE_UNAVAILABLE]

    bps = _num(intent.get("limit_offset_bps")) or 0.0
    is_limit = str(intent.get("order_type") or "market") == "limit" and bps > 0
    limit_price: Optional[float] = None
    price = ref
    if is_limit:
        factor = 1 + bps / 10_000 if side == "buy" else 1 - bps / 10_000
        limit_price = round(ref * factor, 2)
        if limit_price <= 0:
            return None, ref, None, [QUOTE_UNAVAILABLE]
        price = limit_price

    queue_qty = _num(intent.get("qty"))
    target = _pos(intent.get("target_notional"))
    exit_kind = _exit_kind(intent) if side == "sell" else None
    if exit_kind not in (None, "full", "fraction", "trim"):
        return None, price, limit_price, [INTENT_MALFORMED]
    if exit_kind in ("full", "fraction"):
        sellable = holding.sellable if holding is not None else None
        if sellable is None or sellable <= _EPS:
            return None, price, limit_price, [SELL_EXCEEDS_SELLABLE]
        if exit_kind == "full":
            # The whole Agentic position, fractional shares included.
            return float(sellable), price, limit_price, reasons
        frac = _num(intent.get("exit_fraction"))
        if frac is None or not (0.0 < frac < 1.0):
            return None, price, limit_price, [INTENT_MALFORMED]
        qty = float(math.floor(sellable * frac + _EPS))
        if qty < 1:
            reasons.append(QTY_BELOW_ONE_SHARE)
        return qty, price, limit_price, reasons
    if side == "sell" and queue_qty is not None:
        # Full exit: exactly the queue's quantity, fractional shares included —
        # flooring would silently leave a remainder behind.
        if queue_qty <= 0:
            return None, price, limit_price, [INTENT_MALFORMED]
        return float(queue_qty), price, limit_price, reasons
    elif target is not None:
        qty = float(math.floor(target / price + _EPS))
        if side == "sell" and holding is not None and holding.sellable is not None:
            qty = min(qty, math.floor(holding.sellable + _EPS))
    else:
        return None, price, limit_price, [INTENT_MALFORMED]

    if qty is None or qty < 1:
        reasons.append(QTY_BELOW_ONE_SHARE)
    return float(qty) if qty is not None else None, price, limit_price, reasons


def preflight(
    queue: Mapping[str, Any],
    account: AccountState,
    quotes: Mapping[str, Quote],
    *,
    now: datetime,
    pending_approvals: Iterable[Any] = (),
    unidentified_pending_approvals: int = 0,
    approvals_readable: bool = True,
    placed_dedup_keys: Iterable[str] = (),
    kill_switch_active: bool,
    soft_halt_active: bool = False,
    ledger_readable: bool = True,
    max_notional: Optional[float] = None,
    max_position_weight: Optional[float] = None,
    max_portfolio_gross: Optional[float] = None,
    max_portfolio_heat: Optional[float] = None,
    stale_after_minutes: float = DEFAULT_STALE_AFTER_MINUTES,
    earnings_dates: Optional[Mapping[str, Optional[date]]] = None,
    earnings_blackout_days: Optional[int] = None,
    theses: Optional[Mapping[str, Mapping[str, Any]]] = None,
    invalid_thesis_ids: Iterable[str] = (),
    critical_gap_fields: Iterable[str] = (),
    max_quote_age_minutes: Optional[float] = None,
    market_open: Optional[bool] = None,
    input_ages_s: Optional[Mapping[str, Optional[float]]] = None,
    max_input_age_minutes: Optional[float] = None,
    max_spread_bps: Optional[float] = None,
    max_drift_pct: Optional[float] = None,
    open_orders: Optional[OpenOrdersRead] = None,
    recent_declines: Iterable[Tuple[str, str, datetime]] = (),
    decline_cooldown_days: float = DECLINE_COOLDOWN_DAYS,
    max_positions_per_sector: Optional[int] = None,
    max_daily_loss_pct: Optional[float] = None,
    regime_now: Optional[RegimeNow] = None,
    hmm_risk_off_block_threshold: Optional[float] = None,
    hmm_flip_threshold: Optional[float] = None,
    rehearsal: bool = False,
) -> PreflightReport:
    """Veto-only check of every queue intent against the live account.

    Pure: the same inputs always give the same report. Never adds, removes,
    enlarges or flips an intent — one verdict per queue intent, same side, and
    a BUY's ``est_notional`` never exceeds its queue ``target_notional``.
    ``passed`` means "survived every check"; ``placeable`` additionally needs
    ``mode == "live"`` (a ``review`` run shows what WOULD pass, nothing more).

    Plan check 10 (opt-in, off by default): with ``critical_gap_fields`` set,
    an intent is vetoed when its Analyst thesis is missing (``theses`` holds
    only VALID theses, keyed by client_order_id), was rejected by
    ``execution.agentic_research.validate_theses`` (``invalid_thesis_ids``),
    or lists one of those fields in its ``data_gaps``.

    Kill switch: ``kill_switch_active`` (or the queue's own flag) blocks the
    run (:data:`KILL_SWITCH_ACTIVE`); ``soft_halt_active`` vetoes every BUY
    (:data:`SOFT_HALT_ACTIVE`) and leaves SELLs alone, as the daemon's risk
    gate does. ``ledger_readable=False`` (the placed or approvals ledger exists
    but can't be read) blocks the run (:data:`LEDGER_UNREADABLE`). Both are
    recorded in ``limits``.

    Approvals: ``pending_approvals`` holds :class:`PendingApproval` items (or
    legacy ``(sym, side)`` / ``(sym, side, notional)`` tuples).
    ``approvals_readable=False`` blocks the run (:data:`APPROVALS_UNREADABLE`).
    Every pending BUY's dollars are reserved against buying power and the gross
    cap before this cycle's BUYs are fitted; a pending BUY with no known amount
    vetoes every BUY (:data:`PENDING_NOTIONAL_UNAVAILABLE`).

    Freshness / hours (each off unless passed; the CLI always passes them):
    ``max_quote_age_minutes`` vetoes an intent whose quote timestamp is missing
    or older (:data:`QUOTE_STALE`); ``market_open=False`` blocks the run
    (:data:`MARKET_CLOSED`) — the caller decides it (``shared.market_hours``)
    so this function stays clock-free; ``input_ages_s`` (file → age in
    seconds, ``None`` = unknown) with ``max_input_age_minutes`` blocks the run
    when any input is older or of unknown age (:data:`INPUTS_STALE`).

    Trade-quality vetoes (BUYs only; each off unless passed, the CLI passes
    all six):

    1. ``max_spread_bps``: spread above it → :data:`SPREAD_TOO_WIDE`; no
       bid/ask, or a crossed quote (bid > ask, negative spread) →
       :data:`SPREAD_UNAVAILABLE`. A locked quote (spread 0) passes.
    2. ``max_drift_pct``: ``drift_vs_signal_pct`` above ``max_drift_pct`` →
       :data:`PRICE_RAN_UP`; drift unmeasurable → :data:`SIGNAL_PRICE_UNAVAILABLE`.
       Whether the ask is above the top of ``context.buy_range`` is recorded in
       ``above_buy_zone`` but never vetoes (that zone is a pullback zone below
       the signal price). :data:`ABOVE_BUY_ZONE` is kept as a constant only.
    3. ``open_orders`` (:class:`OpenOrdersRead`): an open BUY of the same
       symbol → :data:`OPEN_BUY_ORDER_EXISTS`; unreadable, or any open BUY
       whose symbol, side or dollar amount is unknown →
       :data:`OPEN_ORDERS_UNAVAILABLE` on every BUY. Open BUY dollars are
       reserved against buying power and the gross cap (with the pending
       approvals) and added to the symbol's post-trade weight. An open order
       whose ``id``/``ref_id`` is one of a pending approval's ``linked_ids``
       is the same request: it is reserved once, at the larger amount.
    4. ``recent_declines`` ``(sym, side, ts)``: a declined BUY of the symbol
       within ``decline_cooldown_days`` of ``now`` → :data:`DECLINED_RECENTLY`.
    5. ``max_positions_per_sector``: from ``queue["symbol_sectors"]``; more
       than that many distinct Agentic positions in the BUY's sector after it
       (held with shares, open resting BUY orders and pending BUY phone
       approvals, + this cycle's earlier surviving BUYs, highest conviction
       first) → :data:`SECTOR_LIMIT`; the BUY's sector unknown (map missing,
       symbol absent/null) or positions unreadable → :data:`SECTOR_UNAVAILABLE`.
       Exposure with no known sector (ETFs, names the map lacks; listed in
       ``limits["held_sector_unknown"]``) is its own bucket and does NOT count
       against any known sector. (Counting it worst-case in every sector made
       two unknown-sector holdings veto every BUY forever.) The cost: an
       unknown-sector holding that really is in the BUY's sector is not
       counted, so the limit can be exceeded by the unknown-sector names.
    6. ``max_daily_loss_pct``: :func:`daily_pnl` below ``-max`` →
       :data:`DAILY_LOSS_LIMIT`; unmeasurable → :data:`DAILY_LOSS_UNAVAILABLE`.
       ``limits["daily_pnl_source"]`` records the basis (the portfolio's own
       previous close — not returned by today's MCP — else the per-position
       estimate) and ``limits["daily_pnl_intraday_known"]`` whether every held
       position reported ``intraday_quantity``.

    An open order that makes the open BUY amount unknown (no symbol, no side,
    or no price to value it) is listed in ``limits["open_orders_unpriced"]``
    (its symbol, else its order id, else ``"unknown"``).

    Regime re-check (BUYs only; off unless ``regime_now`` is passed — the CLI
    passes it only when ``settings.AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED``):
    :func:`regime_veto_reasons` against ``hmm_risk_off_block_threshold``
    (default ``settings.HMM_RISK_OFF_BLOCK_THRESHOLD``) and ``hmm_flip_threshold``
    (default ``settings.HMM_RISK_ON_DOWNGRADE_THRESHOLD``):
    :data:`REGIME_RISK_OFF` (not in ``HMM_REGIME_GATE_MODE="size_down"``, the
    default: :func:`regime_size_down_mode`), :data:`REGIME_FLIPPED_RISK_OFF`, and, fail closed,
    :data:`REGIME_UNAVAILABLE` / :data:`REGIME_FLIP_UNVERIFIABLE` /
    :data:`REGIME_DATA_STALE` / :data:`REGIME_DATA_AGE_UNKNOWN` (the HMM's last
    SPY bar older than :data:`REGIME_DATA_MAX_AGE_DAYS` before ``now``, or unknown).

    Burn-in rehearsal (``rehearsal=True``; ignored unless the queue's mode is
    ``review``): for an intent :func:`rehearsal_waivable` says the daemon
    blocked only on ``hmm_regime``, :data:`GATE_BLOCKED` and its regime
    re-check reasons are recorded in ``rehearsal_waived`` instead of
    ``reasons``; every other check still vetoes, and sizing runs as normal.
    ``passed`` is False whenever anything was waived (so ``placeable`` is too);
    ``rehearsal_selected`` is True when nothing but waived reasons stopped the
    intent and the run has no blocker.
    """
    now = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    mode = str(queue.get("mode") or "off")
    rehearse = bool(rehearsal) and mode == "review"
    cap = max_notional if max_notional is not None else _settings_default("ROBINHOOD_MAX_NOTIONAL_PER_ORDER")
    weight_cap = max_position_weight if max_position_weight is not None else _settings_default("MAX_POSITION_WEIGHT")
    gross_cap = max_portfolio_gross if max_portfolio_gross is not None else _settings_default("MAX_PORTFOLIO_GROSS")
    heat_cap = max_portfolio_heat if max_portfolio_heat is not None else _settings_default("MAX_PORTFOLIO_HEAT")
    heat = portfolio_heat(account, quotes)
    day_pnl, day_pnl_source, day_pnl_intraday_known = _daily_pnl_detail(account, quotes)
    regime_check = regime_now is not None
    regime_size_down = regime_size_down_mode() if regime_check else False
    regime_block_thr = regime_flip_thr = None
    regime_p_now = None
    if regime_check:
        regime_block_thr = (hmm_risk_off_block_threshold if hmm_risk_off_block_threshold is not None
                            else _settings_default("HMM_RISK_OFF_BLOCK_THRESHOLD"))
        regime_flip_thr = (hmm_flip_threshold if hmm_flip_threshold is not None
                           else _settings_default("HMM_RISK_ON_DOWNGRADE_THRESHOLD"))
        regime_p_now = _probability(regime_now.hmm_risk_on_probability)

    # -- run-level blockers --------------------------------------------------
    blockers: List[str] = []
    if kill_switch_active or queue.get("kill_switch_active"):
        blockers.append(KILL_SWITCH_ACTIVE)
    if mode not in ("live", "review"):
        blockers.append(MODE_OFF)
    gen = _parse_dt(queue.get("generated_at"))
    if gen is None:
        blockers.append(QUEUE_TIMESTAMP_UNAVAILABLE)
    elif (now - gen).total_seconds() / 60.0 > stale_after_minutes:
        blockers.append(QUEUE_STALE)
    if unidentified_pending_approvals > 0:
        blockers.append(PENDING_APPROVAL_UNIDENTIFIED)
    if not approvals_readable:
        blockers.append(APPROVALS_UNREADABLE)
    if not ledger_readable:
        blockers.append(LEDGER_UNREADABLE)
    if market_open is False:
        blockers.append(MARKET_CLOSED)
    if max_input_age_minutes is not None and input_ages_s is not None:
        limit_s = max_input_age_minutes * 60.0
        if any(a is None or a > limit_s for a in input_ages_s.values()):
            blockers.append(INPUTS_STALE)

    pending_items = [p for p in (_as_pending(x) for x in pending_approvals) if p is not None]
    pending = {(p.symbol, p.side) for p in pending_items}

    # -- veto 3: open BUY orders (reserved; same request as a pending approval once)
    open_check = open_orders is not None
    open_unknown = open_check and not open_orders.readable
    open_by_symbol: Dict[str, float] = {}
    open_reserved = 0.0
    n_open_matched = 0
    matched: set = set()
    unpriced_orders: List[str] = []   # which open orders made the open BUY amount unknown
    if open_check and open_orders.readable:
        for o in open_orders.orders:
            amount = _open_order_notional(o, quotes) if o.symbol and o.side == "buy" else None
            if amount is None:
                # an open order that might be a BUY of unknown symbol/size
                open_unknown = True
                unpriced_orders.append(o.symbol or o.order_id or "unknown")
                continue
            open_by_symbol[o.symbol] = open_by_symbol.get(o.symbol, 0.0) + amount
            ids = {i for i in (o.order_id, o.ref_id) if i}
            match = next((k for k, p in enumerate(pending_items)
                          if k not in matched and p.side == "buy" and p.symbol == o.symbol and ids
                          & ({p.approval_id} | set(p.linked_ids))), None)
            if match is not None:   # one pending request absorbs at most one open order
                matched.add(match)
                p = pending_items[match]
                pending_items[match] = PendingApproval(
                    p.symbol, p.side, max(amount, p.notional) if p.notional is not None else amount,
                    p.approval_id, p.state, p.linked_ids)
                n_open_matched += 1
                continue
            open_reserved += amount

    pending_buys = [p for p in pending_items if p.side == "buy"]
    # Fail closed: one pending BUY of unknown size makes the reservation unknown.
    pending_notional_unknown = any(p.notional is None for p in pending_buys)
    pending_reserved = 0.0 if pending_notional_unknown else sum(p.notional for p in pending_buys)
    reserved = pending_reserved + (0.0 if open_unknown else open_reserved)

    # -- veto 4: operator declines inside the cooldown
    cooldown = timedelta(days=float(decline_cooldown_days))
    declined_buys = set()
    for d in recent_declines or ():
        try:
            d_sym, d_side, d_ts = str(d[0]).upper(), str(d[1]).lower(), _parse_dt(d[2])
        except Exception:  # noqa: BLE001 -- malformed entry ignored, logged
            logger.warning("agentic_preflight: malformed decline entry %r ignored", d)
            continue
        if d_side == "buy" and d_ts is not None and now - d_ts <= cooldown:
            declined_buys.add(d_sym)

    # -- veto 5: positions per sector
    sector_check = max_positions_per_sector is not None
    raw_sectors = queue.get("symbol_sectors")
    sector_map: Optional[Dict[str, Optional[str]]] = (
        {str(k).upper(): _sector_name(v) for k, v in raw_sectors.items()}
        if isinstance(raw_sectors, Mapping) else None)
    # Exposure = held positions with shares (unknown qty counts, conservatively)
    # ∪ open resting BUY orders ∪ pending BUY phone approvals: each becomes a
    # position once it fills / is tapped. Sets dedup a symbol in several.
    # Exposure with no known sector is its own bucket (held_sector_unknown,
    # disclosed in the limits) and never counts against a known sector.
    exposure: set = set(open_by_symbol) | {p.symbol for p in pending_buys}
    if account.positions is not None:
        exposure |= {sym for sym, h in account.positions.items()
                     if not (h.qty is not None and h.qty <= _EPS)}
    held_by_sector: Dict[str, set] = {}
    held_sector_unknown: set = set()
    for sym in exposure:
        name = (sector_map or {}).get(sym)
        if name is None:
            held_sector_unknown.add(sym)
        else:
            held_by_sector.setdefault(name.casefold(), set()).add(sym)
    critical = {str(f) for f in critical_gap_fields}
    invalid_theses = {str(c) for c in invalid_thesis_ids}
    placed = set(placed_dedup_keys)
    verdicts: List[IntentVerdict] = []

    for raw in queue.get("intents") or []:
        intent = raw if isinstance(raw, Mapping) else {}
        symbol = str(intent.get("symbol") or "").upper()
        side = str(intent.get("side") or "").lower()
        v = IntentVerdict(
            client_order_id=str(intent.get("client_order_id") or ""),
            symbol=symbol, side=side,
            conviction=_num(intent.get("conviction")),
            order_type=str(intent.get("order_type") or "market"),
            target_notional=_num(intent.get("target_notional")),
            exit_kind=_exit_kind(intent) if side == "sell" else None,
            strategy=_strategy_of(intent),
            sector=(sector_map or {}).get(symbol),
        )
        ctx_raw = intent.get("context")
        if regime_check and isinstance(ctx_raw, Mapping) and isinstance(ctx_raw.get("regime"), str):
            v.regime_at_decision = ctx_raw["regime"]
        verdicts.append(v)
        if not symbol or side not in ("buy", "sell") or not v.client_order_id:
            v.reasons.append(INTENT_MALFORMED)
            continue

        # 1. the daemon's gate is final, never re-litigated upward (a burn-in
        # rehearsal records an hmm_regime-only block as waived: never passed)
        gate_ok = intent.get("allow_place") is True if mode == "live" else intent.get("gate_allowed") is True
        waive = rehearse and not gate_ok and rehearsal_waivable(intent)
        if not gate_ok:
            (v.rehearsal_waived if waive else v.reasons).append(GATE_BLOCKED)
        # 1b. SOFT_HALT: no new risk (BUYs), exits still allowed
        if soft_halt_active and side == "buy":
            v.reasons.append(SOFT_HALT_ACTIVE)
        # 2. one request per order
        if make_dedup_key(symbol, side, now) in placed:
            v.reasons.append(ALREADY_SUBMITTED_TODAY)
        if (symbol, side) in pending:
            v.reasons.append(APPROVAL_ALREADY_PENDING)
        # 10. (opt-in) the Analyst's thesis must exist, validate, and not lack critical data
        if critical:
            thesis = (theses or {}).get(v.client_order_id)
            if v.client_order_id in invalid_theses:
                v.reasons.append(THESIS_INVALID)
            elif not isinstance(thesis, Mapping):
                v.reasons.append(THESIS_MISSING)
            elif critical & {str(g) for g in (thesis.get("data_gaps") or [])}:
                v.reasons.append(CRITICAL_DATA_GAP)
        # R. (on by default since 2026-11-21) the regime now, and since the intent was queued — BUYs only
        if regime_check and side == "buy":
            (v.rehearsal_waived if waive else v.reasons).extend(
                regime_veto_reasons(ctx_raw, regime_now, block_threshold=regime_block_thr,
                                    flip_threshold=regime_flip_thr, now=now,
                                    size_down=regime_size_down))

        holding = account.positions.get(symbol) if account.positions is not None else None
        if side == "sell" and account.positions is None:
            v.reasons.append(POSITIONS_UNAVAILABLE)

        # 3-4. live quote + exact quantity
        quote = quotes.get(symbol)
        if quote is None:
            v.reasons.append(QUOTE_UNAVAILABLE)
            continue
        qty, price, limit_price, qreasons = _resolve_quantity(intent, side, quote, holding)
        v.reasons.extend(qreasons)
        v.qty, v.ref_price, v.limit_price, v.quote_as_of = qty, price, limit_price, quote.as_of
        v.quote_price = quote.price_for(side)
        if qty is not None and price is not None:
            v.est_notional = round(qty * price, 2)
        _measure(v, intent, quote, now)
        # 3b. a quote older than the window (or with no timestamp) can't size an order
        if max_quote_age_minutes is not None and (
                v.quote_age_s is None or v.quote_age_s > max_quote_age_minutes * 60.0):
            v.reasons.append(QUOTE_STALE)

        if side == "buy":
            # 2b. pending phone approvals of unknown size: nothing can be reserved
            if pending_notional_unknown:
                v.reasons.append(PENDING_NOTIONAL_UNAVAILABLE)
            # T1. spread
            if max_spread_bps is not None:
                # crossed quote (bid > ask) is a bad quote, not a tight one;
                # a locked quote (spread 0) passes
                if v.spread_bps is None or v.spread_bps < 0:
                    v.reasons.append(SPREAD_UNAVAILABLE)
                elif v.spread_bps > max_spread_bps + _EPS:
                    v.reasons.append(SPREAD_TOO_WIDE)
            # T2. don't chase: drift vs the decision price. The advisory's
            # "Buy Zone" is a PULLBACK zone whose top sits 0.5×ATR below the
            # signal price (strategy_engine.apply_tactical_ranges), so a BUY is
            # above it the moment it fires; "above the buy zone" is therefore
            # recorded (``above_buy_zone``), never a veto (operator, 2026-11-14).
            if max_drift_pct is not None:
                ctx = intent.get("context")
                zone = parse_buy_range(ctx.get("buy_range")) if isinstance(ctx, Mapping) else None
                now_price = quote.price_for("buy")
                if zone is not None:
                    v.buy_zone_high = zone[1]
                    if now_price is not None:
                        v.above_buy_zone = now_price > zone[1] + _EPS
                if v.drift_vs_signal_pct is None:
                    v.reasons.append(SIGNAL_PRICE_UNAVAILABLE)
                elif v.drift_vs_signal_pct > max_drift_pct + _EPS:
                    v.reasons.append(PRICE_RAN_UP)
            # T3. open BUY orders
            if open_check:
                if open_unknown:
                    v.reasons.append(OPEN_ORDERS_UNAVAILABLE)
                elif symbol in open_by_symbol:
                    v.reasons.append(OPEN_BUY_ORDER_EXISTS)
            # T4. operator declined this BUY recently
            if symbol in declined_buys:
                v.reasons.append(DECLINED_RECENTLY)
            # T5. sector known (the count itself is cycle-wide, below)
            if sector_check and (v.sector is None or account.positions is None):
                v.reasons.append(SECTOR_UNAVAILABLE)
            # T6. the account's day P&L
            if max_daily_loss_pct is not None:
                if day_pnl is None:
                    v.reasons.append(DAILY_LOSS_UNAVAILABLE)
                elif day_pnl < -max_daily_loss_pct - _EPS:
                    v.reasons.append(DAILY_LOSS_LIMIT)
            # 5. per-order notional cap
            if cap is None or cap <= 0:
                v.reasons.append(NOTIONAL_CAP_UNSET)
            elif v.est_notional is not None and v.est_notional > cap + _EPS:
                v.reasons.append(OVER_NOTIONAL_CAP)
            # 7. earnings blackout (off unless the caller passes a window)
            # earnings_dates[SYM] = a date, or None meaning "looked, no report
            # scheduled"; a symbol absent from the map was never checked → veto.
            if earnings_blackout_days is not None:
                ed = (earnings_dates or {}).get(symbol, "missing")
                if ed == "missing":
                    v.reasons.append(EARNINGS_DATE_UNAVAILABLE)
                elif isinstance(ed, date) and 0 <= (ed - now.date()).days <= earnings_blackout_days:
                    v.reasons.append(EARNINGS_WITHIN_BLACKOUT)
            # 8. post-trade single-name concentration on the REAL account
            if account.total_value is None or account.total_value <= 0 or account.positions is None:
                v.reasons.append(ACCOUNT_VALUES_UNAVAILABLE)
            elif weight_cap is not None and v.est_notional is not None:
                held_qty = holding.qty if holding is not None and holding.qty is not None else 0.0
                held_mv = held_qty * (quote.last or price or 0.0)
                open_mv = open_by_symbol.get(symbol, 0.0)   # open BUYs of it will add shares
                if (held_mv + open_mv + v.est_notional) / account.total_value > weight_cap + _EPS:
                    v.reasons.append(OVER_POSITION_WEIGHT)
            elif weight_cap is None:
                v.reasons.append(ACCOUNT_VALUES_UNAVAILABLE)
            # 9. portfolio heat on the REAL Agentic account (moved here from the
            # daemon's queue gate, which only sees the main account)
            if heat is None or heat_cap is None:
                v.reasons.append(PORTFOLIO_HEAT_UNAVAILABLE)
            elif heat > heat_cap + _EPS:
                v.reasons.append(PORTFOLIO_HEAT_OVER_LIMIT)
        else:
            # 6. never sell more than Robinhood says is sellable
            if holding is None or holding.sellable is None:
                if account.positions is not None:
                    v.reasons.append(SELL_EXCEEDS_SELLABLE)
            elif qty is not None and qty > holding.sellable + _EPS:
                v.reasons.append(SELL_EXCEEDS_SELLABLE)
        v.reasons[:] = list(dict.fromkeys(v.reasons))  # one code once, order kept
        v.rehearsal_waived[:] = list(dict.fromkeys(v.rehearsal_waived))

    # -- cycle-wide: buys together must fit buying power and the gross cap ---
    survivors = sorted(
        (v for v in verdicts if v.side == "buy" and not v.reasons and v.est_notional is not None),
        key=lambda v: (-(v.conviction if v.conviction is not None else -math.inf), v.client_order_id),
    )
    bp = account.buying_power
    equity = account.equity_value
    # Pending phone approvals are not orders yet, so Robinhood's buying power
    # doesn't reflect them; once tapped they will spend it. Reserve them first.
    # Open BUY orders are reserved too (plan veto 3): Robinhood's buying power
    # may already hold their cash, so for buying power this can only
    # over-reserve; for the gross cap it is exact (equity excludes unfilled
    # shares). (When any pending or open BUY's size is unknown every BUY was
    # already vetoed above, so ``reserved`` is never a guessed 0.0.)
    cumulative = reserved
    cycle_by_sector: Dict[str, set] = {}
    for v in survivors:
        if bp is None or equity is None or gross_cap is None:
            v.reasons.append(ACCOUNT_VALUES_UNAVAILABLE)
            continue
        if sector_check and v.sector is not None:
            key = v.sector.casefold()
            known = held_by_sector.get(key, set()) | cycle_by_sector.get(key, set()) | {v.symbol}
            if len(known) > max_positions_per_sector:
                v.reasons.append(SECTOR_LIMIT)
                continue
        if cumulative + v.est_notional > bp + _EPS:
            v.reasons.append(BUYING_POWER_EXHAUSTED)
            continue
        if (equity + cumulative + v.est_notional) / account.total_value > gross_cap + _EPS:
            v.reasons.append(OVER_PORTFOLIO_GROSS)
            continue
        cumulative += v.est_notional
        if sector_check and v.sector is not None:
            cycle_by_sector.setdefault(v.sector.casefold(), set()).add(v.symbol)

    for v in verdicts:
        # Honest: a waived veto is still a veto, so a rehearsal never passes.
        v.passed = not blockers and not v.reasons and not v.rehearsal_waived
        v.placeable = v.passed and mode == "live"
        v.rehearsal_selected = rehearse and not blockers and not v.reasons and bool(v.rehearsal_waived)

    limits: Dict[str, Any] = {"critical_gap_fields": sorted(critical) or None,
                "max_notional_per_order": cap, "max_position_weight": weight_cap,
                "max_portfolio_gross": gross_cap, "buying_power": bp,
                "portfolio_heat": heat, "max_portfolio_heat": heat_cap,
                "total_value": account.total_value, "equity_value": equity,
                "pending_buy_reserved_notional": None if pending_notional_unknown else round(pending_reserved, 2),
                "open_orders_checked": open_check,
                "open_buy_reserved_notional": (round(open_reserved, 2)
                                               if open_check and not open_unknown else None),
                "open_buy_notional_by_symbol": ({k: round(x, 2) for k, x in sorted(open_by_symbol.items())}
                                                if open_check and not open_unknown else None),
                "open_orders_matched_to_pending": n_open_matched if open_check else None,
                "open_orders_unpriced": (sorted(unpriced_orders)
                                         if open_check and open_orders.readable else None),
                "reserved_notional_total": (None if pending_notional_unknown or open_unknown
                                            else round(reserved, 2)),
                "max_spread_bps": max_spread_bps, "max_drift_pct": max_drift_pct,
                "decline_cooldown_days": decline_cooldown_days,
                "recently_declined_buys": sorted(declined_buys),
                "max_positions_per_sector": max_positions_per_sector,
                "sector_positions": ({k: len(v_) for k, v_ in sorted(held_by_sector.items())}
                                     if account.positions is not None else None),
                "held_sector_unknown": (sorted(held_sector_unknown)
                                        if account.positions is not None else None),
                "symbol_sectors_available": sector_map is not None,
                "daily_pnl_pct": round(day_pnl, 4) if day_pnl is not None else None,
                "daily_pnl_source": day_pnl_source,
                "daily_pnl_intraday_known": day_pnl_intraday_known,
                "max_daily_loss_pct": max_daily_loss_pct,
                "max_quote_age_minutes": max_quote_age_minutes,
                "max_input_age_minutes": max_input_age_minutes,
                "input_ages_s": dict(input_ages_s) if input_ages_s is not None else None,
                "market_open": market_open,
                "soft_halt_active": bool(soft_halt_active),
                "ledger_readable": bool(ledger_readable)}
    if regime_check:
        # Only with the re-check on: off, ``limits`` is exactly the pre-change dict.
        limits.update({
            "regime_check_enabled": True,
            "hmm_risk_on_probability_now": regime_p_now,
            "hmm_risk_off_now": round(1.0 - regime_p_now, 6) if regime_p_now is not None else None,
            "hmm_risk_off_block_threshold": regime_block_thr,
            "hmm_regime_gate_mode": "size_down" if regime_size_down else "block",
            "hmm_flip_threshold": regime_flip_thr,
            "market_regime_now": regime_now.market_regime,
            "regime_as_of": regime_now.as_of,
            "regime_source": regime_now.source,
            "regime_error": regime_now.error,
            # What the reading describes (last SPY bar), vs regime_as_of (when it was taken).
            "regime_data_as_of": regime_now.data_as_of,
            "regime_data_age_days": regime_data_age_days(regime_now.data_as_of, now),
            "regime_data_max_age_days": REGIME_DATA_MAX_AGE_DAYS,
        })

    return PreflightReport(
        queue_generated_at=queue.get("generated_at"),
        mode=mode,
        evaluated_at=now.isoformat(),
        run_blockers=blockers,
        verdicts=verdicts,
        limits=limits,
        rehearsal=rehearse,
    )


# ---------------------------------------------------------------------------
# Persistence + CLI
# ---------------------------------------------------------------------------

def _output_dir(output_dir: Optional[Any]) -> Path:
    if output_dir is not None:
        return Path(output_dir)
    from settings import settings
    return Path(settings.OUTPUT_DIR)


def run_id_for(report: PreflightReport) -> str:
    """Deterministic run id from the queue timestamp, so one queue ↔ one folder."""
    gen = _parse_dt(report.queue_generated_at)
    return gen.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ") if gen else "unknown-queue"


def write_preflight(report: PreflightReport, *, run_id: Optional[str] = None,
                    output_dir: Optional[Any] = None) -> Path:
    """Atomically write ``<OUTPUT_DIR>/agentic/<run_id>/preflight.json``.

    Through a temp file unique to this call (``tempfile.mkstemp`` in the same
    folder, so ``os.replace`` stays atomic): two writers for the same run can
    never write into one shared temp file. The temp file is removed if the
    write fails. (``reporting.atomic_write.atomic_write_json`` is not used: it
    does not sort keys, and this file's output is ``indent=2, sort_keys=True``.)
    """
    folder = _output_dir(output_dir) / "agentic" / (run_id or run_id_for(report))
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / PREFLIGHT_FILENAME
    text = json.dumps(report.to_dict(), indent=2, sort_keys=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{PREFLIGHT_FILENAME}.", suffix=".tmp", dir=str(folder))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            os.fchmod(fh.fileno(), 0o644)   # mkstemp's 0600 → the mode write_text gave it
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def read_preflight_for_queue(queue: Mapping[str, Any], output_dir: Optional[Any] = None) -> Optional[Dict[str, Any]]:
    """The preflight written for THIS queue, or None (missing, unreadable, or another queue's)."""
    return read_preflight_for_queue_detailed(queue, output_dir)[0]


def read_preflight_for_queue_detailed(queue: Mapping[str, Any], output_dir: Optional[Any] = None
                                      ) -> Tuple[Optional[Dict[str, Any]], str]:
    """Like :func:`read_preflight_for_queue`, plus why there is no report.

    Status: ``"ok"``; ``"missing"`` (no file); ``"unreadable: <error>"``
    (exists but can't be read or parsed — corrupt, not merely absent);
    ``"other_queue"`` (written for a different queue). Never raises.
    """
    gen = queue.get("generated_at")
    report_stub = PreflightReport(gen, "", "", [], [], {})
    try:
        path = _output_dir(output_dir) / "agentic" / run_id_for(report_stub) / PREFLIGHT_FILENAME
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, "missing"
    except Exception as exc:  # noqa: BLE001
        return None, f"unreadable: {type(exc).__name__}: {exc}"
    if not isinstance(data, Mapping):
        return None, f"unreadable: top-level JSON is {type(data).__name__}, not an object"
    return (dict(data), "ok") if data.get("queue_generated_at") == gen else (None, "other_queue")


def _load_json(path: Optional[str]) -> Any:
    if not path:
        return None
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _earnings_from_json(payload: Any) -> Dict[str, Optional[date]]:
    """``{"SYM": "YYYY-MM-DD" | null}``: null = checked, nothing scheduled.
    An unparseable date is DROPPED (→ treated as never checked → veto), never
    read as "no earnings"."""
    out: Dict[str, Optional[date]] = {}
    if isinstance(payload, Mapping):
        for sym, raw in payload.items():
            if raw is None:
                out[str(sym).upper()] = None
                continue
            try:
                out[str(sym).upper()] = date.fromisoformat(str(raw))
            except ValueError:
                logger.warning("agentic_preflight: unparseable earnings date for %s: %r", sym, raw)
    return out


def _market_open_now(now: datetime) -> bool:
    """Holiday-aware regular-hours check for the CLI; any failure reads as CLOSED."""
    try:
        from shared.market_hours import is_us_market_open_now
        return bool(is_us_market_open_now(now))
    except Exception as exc:  # noqa: BLE001 -- fail closed
        logger.warning("agentic_preflight: market-hours check failed (%s); treating market as closed", exc)
        return False


def _regime_check_enabled() -> bool:
    """``settings.AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED`` (default on since 2026-11-21);
    unreadable settings → False."""
    # Failing to OFF (not to "on, every BUY vetoed") is deliberate: a settings object that cannot be
    # read also breaks the notional cap, the weight/gross/heat caps and the
    # kill-switch path this same run depends on — those already veto or block
    # with their own reasons, so this flag is not the run's last line of
    # defence. The failure is logged at ERROR so it is not mistaken for an
    # operator choice.
    try:
        from settings import settings
        return bool(settings.AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED)
    except Exception as exc:  # noqa: BLE001
        logger.error("agentic_preflight: AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED unreadable (%s); "
                     "regime re-check treated as OFF", exc)
        return False


#: Only used when ``settings.DATA_FETCH_TASK_TIMEOUT_SECONDS`` itself can't be
#: read: that field's own default (seconds).
_REGIME_READ_FALLBACK_TIMEOUT_S = 180.0


def _regime_read_timeout_s() -> float:
    """The live regime read's overall deadline: ``settings.DATA_FETCH_TASK_TIMEOUT_SECONDS``
    (the per-sub-fetch budget the pipeline's own macro fetch gets)."""
    v = _settings_default("DATA_FETCH_TASK_TIMEOUT_SECONDS")
    return v if v is not None and v > 0 else _REGIME_READ_FALLBACK_TIMEOUT_S


def _live_regime_now(timeout_s: Optional[float] = None) -> RegimeNow:
    """The live HMM + macro regime (``execution.regime_explainer.live_regime_now``),
    bounded by an overall deadline (default :func:`_regime_read_timeout_s`).

    The read (FRED, the bars store, an HMM fit) runs on a daemon thread; on
    timeout or any failure the result is a reading with both values None, so
    every BUY is vetoed. A timed-out thread is abandoned, never joined again —
    it can't hold the CLI open (daemon) and its late result is discarded.
    """
    import threading

    budget = timeout_s if timeout_s is not None else _regime_read_timeout_s()
    box: Dict[str, Any] = {}

    def _work() -> None:
        try:
            from execution.regime_explainer import live_regime_now
            box["value"] = live_regime_now()
        except BaseException as exc:  # noqa: BLE001 -- reported below, fail closed
            box["error"] = exc

    worker = threading.Thread(target=_work, name="agentic-preflight-regime-read", daemon=True)
    worker.start()
    worker.join(budget)
    if worker.is_alive():
        logger.error("agentic_preflight: live regime read exceeded %.0fs; BUYs vetoed", budget)
        return RegimeNow(None, None, error=f"live regime read timed out after {budget:g}s "
                                           "(DATA_FETCH_TASK_TIMEOUT_SECONDS)")
    if "error" in box:
        exc = box["error"]
        logger.warning("agentic_preflight: live regime read failed (%s); BUYs vetoed", exc)
        return RegimeNow(None, None, error=f"{type(exc).__name__}: {exc}")
    value = box.get("value")
    if not isinstance(value, _regime_now_classes()):
        return RegimeNow(None, None, error=f"live regime read returned {type(value).__name__}")
    # Re-build as THIS module's class: under ``python -m`` the reading is an
    # ``execution.agentic_preflight.RegimeNow`` while this copy is ``__main__``.
    return RegimeNow(**{f.name: getattr(value, f.name) for f in dataclass_fields(RegimeNow)})


def _regime_now_classes() -> Tuple[type, ...]:
    """The ``RegimeNow`` classes a live reading may legitimately be an instance of.

    ``python -m execution.agentic_preflight`` (how the rh-risk-manager runs this
    CLI) executes this file as ``__main__``, while ``regime_explainer`` builds its
    reading with ``from execution.agentic_preflight import RegimeNow`` — a second
    import of this file, so a second, distinct ``RegimeNow`` class. Both are the
    same dataclass; anything else is still rejected (fail closed). If the
    canonical module can't be imported, only this module's class is accepted.
    """
    classes: List[type] = [RegimeNow]
    try:
        import importlib
        canonical = getattr(importlib.import_module("execution.agentic_preflight"), "RegimeNow", None)
    except Exception as exc:  # noqa: BLE001 -- fall back to this module's class only
        logger.warning("agentic_preflight: canonical module import failed (%s)", exc)
        canonical = None
    if isinstance(canonical, type) and canonical is not RegimeNow:
        classes.append(canonical)
    return tuple(classes)


def _queue_has_buy(queue: Any) -> bool:
    """True when the queue holds an intent :func:`preflight` would treat as a BUY
    (same normalisation: ``str(side).lower() == "buy"``). The regime re-check
    only ever adds BUY vetoes, so with no BUY the live read cannot change any
    verdict. Anything unexpected reads as True (read the regime; fail closed)."""
    try:
        for raw in queue.get("intents") or []:
            if isinstance(raw, Mapping) and str(raw.get("side") or "").lower() == "buy":
                return True
        return False
    except Exception:  # noqa: BLE001 -- unknown shape: do the read
        return True


#: ``RegimeNow.error`` when the CLI skips the live read because no BUY can be vetoed.
REGIME_NOT_READ_NO_BUY = "not read: the queue holds no BUY intent (the regime check only vetoes BUYs)"


def _file_age_s(path: Optional[str], now: datetime) -> Optional[float]:
    """Seconds since ``path`` was last written, or None when it can't be read."""
    if not path:
        return None
    try:
        mtime = datetime.fromtimestamp(os.stat(path).st_mtime, tz=timezone.utc)
    except OSError:
        return None
    return round((now - mtime).total_seconds(), 1)


def _soft_halt_now() -> bool:
    """``GlobalKillSwitch().is_soft_halt_active()``; a failed read counts as ACTIVE
    (fail closed, as ``risk_gate.kill_switch_halt_check`` does): BUYs are vetoed."""
    try:
        from execution.kill_switch import GlobalKillSwitch
        return bool(GlobalKillSwitch().is_soft_halt_active())
    except Exception as exc:  # noqa: BLE001 -- fail closed
        logger.error("agentic_preflight: SOFT_HALT sentinel unreadable (%s); treating soft halt as "
                     "ACTIVE (every BUY vetoed)", exc)
        return True


def _with_ledger_notionals(pending: Iterable[PendingApproval], placed: Sequence[Mapping[str, Any]],
                           now: datetime) -> List[PendingApproval]:
    """Fill a pending BUY's unknown dollar amount from the placed ledger.

    Match by ``approval_id`` first, else by today's ``dedup_key`` for the same
    symbol + side. Uses the record's ``est_notional``, else its
    ``target_notional`` (a BUY's est_notional never exceeds it, so this can only
    over-reserve). Several matches → the largest (conservative). No match →
    left ``None`` and the preflight vetoes every BUY.

    A record matched by ``approval_id`` also lends its ``mcp_order_id`` /
    ``ref_id`` to the request's ``linked_ids``, so the same request seen again
    in the open-orders list is reserved once. A dedup-key match never links:
    two requests for one symbol on one day must both stay reserved.
    """
    out: List[PendingApproval] = []
    for p in pending:
        if p.side != "buy":
            out.append(p)
            continue
        by_id = [r for r in placed if p.approval_id and str(r.get("approval_id") or "") == p.approval_id]
        links = tuple(dict.fromkeys([*p.linked_ids, *(str(r[k]) for r in by_id
                                                      for k in ("mcp_order_id", "ref_id") if r.get(k))]))
        notional = p.notional
        if notional is None:
            key = make_dedup_key(p.symbol, p.side, now)
            matches = by_id or [r for r in placed if r.get("dedup_key") == key]
            amounts = [a for a in ((_pos(r.get("est_notional")) or _pos(r.get("target_notional")))
                                   for r in matches) if a is not None]
            notional = max(amounts) if amounts else None
        out.append(PendingApproval(p.symbol, p.side, notional, p.approval_id, p.state, links))
    return out


def _cycle_is_rehearsal(queue_path: Path, queue: Any) -> bool:
    """Whether the run that owns ``queue_path`` is a burn-in rehearsal. Never raises.

    Read from ``<queue_path>.parent/cycle.json`` (the run folder
    ``agentic_cycle begin`` snapshots the queue into), never from an agent's
    flag: True only when that file is readable, says ``rehearsal: true`` and
    ``mode: review``, and is for this queue (same ``queue_generated_at``).
    Anything else, a missing or unreadable file included, is not a rehearsal
    (fail closed: the normal vetoes apply).
    """
    try:
        state = json.loads((Path(queue_path).parent / "cycle.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 -- missing/unreadable → not a rehearsal
        return False
    if not isinstance(state, Mapping) or not isinstance(queue, Mapping):
        return False
    return (state.get("rehearsal") is True and state.get("mode") == "review"
            and state.get("queue_generated_at") is not None
            and state.get("queue_generated_at") == queue.get("generated_at"))


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Agent 3 preflight: veto queue intents against the live Robinhood account.")
    ap.add_argument("--portfolio", required=True, help="saved get_portfolio output (JSON)")
    ap.add_argument("--positions", required=True, help="saved get_equity_positions output (JSON; a list of pages is fine)")
    ap.add_argument("--quotes", required=True, help="saved get_equity_quotes output (JSON)")
    ap.add_argument("--approvals", required=True, help="saved get_trade_approvals output (JSON; a list of pages is fine)")
    ap.add_argument("--earnings", help='optional {"SYM": "YYYY-MM-DD"} map; needs --blackout-days')
    ap.add_argument("--blackout-days", type=int,
                    help="veto BUYs within N days of earnings (default: off). Without --earnings, "
                         "dates come from the Research Scout's research.json for this queue")
    ap.add_argument("--critical-gaps", default="",
                    help="comma-separated data_gaps fields that veto a BUY/SELL (plan check 10; "
                         "also vetoes intents with no valid thesis). Default: off")
    ap.add_argument("--max-quote-age-minutes", type=float, default=DEFAULT_MAX_QUOTE_AGE_MINUTES,
                    help="veto an intent whose quote is older than this or has no timestamp "
                         f"(default {DEFAULT_MAX_QUOTE_AGE_MINUTES:g})")
    ap.add_argument("--max-input-age-minutes", type=float, default=DEFAULT_MAX_INPUT_AGE_MINUTES,
                    help="block the run when any input file (the four, plus --open-orders) is older than this "
                         f"(default {DEFAULT_MAX_INPUT_AGE_MINUTES:g})")
    ap.add_argument("--open-orders",
                    help="saved get_equity_orders output for the Agentic account (JSON; a list of pages "
                         "is fine). REQUIRED in practice: without it, or unreadable, every BUY is vetoed "
                         f"{OPEN_ORDERS_UNAVAILABLE}")
    ap.add_argument("--max-spread-bps", type=float, default=MAX_SPREAD_BPS,
                    help=f"veto a BUY whose bid/ask spread is wider than this (default {MAX_SPREAD_BPS:g})")
    ap.add_argument("--max-drift-pct", type=float, default=MAX_DRIFT_PCT,
                    help="veto a BUY whose ask ran more than this %% above the signal's decision price "
                         "(context.decision_price; no decision price vetoes it too). The buy zone "
                         f"(context.buy_range) is recorded only, never a veto (default {MAX_DRIFT_PCT:g})")
    ap.add_argument("--queue", help="queue path (default: $OUTPUT_DIR/execution_queue.json)")
    ap.add_argument("--output-dir", help="override $OUTPUT_DIR")
    ap.add_argument("--no-write", action="store_true", help="print only; do not write preflight.json")
    args = ap.parse_args(argv)

    from execution.kill_switch import GlobalKillSwitch
    from execution.receipts_store import read_approval_events_checked, read_placed_ledger_checked

    out_dir = _output_dir(args.output_dir)
    queue_path = Path(args.queue) if args.queue else out_dir / "execution_queue.json"
    try:
        queue = json.loads(queue_path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(json.dumps({"error": f"queue unreadable: {queue_path} ({exc})"}))
        return 2

    # The live regime read (FRED, bars, an HMM fit) can take up to
    # DATA_FETCH_TASK_TIMEOUT_SECONDS, so it runs BEFORE ``now`` is taken: every
    # age below (queue, quotes, input files) and the market-hours check are
    # measured after it, never against a clock that is minutes old. With no BUY
    # in the queue there is nothing it could veto, so it is not read at all.
    regime_now: Optional[RegimeNow] = None
    if _regime_check_enabled():
        regime_now = (_live_regime_now() if _queue_has_buy(queue)
                      else RegimeNow(None, None, error=REGIME_NOT_READ_NO_BUY))

    now = datetime.now(timezone.utc)
    input_ages = {name: _file_age_s(getattr(args, name), now)
                  for name in ("portfolio", "positions", "quotes", "approvals")}
    open_orders = OpenOrdersRead((), False)   # not passed → unknown → every BUY vetoed
    if args.open_orders:
        input_ages["open_orders"] = _file_age_s(args.open_orders, now)
        try:
            open_orders = read_open_orders(_load_json(args.open_orders))
        except Exception as exc:  # unparseable file → unknown open orders, not a crash
            logger.warning("agentic_preflight: open-orders file unreadable (%s)", exc)
    try:
        approvals_payload = _load_json(args.approvals)
    except Exception as exc:  # unparseable file → unknown approvals → run blocked, not a crash
        logger.warning("agentic_preflight: approvals file unreadable (%s)", exc)
        approvals_payload = None
    approvals = read_approvals(approvals_payload)
    # Checked reads: a ledger that exists but can't be read is UNKNOWN, never
    # "nothing placed / nothing declined" — it blocks the run (LEDGER_UNREADABLE).
    placed, placed_error = read_placed_ledger_checked(out_dir)
    events, events_error = read_approval_events_checked(out_dir)
    for label, err in (("placed", placed_error), ("approvals", events_error)):
        if err is not None:
            logger.error("agentic_preflight: %s ledger unreadable (%s); run blocked (%s)",
                         label, err, LEDGER_UNREADABLE)
    ledger_readable = placed_error is None and events_error is None
    pending = _with_ledger_notionals(approvals.pending, placed, now)
    try:
        declines = recent_declines_from(events, approvals_payload)
    except Exception as exc:  # noqa: BLE001 -- belt and braces: a malformed row never crashes the run
        logger.warning("agentic_preflight: approvals ledger rows unusable (%s); payload declines only", exc)
        declines = recent_declines_from((), approvals_payload)
    critical = [f.strip() for f in args.critical_gaps.split(",") if f.strip()]
    earnings = _earnings_from_json(_load_json(args.earnings)) if args.earnings else None
    theses: Dict[str, Any] = {}
    invalid: List[str] = []
    if critical or (args.blackout_days is not None and earnings is None):
        from execution.agentic_research import earnings_dates_from_research, load_run_artifacts
        art = load_run_artifacts(queue, out_dir)
        if earnings is None and art["research"] is not None and not art["research_errors"]:
            earnings = earnings_dates_from_research(art["research"])
        doc = (art["theses"] or {}).get("theses") or {}
        theses = {c: doc[c] for c in art["valid_thesis_ids"]}
        invalid = [c for c in art["thesis_errors"] if c != "_doc"]
    report = preflight(
        queue,
        AccountState.from_mcp(_load_json(args.portfolio), _load_json(args.positions)),
        quotes_from_mcp(_load_json(args.quotes)),
        now=now,
        pending_approvals=pending,
        unidentified_pending_approvals=approvals.unidentified,
        approvals_readable=approvals.readable,
        placed_dedup_keys=[r.get("dedup_key") for r in placed if r.get("dedup_key")],
        kill_switch_active=GlobalKillSwitch().is_active(),
        soft_halt_active=_soft_halt_now(),
        ledger_readable=ledger_readable,
        earnings_dates=earnings or {},
        earnings_blackout_days=args.blackout_days,
        theses=theses,
        invalid_thesis_ids=invalid,
        critical_gap_fields=critical,
        max_quote_age_minutes=args.max_quote_age_minutes,
        market_open=_market_open_now(now),
        input_ages_s=input_ages,
        max_input_age_minutes=args.max_input_age_minutes,
        max_spread_bps=args.max_spread_bps,
        max_drift_pct=args.max_drift_pct,
        open_orders=open_orders,
        recent_declines=declines,
        decline_cooldown_days=DECLINE_COOLDOWN_DAYS,
        max_positions_per_sector=MAX_POSITIONS_PER_SECTOR,
        max_daily_loss_pct=MAX_DAILY_LOSS_PCT,
        regime_now=regime_now,
        rehearsal=_cycle_is_rehearsal(queue_path, queue),
    )
    summary = report.to_dict()
    if not args.no_write:
        summary["written_to"] = str(write_preflight(report, output_dir=out_dir))
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
