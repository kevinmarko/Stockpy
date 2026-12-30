"""ADVISORY ONLY — NO ORDER CODE. Read-only Robinhood account-snapshot provider using device-approval push login. Follows a three-tier read order (HistoricalStore DB -> JSON cache -> live fetch), exposes fetch_account_snapshot / logout, and never writes secrets into any cache payload."""

# =============================================================================
# MODULE: ROBINHOOD PORTFOLIO SNAPSHOT  (READ-ONLY, ADVISORY ONLY)
# File: data/robinhood_portfolio.py
#
# ADVISORY ONLY — this module fetches account state (positions, equity,
# dividends) strictly for analysis.  It contains NO order-submission,
# order-modification, or order-cancellation code of any kind.  Do NOT add
# any execution function here under any circumstances.
#
# Description:
#   Authenticates to Robinhood via its device-approval push workflow (the
#   operator taps "approve" in the Robinhood app) and returns a clean,
#   typed AccountSnapshot that includes:
#     - Per-symbol PortfolioPosition (qty, avg cost, current price, P/L,
#       dividends received per symbol)
#     - Account-level buying power and total equity
#     - Total dividends received across all symbols
#
#   A daily cache at cache/account_snapshot.json prevents repeated logins
#   on the same day.  The cache is an advisory fallback — stale data is
#   surfaced (age_hours / is_stale) rather than hidden or errored.
#
#   A real login can ONLY happen inside the isolated, killable subprocess
#   in data/robinhood_login_worker.py — robin_stocks' own device-approval
#   prompt loop has no timeout of its own, so calling it directly from this
#   (or any other) in-process request handler risks hanging forever. See
#   _fetch_live_snapshot() and data/robinhood_login.py.
#
# Authentication env vars (loaded from .env via python-dotenv / pydantic-settings):
#   RH_USERNAME   — Robinhood account email
#   RH_PASSWORD   — Robinhood account password
#
# Dependencies:
#   robin_stocks>=3.1.0  (already in requirements.txt)
# =============================================================================

from __future__ import annotations

import json
import logging
import math
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Optional

import robin_stocks.robinhood as r

from dto_models import RobinhoodPositionDTO
from settings import settings as _settings

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Cache location — under settings.LOCAL_DATA_ROOT, shared across every git
# worktree on this machine (see docs/architecture/data-layer.md).
# ---------------------------------------------------------------------------
_CACHE_PATH: Path = _settings.LOCAL_DATA_ROOT / "robinhood_cache" / "account_snapshot.json"


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _require_setting(name: str) -> str:
    """Return the stripped value of ``settings.settings.<name>``, or raise.

    Reads via the ``settings`` singleton, NOT ``os.environ`` — pydantic-
    settings loads ``.env`` into the Settings model only; it never copies
    values into the real process environment, so an ``os.environ`` read here
    reports "missing" for any credential whose only source is ``.env`` and
    that no caller happened to run ``load_dotenv()`` before reaching this
    function (e.g. any of the standalone ``api/*.py`` FastAPI services, or a
    script under ``scripts/`` launched directly). Reading via
    ``settings.settings.X`` is correct regardless of whether ``load_dotenv()``
    ever ran, because ``Settings()`` loads ``.env`` itself, independently,
    through pydantic-settings' own ``env_file=ENV_PATH`` mechanism.

    Provides a clear, actionable error message naming exactly which variable
    is missing so the operator knows what to add to .env.
    """
    value = (getattr(_settings, name, None) or "").strip()
    if not value:
        raise RuntimeError(
            f"Required environment variable '{name}' is missing or empty. "
            f"Add '{name}=' to your .env file and restart."
        )
    return value


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PortfolioPosition:
    """Immutable snapshot of one equity position as reported by Robinhood.

    All monetary fields are in USD.  ``unrealized_pl_pct`` is expressed as a
    percentage (e.g. 12.5 means +12.5 %).

    ``current_price``/``market_value``/``unrealized_pl``/``unrealized_pl_pct``
    are ``None`` when Robinhood returned no usable price for the holding (an
    unpriced position, CONSTRAINT #4) -- never 0.0, which made the P&L read
    -100 %. ``unrealized_pl``/``unrealized_pl_pct`` are also ``None`` when
    the cost basis is unknown or 0 or less (no real average cost to measure
    against). Consumers must treat ``None`` as "unpriced", not as zero.

    ``average_cost`` is ``None`` when Robinhood (or the stored row) gave no
    average cost -- never a fabricated ``0.0`` shown as "$0.00 avg cost".
    ``quantity`` is always a real number: a holding whose share count is
    unknown is skipped (and logged) rather than built with 0 shares.
    """

    symbol: str
    quantity: float
    average_cost: Optional[float]  # per-share average cost basis; None = unknown
    current_price: Optional[float]      # last known price from build_holdings; None = unpriced
    market_value: Optional[float]       # qty * current_price (or RH's equity field); None = unpriced
    unrealized_pl: Optional[float]      # market_value - (qty * average_cost); None = unpriced/no basis
    unrealized_pl_pct: Optional[float]  # unrealized_pl / cost_basis * 100; None = unpriced/no basis
    # Paid + reinvested dividends earned by the shares STILL HELD (income on
    # shares already sold is left out: dividends_on_held_shares). None = unknown
    # (Agentic-account positions: the MCP reports no per-position dividends;
    # engine.advisory treats None as no dividend adjustment, never a fake $0).
    dividends_received: Optional[float]
    name: str                  # human-readable company name

    # ---- serialization ----

    def to_dict(self) -> dict:
        """Serialize to a plain dict.  Safe to pass to json.dumps()."""
        return {
            "symbol": self.symbol,
            "quantity": self.quantity,
            "average_cost": self.average_cost,
            "current_price": self.current_price,
            "market_value": self.market_value,
            "unrealized_pl": self.unrealized_pl,
            "unrealized_pl_pct": self.unrealized_pl_pct,
            "dividends_received": self.dividends_received,
            "name": self.name,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "PortfolioPosition":
        """Deserialize from a dict (e.g. parsed from the JSON cache)."""
        return cls(
            symbol=str(d["symbol"]),
            quantity=float(d["quantity"]),
            average_cost=_opt_float(d["average_cost"]),
            current_price=_opt_float(d.get("current_price")),
            market_value=_opt_float(d.get("market_value")),
            unrealized_pl=_opt_float(d.get("unrealized_pl")),
            unrealized_pl_pct=_opt_float(d.get("unrealized_pl_pct")),
            dividends_received=(None if d.get("dividends_received") is None
                                else float(d["dividends_received"])),
            name=str(d["name"]),
        )


def _opt_float(value: Any) -> Optional[float]:
    """``float(value)``, or ``None`` for a missing/null/NaN value."""
    if value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


#: Per-page timeout for the dividends walk. The whole live fetch is also bounded
#: by the login worker's RH_LOGIN_DEADLINE_SECONDS; robin_stocks' own
#: get_dividends() passed no timeout at all.
_DIVIDEND_PAGE_TIMEOUT_SECONDS = 30
#: More pages than this is treated as a broken "next" chain (unknown), not
#: read forever. 100 pages is thousands of dividend records.
_DIVIDEND_MAX_PAGES = 100


def _fetch_dividend_records(session: Any = None) -> Optional[list]:
    """Every dividend record on the account, or ``None`` when the read failed.

    ``robin_stocks.get_dividends()`` cannot tell a failure from "no
    dividends": on an HTTP error or a reply without ``results`` its
    ``request_get(..., 'pagination')`` returns ``[None]``, which
    ``filter_data`` turns into ``[]``; and when a later page fails it only
    prints a message and returns the pages it had. This walks the same
    endpoint page by page with robin_stocks' authenticated session
    (``robin_stocks.robinhood.helper.SESSION``, the one ``request_get`` uses)
    and returns ``None`` for any failed, malformed or truncated read, so the
    caller records the dividends as unknown instead of a fabricated $0 or an
    undercount (CONSTRAINT #4). A real dividend-free account returns ``[]``.
    Never raises (CONSTRAINT #6).
    """
    try:
        if session is None:
            from robin_stocks.robinhood import helper as _rh_helper
            session = _rh_helper.SESSION
        url: Optional[str] = r.urls.dividends_url()
        records: list = []
        pages = 0
        while url:
            pages += 1
            if pages > _DIVIDEND_MAX_PAGES:
                logger.warning(
                    "Dividends read stopped after %d pages (broken next chain?); "
                    "dividends are unknown, not $0.", _DIVIDEND_MAX_PAGES,
                )
                return None
            res = session.get(url, timeout=_DIVIDEND_PAGE_TIMEOUT_SECONDS)
            res.raise_for_status()
            data = res.json()
            results = data.get("results") if isinstance(data, dict) else None
            if not isinstance(results, list):
                logger.warning(
                    "Dividends page %d had no results list; dividends are unknown, not $0.",
                    pages,
                )
                return None
            records.extend(results)
            url = data.get("next")
        return records
    except Exception as exc:  # noqa: BLE001 - any failure means "unknown", never a crash
        logger.warning(
            "Dividends read failed (%s); dividends are unknown, not $0.", type(exc).__name__,
        )
        return None


#: Share counts closer than this are the same count (Robinhood fractions have
#: 6 decimals; the fill store keeps floats).
_SHARE_TOLERANCE = 1e-4
#: A dividend is paid some weeks after its record date. When a record gives only
#: a payment date, a sale this many days before it may or may not have carried
#: the dividend away, so the split is unknown.
_DIVIDEND_PAY_LAG_DAYS = 60


def _load_fills_by_symbol() -> Optional[dict[str, list]]:
    """Every stored broker fill grouped by symbol, or ``None`` when the store is
    unreadable or empty. ``BrokerFillsStore.all_fills()`` returns ``[]`` for a
    failed read too, so ``[]`` can never be taken as "nothing was sold"
    (CONSTRAINT #4). Never raises (CONSTRAINT #6)."""
    try:
        from data.broker_fills_store import BrokerFillsStore

        fills = BrokerFillsStore(readonly=True).all_fills()
    except Exception as exc:  # noqa: BLE001 - unreadable = unknown, never a crash
        logger.warning("Broker fills unreadable (%s).", type(exc).__name__)
        return None
    if not fills:
        return None
    by_symbol: dict[str, list] = {}
    for fill in fills:
        by_symbol.setdefault(str(fill.symbol).upper(), []).append(fill)
    return by_symbol


def _dividend_day(record: dict) -> tuple[Optional[datetime], bool]:
    """``(start of the dividend's day in US/Eastern, is it the record date)``.

    The record date decides who earns a dividend, so it wins; the payment dates
    (``payable_date``, ``paid_at``) are the fallback. Names as documented by
    ``robin_stocks.robinhood.account.get_dividends``. ``(None, False)`` when none
    of them can be read.
    """
    from zoneinfo import ZoneInfo

    eastern = ZoneInfo("America/New_York")
    for key in ("record_date", "payable_date", "paid_at"):
        raw = str(record.get(key) or "").strip()
        if not raw:
            continue
        try:
            if key == "paid_at":  # an instant, not a calendar date
                day = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                if day.tzinfo is not None:
                    day = day.astimezone(eastern)
            else:
                day = datetime.fromisoformat(raw[:10])
        except ValueError:
            continue
        return datetime(day.year, day.month, day.day, tzinfo=eastern), key == "record_date"
    return None, False


def dividends_on_held_shares(
    dividends: list[tuple[float, dict]], fills: Optional[list], quantity: float
) -> Optional[float]:
    """Dividends earned by the ``quantity`` shares still held, or ``None`` (unknown).

    ``dividends`` is ``[(amount, record), ...]`` for one symbol; ``fills`` its
    stored broker fills, ``None`` when the fill history is unreadable.

    With no sell fill every dividend belongs to the shares still held, so the
    plain sum stands, unless the stored buys come to more shares than are held:
    then some left without a stored sale, and the split is unknown. After a sale, fills and dividends are walked in date order:
    a sale takes its pro-rata share of the income collected so far, and selling
    out resets it to 0. The answer counts only when the walk ends on the share
    count Robinhood reports: a split, shares transferred in or a sale not stored
    yet breaks that match, and then the split is unknown, never a guess
    (CONSTRAINT #4).
    """
    if not dividends:
        return 0.0
    if fills is None:
        return None
    sells = [f for f in fills if f.side == "sell"]
    if not sells:
        # More bought than is held: shares left with no stored sale (one made
        # since the last ingest, or a cancelled order that had partly filled).
        bought = sum(_opt_float(f.quantity) or 0.0 for f in fills if f.side == "buy")
        if bought > quantity + _SHARE_TOLERANCE:
            return None
        return sum(amount for amount, _ in dividends)

    # (time, order within the same instant, kind, value). A dividend sorts first
    # on its day: shares sold on the ex-date (the record date under T+1
    # settlement) still earn it.
    events: list[tuple[datetime, int, str, float]] = []
    for amount, record in dividends:
        day, is_record_date = _dividend_day(record)
        if day is None:
            return None
        if not is_record_date and any(
            0 <= (day - f.timestamp).total_seconds() <= _DIVIDEND_PAY_LAG_DAYS * 86400
            for f in sells
        ):
            return None
        events.append((day, 0, "dividend", amount))
    for f in fills:
        shares_traded = _opt_float(f.quantity)
        if shares_traded is None or shares_traded <= 0 or f.side not in ("buy", "sell"):
            return None
        events.append((f.timestamp, 1 if f.side == "buy" else 2, f.side, shares_traded))
    events.sort(key=lambda e: e[:2])

    shares = 0.0
    pool = 0.0
    for _, _, kind, value in events:
        if kind == "dividend":
            if shares > 0.0:  # else it was earned by shares already sold
                pool += value
        elif kind == "buy":
            shares += value
        else:
            left = shares - value
            if left < -_SHARE_TOLERANCE:
                return None
            if left <= _SHARE_TOLERANCE:
                shares = pool = 0.0
            else:
                pool *= left / shares
                shares = left
    return pool if abs(shares - quantity) <= _SHARE_TOLERANCE else None


def position_values(
    qty: float, avg_cost: Optional[float], price: Any, rh_equity: Any = None
) -> tuple[Optional[float], Optional[float], Optional[float], Optional[float]]:
    """``(current_price, market_value, unrealized_pl, unrealized_pl_pct)`` for
    one holding, honest about gaps (CONSTRAINT #4).

    A missing or non-positive ``price`` makes all four ``None`` (the old
    ``price or 0.0`` gave market_value 0 and a fabricated -100 % P&L). An
    unknown (``None``) average cost, or a cost basis of 0 or less, makes the
    two P&L fields ``None`` (no real basis to measure against). ``rh_equity``
    (Robinhood's own pre-computed equity) is preferred for market_value when
    it is a finite positive number.
    """
    current_price = _opt_float(price)
    if current_price is None or current_price <= 0.0:
        return None, None, None, None
    equity = _opt_float(rh_equity)
    market_value = equity if equity is not None and equity > 0.0 else qty * current_price
    if avg_cost is None:
        return current_price, market_value, None, None
    cost_basis = qty * avg_cost
    if not math.isfinite(cost_basis) or cost_basis <= 0.0:
        return current_price, market_value, None, None
    unrealized_pl = market_value - cost_basis
    return current_price, market_value, unrealized_pl, unrealized_pl / cost_basis * 100.0


@dataclass(frozen=True)
class AccountSnapshot:
    """Immutable point-in-time view of the full Robinhood account.

    ``fetched_at`` is always UTC-aware (``datetime.now(timezone.utc)``).
    Monetary fields are in USD.

    ``buying_power``/``total_equity``/``total_dividends`` are ``None`` when
    the value is unknown -- Robinhood's response lacked the field, or a stored
    row holds NULL (CONSTRAINT #4). ``None`` never means zero: a reader must
    show it as unavailable, or fail closed (e.g. ``execution/queue_builder``
    sizes no BUY against an unknown equity), never treat it as $0.
    """

    positions: dict                    # symbol (str) -> PortfolioPosition
    buying_power: Optional[float]      # unallocated cash available to trade; None = unknown
    total_equity: Optional[float]      # portfolio equity at time of snapshot; None = unknown
    total_dividends: Optional[float]   # paid + reinvested dividends across symbols; None = unknown
    fetched_at: datetime               # UTC-aware timestamp of the live fetch

    # ---- freshness helpers ----

    def age_hours(self) -> float:
        """Floating-point hours elapsed since this snapshot was fetched."""
        delta = datetime.now(timezone.utc) - self.fetched_at
        return delta.total_seconds() / 3600.0

    def is_stale(self, max_age_hours: float = 20.0) -> bool:
        """True when the snapshot is older than *max_age_hours*.

        Callers can surface this to the user ("account data is 25 h old")
        without crashing — stale data is informational, not an error.
        """
        return self.age_hours() > max_age_hours

    # ---- serialization ----

    def to_dict(self) -> dict:
        """Serialize to a plain dict.  No credentials are ever included."""
        return {
            "positions": {sym: pos.to_dict() for sym, pos in self.positions.items()},
            "buying_power": self.buying_power,
            "total_equity": self.total_equity,
            "total_dividends": self.total_dividends,
            # ISO 8601 with timezone offset — round-trips losslessly via fromisoformat
            "fetched_at": self.fetched_at.isoformat(),
        }

    @classmethod
    def from_dict(cls, d: dict) -> "AccountSnapshot":
        """Deserialize from a dict (e.g. parsed from the JSON cache)."""
        positions: dict[str, PortfolioPosition] = {
            sym: PortfolioPosition.from_dict(pos_data)
            for sym, pos_data in d["positions"].items()
        }
        return cls(
            positions=positions,
            # A key that is present but null (an unknown value) stays None; a
            # MISSING key still raises KeyError, so a malformed cache file
            # keeps reading as a cache failure rather than a valid snapshot.
            buying_power=_opt_float(d["buying_power"]),
            total_equity=_opt_float(d["total_equity"]),
            total_dividends=_opt_float(d["total_dividends"]),
            # fromisoformat preserves the tz-offset stored by isoformat()
            fetched_at=datetime.fromisoformat(d["fetched_at"]),
        )


class RobinhoodApprovalRequired(RuntimeError):
    """Raised when a Robinhood login is needed but this call is not permitted
    to attempt one directly — either because no human is available to
    approve the device-approval push notification, or because this call
    happened outside the isolated login worker that alone is allowed to
    reach robin_stocks' login flow. Subclasses ``RuntimeError`` so every
    existing ``except Exception`` dead-letter handler in this codebase keeps
    working unchanged."""


LoginMode = Literal["reject", "device_approval"]


def _login_with(username: str, password: str, *, mode: LoginMode = "reject") -> dict:
    """Perform the actual ``r.login()`` call with explicit credentials.

    No ``mfa_code`` parameter — passing one to ``robin_stocks`` short-
    circuits its device-approval push workflow entirely (Robinhood returns
    an access token directly and never issues the ``verification_workflow``
    this codebase's login flow depends on), so nothing here can offer a
    TOTP/SMS code path any more. See data/robinhood_login_worker.py.

    ``mode="device_approval"`` is the only mode that actually calls
    ``r.login()``, and it is guarded by the ``RH_LOGIN_WORKER`` environment
    marker set ONLY by :mod:`data.robinhood_login_worker` — a structural
    guard so a future caller can't accidentally reach this from an
    unprotected context. The reason: robin_stocks' own device-approval
    prompt loop (``authentication.py``'s ``_validate_sherrif_id``) has no
    timeout of its own, and its SMS/email fallback calls a blocking
    ``input()`` — both are only safe behind a killable subprocess with
    ``stdin`` redirected to ``/dev/null`` (see :mod:`data.robinhood_login`).

    ``mode="reject"`` (the default) raises ``RobinhoodApprovalRequired``
    immediately without ever calling ``r.login()``.
    """
    if mode != "device_approval":
        raise RobinhoodApprovalRequired(
            "Robinhood login requires device approval, which needs a human "
            "watching their phone. This call did not delegate to the "
            "isolated login worker."
        )
    if os.environ.get("RH_LOGIN_WORKER") != "1":
        raise RuntimeError(
            "mode='device_approval' is only permitted inside the isolated "
            "login worker (data.robinhood_login_worker) — see that "
            "module's docstring for why an unprotected call here is unsafe."
        )
    result = r.login(username, password, store_session=True)

    if not isinstance(result, dict) or "access_token" not in result:
        raise RuntimeError(
            "Robinhood login failed — no access_token in login response. "
            "Check the username and password."
        )
    return result


# ---------------------------------------------------------------------------
# Live fetch (private)
# ---------------------------------------------------------------------------

def _fetch_live_snapshot() -> AccountSnapshot:
    """Authenticate and pull a fresh snapshot from Robinhood.  READ ONLY.

    Workflow:
      0. Login (see below — differs depending on whether this process IS
         the isolated login worker).
      1. robin_stocks.load_portfolio_profile() → total equity (and the
         held-securities market_value used in step 2);
         robin_stocks.load_account_profile()   → buying power.
         An empty response from either raises.
      2. robin_stocks.build_holdings() → per-symbol price + quantity + cost.
         Empty while market_value > 0: retried once, then raises.
      3. _fetch_dividend_records() (robin_stocks' dividends endpoint, walked
         page by page; None when the read fails) → correlate paid/reinvested
         totals to symbols via instrument UUID extracted from the dividend
         URL. Unknown dividends are None, never $0.
      4. Parse equity / buying power from the step-1 profiles.
      5. Build PortfolioPosition objects; isolate per-symbol failures.
      6. Return a fully populated AccountSnapshot.

    Login step: robin_stocks' auth state lives only in the process that
    successfully called ``r.login()``, so a real login can ONLY happen
    inside data.robinhood_login_worker's isolated, killable subprocess —
    never directly in this process, since a device-approval prompt can hang
    indefinitely with no timeout of its own. When this function is running
    INSIDE that worker (``RH_LOGIN_WORKER=1``), it performs the real login
    here and proceeds with steps 1-6 in this SAME process. Otherwise, it
    delegates the entire login+fetch to the worker via
    ``data.robinhood_login.login_blocking()`` (bounded by a deadline and
    killable — see that module) and reads back whatever the worker
    persisted, since the worker's own call into
    ``fetch_account_snapshot(force=True)`` already writes both the JSON
    cache and the DB — there is no need to serialize a snapshot across the
    process boundary.

    Per-symbol failures are logged as warnings and the symbol is skipped;
    they never abort the whole snapshot.
    """
    if os.environ.get("RH_LOGIN_WORKER") == "1":
        username = _require_setting("RH_USERNAME")
        password = _require_setting("RH_PASSWORD")
        from data import robinhood_session

        robinhood_session.ensure_session_pickle()
        _login_with(username, password, mode="device_approval")
        robinhood_session.backup_session_pickle()
        logger.info("Robinhood login succeeded.")
    else:
        from data.robinhood_login import login_blocking

        login_blocking(mode="refresh")
        cached = _read_cache()
        if cached is not None:
            return cached
        raise RuntimeError(
            "Robinhood login succeeded but no account snapshot was persisted."
        )

    # ------------------------------------------------------------------ #
    # Portfolio profile (equity) and account profile (buying power).
    #
    # robin_stocks 3.x exposes these at the top-level namespace:
    #   r.load_portfolio_profile() → {"equity": "...", ...}
    #   r.load_account_profile()   → {"buying_power": "...", ...}
    # Fall back to allied fields when the primary field is absent
    # (e.g. outside market hours the "equity" key may be 0 and
    # "extended_hours_equity" carries the current value).
    #
    # robin_stocks' own request_get(..., dataType='indexzero') helper (what
    # both of these call internally) does NOT raise on a non-200 response,
    # a missing "results" key, or an empty "results" list — it swallows the
    # failure and returns bare `None`. Left unchecked, the `or {}` below
    # would silently turn that swallowed failure into an empty dict, and
    # every field read from it would then fall through to a fabricated "0"
    # (CONSTRAINT #4) with no indication anything went wrong — see
    # docs/known_issues/robinhood_snapshot_fabricated_zero_on_swallowed_api_failure.md.
    #
    # A GENUINE response (success OR a real, brand-new empty account) is
    # always a non-empty dict — Robinhood's own "indexzero" record always
    # carries its full field set, with legitimately-zero values still
    # present as real (non-missing) entries. So an EMPTY dict here is an
    # unambiguous signal of a swallowed API failure, never a legitimate
    # empty-account state — the right thing to do is raise and let the
    # existing three-tier DB → JSON-cache → live fallback in
    # fetch_account_snapshot() take over, exactly as it already does for
    # any other live-fetch exception.
    # ------------------------------------------------------------------ #
    portfolio_profile: dict = r.load_portfolio_profile() or {}
    account_profile: dict = r.load_account_profile() or {}

    if not portfolio_profile:
        raise RuntimeError(
            "Robinhood load_portfolio_profile() returned an empty/malformed "
            "response (auth failure, rate limit, or a transient error "
            "swallowed internally by robin_stocks). Refusing to treat this "
            "as a successful live fetch rather than fabricate a $0 equity "
            "reading."
        )
    if not account_profile:
        raise RuntimeError(
            "Robinhood load_account_profile() returned an empty/malformed "
            "response (auth failure, rate limit, or a transient error "
            "swallowed internally by robin_stocks). Refusing to treat this "
            "as a successful live fetch rather than fabricate a $0 buying "
            "power reading."
        )

    # ------------------------------------------------------------------ #
    # Holdings — dict[symbol, {quantity, average_buy_price, price, ...}]
    #
    # build_holdings() returns {} both for an account that holds nothing
    # and whenever one of its own internal calls (positions, or its own
    # separate profile round-trips) fails ("Scenario B" in
    # docs/known_issues/robinhood_snapshot_fabricated_zero_on_swallowed_api_failure.md).
    # The portfolio profile's market_value (securities held, cash excluded)
    # tells them apart: above 0 means the account holds stock, so {} is a
    # failed read. Retry once, then raise into fetch_account_snapshot()'s
    # DB -> JSON-cache fallback rather than persist a fabricated empty book
    # (CONSTRAINT #4). An unknown market_value keeps the old behavior: {}
    # cannot be told apart from a cash-only account then.
    # ------------------------------------------------------------------ #
    holdings: dict = r.build_holdings() or {}
    if not holdings:
        held_value = _opt_float(
            portfolio_profile.get("market_value")
            or portfolio_profile.get("extended_hours_market_value")
        )
        if held_value is not None and held_value > 0:
            logger.warning(
                "Robinhood build_holdings() returned no positions while the "
                "portfolio profile reports $%.2f of securities held; retrying once.",
                held_value,
            )
            holdings = r.build_holdings() or {}
            if not holdings:
                raise RuntimeError(
                    "Robinhood build_holdings() returned no positions twice while "
                    f"the portfolio profile reports ${held_value:.2f} of securities "
                    "held (a failed read swallowed by robin_stocks). Refusing to "
                    "record an empty book for an account that holds stock."
                )

    # Map instrument UUID → symbol for dividend correlation.
    # robin_stocks stores the instrument UUID in holdings[sym]["id"].
    instrument_to_symbol: dict[str, str] = {}
    for symbol, data in holdings.items():
        inst_id: str = str(data.get("id") or "").strip()
        if inst_id:
            instrument_to_symbol[inst_id] = symbol

    # ------------------------------------------------------------------ #
    # Dividends — only 'paid' and 'reinvested' states count as realised.
    # Each dividend record's "instrument" field is a URL:
    #   https://api.robinhood.com/instruments/{uuid}/
    # Extract the UUID from the URL to correlate back to the symbol.
    # ------------------------------------------------------------------ #
    #
    # Unknown is None, never $0 (CONSTRAINT #4): robin_stocks'
    # get_dividends() hands back the same [] for a failed request as for an
    # account with no dividends, and a failed later page silently truncates
    # the list. _fetch_dividend_records() walks the pages itself and returns
    # None for any failed, malformed or truncated read. A paid/reinvested
    # record we cannot parse makes the affected sums unknown too, since
    # skipping it would undercount.
    # ------------------------------------------------------------------ #
    # Per symbol the (amount, record) pairs, not a sum: income on shares already
    # sold is taken out below (dividends_on_held_shares). total_dividends stays
    # the account's lifetime total.
    dividends_by_symbol: dict[str, list[tuple[float, dict]]] = {}
    total_dividends: Optional[float] = 0.0
    unknown_dividend_symbols: set[str] = set()

    dividend_records = _fetch_dividend_records()
    if dividend_records is None:
        total_dividends = None
    else:
        for div in dividend_records:
            if not isinstance(div, dict) or div.get("state") not in ("paid", "reinvested"):
                continue
            inst_url: str = str(div.get("instrument") or "")
            # Extract UUID: strip trailing slash, take last path segment.
            inst_id = inst_url.rstrip("/").rsplit("/", 1)[-1] if inst_url else ""
            sym = instrument_to_symbol.get(inst_id)
            amount = _opt_float(div.get("amount"))
            if amount is None:
                logger.warning(
                    "Dividend record with no usable amount (instrument %s); "
                    "dividends for it are unknown, not $0.", inst_id or "unknown",
                )
                total_dividends = None
                if sym:
                    unknown_dividend_symbols.add(sym)
                continue
            if not inst_id:
                # Cannot tell which symbol it belongs to: the account total is
                # unknown; per-symbol sums stay (it is not one we can identify).
                logger.warning("Dividend record with no instrument; total dividends unknown.")
                total_dividends = None
                continue
            if sym:
                dividends_by_symbol.setdefault(sym, []).append((amount, div))
            if total_dividends is not None:
                total_dividends += amount

    # The fallback order is unchanged (first present, non-empty field wins).
    # What changed: when NO field gives a number, the value is None (unknown),
    # never the old `or "0"` stand-in that read as a real $0 (CONSTRAINT #4).
    # A genuine "0.0000" from Robinhood still parses to 0.0.
    total_equity = _opt_float(
        portfolio_profile.get("equity")
        or portfolio_profile.get("extended_hours_equity")
    )
    buying_power = _opt_float(
        account_profile.get("buying_power")
        or account_profile.get("cash")
    )
    if total_equity is None:
        logger.warning(
            "Robinhood portfolio profile has no usable equity / "
            "extended_hours_equity; total_equity stored as unknown (None)."
        )
    if buying_power is None:
        logger.warning(
            "Robinhood account profile has no usable buying_power / cash; "
            "buying_power stored as unknown (None)."
        )

    # ------------------------------------------------------------------ #
    # Build per-symbol PortfolioPosition objects.
    # Wrap each in try/except: one bad symbol must never abort the rest.
    # ------------------------------------------------------------------ #
    positions: dict[str, PortfolioPosition] = {}
    fills_by_symbol = _load_fills_by_symbol() if dividends_by_symbol else None
    for symbol, data in holdings.items():
        try:
            raw_qty = data.get("quantity")
            if raw_qty is None or raw_qty == "":
                # Kept as a 0-share position, NOT skipped: the tracked
                # universe and the "held now" / recently-closed logic in
                # data/portfolio_sync.py key off this dict, so dropping the
                # holding would untrack the symbol and could record a fake
                # close. 0 shares reads as "not held" to engine/advisory
                # (quantity > 0), the safe direction. Logged so it isn't
                # silent. (An unparseable quantity still raises below and the
                # holding is skipped, as before.)
                logger.warning(
                    "Position %s: Robinhood gave no quantity; kept as 0 shares "
                    "(not held) so the symbol stays tracked.",
                    symbol,
                )
            qty = float(raw_qty or 0.0)
            # None (not 0.0) when Robinhood gave no average cost: shown as
            # unknown, and position_values() then reports no P&L.
            avg_cost = _opt_float(data.get("average_buy_price"))
            # Robinhood's pre-computed equity is used for market_value when
            # available, else qty * price. No usable price -> all four value
            # fields None (unpriced), never 0.0 (see position_values).
            current_price, market_value, unrealized_pl, unrealized_pl_pct = position_values(
                qty, avg_cost, data.get("price"), data.get("equity")
            )
            divs = (
                None if dividend_records is None or symbol in unknown_dividend_symbols
                else dividends_on_held_shares(
                    dividends_by_symbol.get(symbol, []),
                    None if fills_by_symbol is None else fills_by_symbol.get(symbol.upper(), []),
                    qty,
                )
            )
            if divs is None and dividend_records is not None:
                logger.warning(
                    "Position %s: dividends on the shares still held are unknown "
                    "(amount, date or fill history incomplete).", symbol,
                )

            positions[symbol] = PortfolioPosition(
                symbol=symbol,
                quantity=qty,
                average_cost=avg_cost,
                current_price=current_price,
                market_value=market_value,
                unrealized_pl=unrealized_pl,
                unrealized_pl_pct=unrealized_pl_pct,
                dividends_received=divs,
                name=str(data.get("name") or symbol),
            )
        except Exception as exc:
            logger.warning(
                "Skipping position %s — parse error: %s", symbol, exc
            )

    snapshot = AccountSnapshot(
        positions=positions,
        buying_power=buying_power,
        total_equity=total_equity,
        total_dividends=total_dividends,
        fetched_at=datetime.now(timezone.utc),
    )
    logger.info(
        "Live Robinhood snapshot fetched: %d positions, equity=%s, buying_power=%s",
        len(positions),
        "unknown" if total_equity is None else f"{total_equity:.2f}",
        "unknown" if buying_power is None else f"{buying_power:.2f}",
    )
    return snapshot


# ---------------------------------------------------------------------------
# Cache helpers (private)
# ---------------------------------------------------------------------------

def _write_cache(snapshot: AccountSnapshot) -> None:
    """Atomically serialize *snapshot* to _CACHE_PATH (write-then-rename).

    Creates the cache/ directory if it does not exist.  No credentials or
    secret values are ever included in the serialized payload.
    """
    _CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = _CACHE_PATH.with_suffix(".tmp")
    try:
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(snapshot.to_dict(), fh, indent=2)
        tmp.replace(_CACHE_PATH)
        logger.debug("Account snapshot cached → %s", _CACHE_PATH)
    except Exception as exc:
        logger.warning("Failed to write account cache: %s", exc)
        tmp.unlink(missing_ok=True)


def _read_cache() -> Optional[AccountSnapshot]:
    """Load and parse a cached snapshot.

    Returns None if the file is absent, unreadable, or contains invalid JSON
    — the caller decides what to do next (live-fetch or stale-return).
    """
    if not _CACHE_PATH.exists():
        return None
    try:
        with _CACHE_PATH.open("r", encoding="utf-8") as fh:
            return AccountSnapshot.from_dict(json.load(fh))
    except Exception as exc:
        logger.warning("Account cache unreadable (%s) — ignoring.", exc)
        return None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

class NoCachedAccountSnapshot(RuntimeError):
    """No stored account snapshot exists and a live fetch was not allowed.

    Raised by :func:`fetch_account_snapshot` only when every cache tier was
    READ SUCCESSFULLY and was empty — a cold state, not a failure. A cache
    read that itself fails raises a plain ``RuntimeError`` instead, so a
    caller (e.g. ``GET /data/account``: 404 vs 503) can tell "nothing stored
    yet" from "could not read". Subclasses ``RuntimeError`` so every existing
    ``except RuntimeError`` caller keeps working."""


#: Rule-3 state of the auto-refresh login limits (see ``_auto_refresh_login_allowed``):
#: the US/Eastern date of the last failed UNATTENDED (non-forced) login. File-backed
#: so it survives daemon restarts and is shared with the Pilots API process.
_AUTO_REFRESH_STATE_FILENAME = "robinhood_auto_refresh_state.json"


def _now_utc() -> datetime:
    """The clock the auto-refresh login limits read (one seam for tests)."""
    return datetime.now(timezone.utc)


def _auto_refresh_state_path() -> Path:
    return Path(_settings.OUTPUT_DIR) / _AUTO_REFRESH_STATE_FILENAME


def _read_auto_refresh_state() -> dict:
    """The rule-3 state, or ``{}`` when missing or unreadable (never raises)."""
    try:
        path = _auto_refresh_state_path()
        if not path.exists():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as exc:  # noqa: BLE001 -- unreadable state = no failure recorded
        logger.warning("Robinhood auto-refresh state unreadable (%s); treating as none.", exc)
        return {}


def _is_login_in_progress(exc: BaseException) -> bool:
    """True for ``data.robinhood_login.RobinhoodLoginInProgress`` (anywhere in
    the cause chain). Never raises."""
    try:
        from data.robinhood_login import RobinhoodLoginInProgress
    except Exception:  # noqa: BLE001
        return False
    seen = 0
    while exc is not None and seen < 5:
        if isinstance(exc, RobinhoodLoginInProgress):
            return True
        exc = exc.__cause__ or exc.__context__
        seen += 1
    return False


def _record_auto_refresh_failure(now_utc: datetime, exc: BaseException) -> None:
    """Remember that today's (ET) unattended login failed. Never raises."""
    try:
        from reporting.atomic_write import atomic_write_json
        from shared.market_hours import et_session_date

        atomic_write_json(_auto_refresh_state_path(), {
            "failed_et_date": et_session_date(now_utc).isoformat(),
            "reason": f"{type(exc).__name__}: {exc}"[:300],
            "at": now_utc.isoformat(),
        })
    except Exception as write_exc:  # noqa: BLE001
        logger.warning("Robinhood auto-refresh state not saved (%s).", write_exc)


def _clear_auto_refresh_failure() -> None:
    """A live fetch succeeded (any path): unattended logins may run again. Never raises."""
    try:
        path = _auto_refresh_state_path()
        if path.exists():
            path.unlink()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Robinhood auto-refresh state not cleared (%s).", exc)


#: The daemon's scheduled-login state file (desktop/daemon_runtime.py
#: ``_SCHEDULED_LOGIN_STATE_FILENAME``), read here as plain JSON so this module
#: stays off the daemon's import graph.
_SCHEDULED_LOGIN_STATE_FILENAME = "robinhood_scheduled_login_state.json"
#: Scheduled-login outcomes that mean today's morning prompt was sent and not
#: approved (``data.robinhood_login.LoginState`` end states other than success).
_SCHEDULED_LOGIN_UNANSWERED = frozenset({"timeout", "failed", "cancelled"})


def _scheduled_login_state_path() -> Path:
    return Path(_settings.OUTPUT_DIR) / _SCHEDULED_LOGIN_STATE_FILENAME


def _scheduled_login_unanswered_on(day_iso: str) -> bool:
    """True when the daemon's scheduled login ran on ``day_iso`` (ET) and ended
    unanswered or failed. Missing or unreadable state -> False. Never raises.

    Batch review 32 br001: the scheduled login's failure was not counted by
    rule 3, so after an unanswered 08:40 prompt the next cycle sent a second
    prompt and blocked for ``RH_LOGIN_DEADLINE_SECONDS``.
    """
    try:
        path = _scheduled_login_state_path()
        if not path.exists():
            return False
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return False
        return (str(data.get("last_attempted_et_date") or "") == day_iso
                and str(data.get("last_outcome") or "") in _SCHEDULED_LOGIN_UNANSWERED)
    except Exception as exc:  # noqa: BLE001 -- unreadable state = nothing recorded
        logger.debug("scheduled-login state unreadable (%s); treating as none.", exc)
        return False


def _auto_refresh_login_allowed(now_utc: datetime) -> tuple[bool, str]:
    """Whether an UNATTENDED (non-forced) Tier-3 login may start now.

    A device-approval login needs a human to tap approve, so an unattended one
    that nobody answers only sends a phone prompt and blocks its caller for
    ``RH_LOGIN_DEADLINE_SECONDS`` (2026-12-21: five hourly prompts from 04:14 ET
    after a weekend; ``docs/known_issues/robinhood_auto_refresh_prompts_2026_12.md``).
    Rules, in order:

    1. Only on NYSE trading days (``None`` = calendar unavailable -> no: the
       cost of skipping is a stale cache, never a wrong number).
    2. With ``ROBINHOOD_SCHEDULED_LOGIN_ENABLED``, not before
       ``ROBINHOOD_SCHEDULED_LOGIN_TIME_ET``: the scheduled login is the
       morning prompt. An unparseable time skips this rule, as the daemon
       treats it as "scheduled login disabled".
    3. At most one failed unattended attempt per ET day; a successful live
       fetch from any path clears it. The daemon's scheduled login counts as
       that attempt: when it ended unanswered (timeout, failed, cancelled)
       today, no further unattended login runs (batch review 32 br001).

    ``force=True`` callers never reach this. Returns ``(allowed, reason)``.
    """
    from settings import parse_scheduled_login_time
    from settings import settings as _s
    from shared.market_hours import et_session_date, is_nyse_trading_day
    from zoneinfo import ZoneInfo

    today = et_session_date(now_utc)
    trading = is_nyse_trading_day(today)
    if trading is None:
        return False, "auto-refresh login held: NYSE calendar unavailable"
    if not trading:
        return False, f"auto-refresh login held: {today.isoformat()} is not a trading day"
    if _s.ROBINHOOD_SCHEDULED_LOGIN_ENABLED:
        hm = parse_scheduled_login_time(_s.ROBINHOOD_SCHEDULED_LOGIN_TIME_ET)
        if hm is not None:
            now_et = now_utc.astimezone(ZoneInfo("America/New_York"))
            if (now_et.hour, now_et.minute) < hm:
                return False, (f"auto-refresh login held until the scheduled login at "
                               f"{hm[0]:02d}:{hm[1]:02d} ET")
    if _scheduled_login_unanswered_on(today.isoformat()):
        return False, ("auto-refresh login held: today's scheduled login prompt "
                       f"({today.isoformat()}) went unanswered; Settings → Brokers → Refresh still works")
    if _read_auto_refresh_state().get("failed_et_date") == today.isoformat():
        return False, ("auto-refresh login held: an unattended login already went unanswered "
                       f"today ({today.isoformat()}); Settings → Brokers → Refresh still works")
    return True, ""


def _log_served_snapshot_age(snapshot: Any, reason: str) -> None:
    """Say how old the cached snapshot served without a live login is
    (batch review 32 br003: the held path logged no age). WARNING past a day,
    INFO otherwise; an unreadable age says so. Never raises."""
    try:
        age = snapshot.age_hours()
        if age is None or not math.isfinite(float(age)):
            logger.info("Serving the cached Robinhood snapshot (age unknown; %s).", reason)
        elif float(age) > 24.0:
            logger.warning("Serving a cached Robinhood snapshot %.1f h old (%s); holdings "
                           "may be out of date until a login refreshes it.", float(age), reason)
        else:
            logger.info("Serving the cached Robinhood snapshot (age %.1f h).", float(age))
    except Exception as exc:  # noqa: BLE001
        logger.debug("snapshot age unavailable: %s", exc)


def fetch_account_snapshot(
    max_age_hours: float = 20.0,
    force: bool = False,
    *,
    allow_live_fetch: bool = True,
    allow_stale_fallback: bool = True,
) -> AccountSnapshot:
    """Return a Robinhood account snapshot, using a daily cache when fresh.

    Parameters
    ----------
    max_age_hours:
        Maximum acceptable cache age.  Default 20 h ensures a morning run
        always fetches fresh data while same-day repeat calls use the cache
        (avoiding repeated TOTP logins and Robinhood network calls).
    force:
        When True, bypass the cache unconditionally and re-authenticate +
        re-fetch from Robinhood even if a fresh cache exists.
    allow_live_fetch:
        When False, Tier 3 (live login) is skipped for THIS call only,
        regardless of ``settings.ROBINHOOD_AUTO_REFRESH_ENABLED`` — the
        best available cached snapshot is returned instead (stale or not),
        raising only when no cache exists at all.  Unlike
        ``ROBINHOOD_AUTO_REFRESH_ENABLED`` (an operator-wide setting
        affecting every caller — GUI panels, the daemon's scheduled login, the
        Pilots API), this is a per-call opt-out for callers that should
        never attempt a device-approval login regardless of the global
        setting — e.g. a headless backfill script resolving the universe
        via :func:`data.portfolio_sync.resolve_universe`, which only needs
        *a* universe, not a fresh one, and must never spawn a login worker
        nobody is watching to approve.  Has no
        effect when ``force=True`` (an explicit "I want it now" request
        always takes precedence, exactly like ``ROBINHOOD_AUTO_REFRESH_ENABLED``).

    allow_stale_fallback:
        When False, a failed live fetch RE-RAISES instead of returning the
        stale DB/JSON snapshot (default True: every existing caller keeps the
        degrade-to-cache behaviour). For a caller whose success means "a
        login/fetch just worked" (``data/robinhood_login_worker.py``'s
        refresh): returning the cache there reports a failed login as ok.

    Returns
    -------
    AccountSnapshot
        A fully populated snapshot.  On live-fetch failure when a cache
        exists, returns the cached (possibly stale) snapshot — is_stale()
        will be True and age_hours() will reflect the true age.  Only
        raises when the live fetch fails AND no cache exists at all.

    Cache behaviour:
        First call of the day → authenticates, fetches, writes cache, returns.
        Subsequent same-day calls → returns instantly from cache, NO network.
        force=True → always re-authenticates and refreshes cache, regardless
            of settings.ROBINHOOD_AUTO_REFRESH_ENABLED (this is the explicit
            "I want it now" override — see the Pilots API's POST
            /brokerage/refresh, which Settings → Brokers calls).
        Live-fetch failure + cache present → returns stale cache, logs warning.
        Live-fetch failure + no cache     → raises the original exception.

    settings.ROBINHOOD_AUTO_REFRESH_ENABLED=False, or allow_live_fetch=False:
        Tier 3 (live fetch) is skipped entirely whenever force=False — the
        best available cached snapshot is returned regardless of staleness,
        and no Robinhood login is attempted. Only force=True ever logs in.
    """
    # ---- Tier 1: DB-first read (fastest — no JSON I/O, no network) ----
    if not force:
        try:
            from data.historical_store import HistoricalStore
            _store = HistoricalStore()
            _db_snap = _store.latest_account_snapshot()
            if _db_snap is not None and not _db_snap.is_stale(max_age_hours):
                logger.info(
                    "Using DB-cached account snapshot (age %.1fh)",
                    _db_snap.age_hours(),
                )
                return _db_snap
        except Exception as _exc:
            logger.debug("DB snapshot read failed, falling through: %s", _exc)

    # ---- Tier 2: JSON cache ----
    if not force:
        cached = _read_cache()
        if cached is not None and not cached.is_stale(max_age_hours):
            logger.info(
                "Using cached Robinhood snapshot (age %.1f h < %.1f h limit).",
                cached.age_hours(),
                max_age_hours,
            )
            return cached

    # ---- Tier 3: live fetch (skipped when auto-refresh is disabled, or the
    # caller opted out of a live fetch for this call via allow_live_fetch) ----
    if not force:
        from settings import settings as _settings

        reason: Optional[str] = None
        if not _settings.ROBINHOOD_AUTO_REFRESH_ENABLED:
            reason = "ROBINHOOD_AUTO_REFRESH_ENABLED=False"
        elif not allow_live_fetch:
            reason = "allow_live_fetch=False"
        else:
            _allowed, _why = _auto_refresh_login_allowed(_now_utc())
            if not _allowed:
                reason = _why
        if reason is not None:
            logger.info(
                "%s — skipping live Robinhood login, returning best available "
                "cached snapshot regardless of staleness. To fetch fresh data "
                "on demand, open Settings → Brokers and press Refresh (approve "
                "the device prompt on your phone), or enable "
                "ROBINHOOD_SCHEDULED_LOGIN_ENABLED for the daemon's "
                "weekday-morning login.",
                reason,
            )
            _db_error: Optional[Exception] = None
            try:
                from data.historical_store import HistoricalStore
                _db_snap = HistoricalStore().latest_account_snapshot(raise_on_error=True)
                if _db_snap is not None:
                    _log_served_snapshot_age(_db_snap, reason)
                    return _db_snap
            except Exception as _exc:
                _db_error = _exc
                logger.debug("DB snapshot read failed, falling through: %s", _exc)
            cached = _read_cache()
            if cached is not None:
                _log_served_snapshot_age(cached, reason)
                return cached
            if _db_error is None and _CACHE_PATH.exists():
                # The JSON cache file is there but did not parse (_read_cache
                # logged why): unreadable, not absent.
                _db_error = ValueError(f"{_CACHE_PATH.name} exists but is unreadable")
            if _db_error is not None:
                # A tier could not be READ: that is a failure, not a cold
                # state, so it must not surface as "no snapshot yet".
                raise RuntimeError(
                    "Account snapshot store unreadable "
                    f"({type(_db_error).__name__}: {_db_error}) and no JSON cache; "
                    f"{reason} prevents a live fetch."
                ) from _db_error
            raise NoCachedAccountSnapshot(
                f"No cached Robinhood account snapshot available and {reason} "
                "prevents a live fetch. Open Settings → Brokers and press "
                "Refresh (approve the device prompt on your phone), or enable "
                "ROBINHOOD_SCHEDULED_LOGIN_ENABLED for the daemon's "
                "weekday-morning login, to fetch one."
            )

    try:
        snapshot = _fetch_live_snapshot()
        _write_cache(snapshot)
        try:
            from data.historical_store import HistoricalStore
            _store = HistoricalStore()
            _store.save_account_snapshot(snapshot)
        except Exception as _exc:
            logger.warning("DB snapshot write failed (non-fatal): %s", _exc)
        _clear_auto_refresh_failure()
        return snapshot
    except Exception as exc:
        logger.error("Live Robinhood fetch failed: %s", exc)
        if not force and not _is_login_in_progress(exc):
            # Rule 3 of _auto_refresh_login_allowed: no more unattended tries today.
            # A login already in progress elsewhere sent no prompt of ours, so
            # it does not use up the day's attempt (batch review 32 br004).
            _record_auto_refresh_failure(_now_utc(), exc)
        if not allow_stale_fallback:
            raise
        # Check both fallback tiers, DB first then JSON — same order as the
        # "auto-refresh disabled" branch above, so a JSON-cache-missing-but-
        # DB-present split (e.g. a LOCAL_DATA_ROOT/worktree desync — see
        # docs/known_issues/forecast_tracker_local_data_root_split.md for a
        # prior instance of exactly this class of gap) is still resilient
        # here instead of falling straight through to a raise.
        try:
            from data.historical_store import HistoricalStore
            _db_snap = HistoricalStore().latest_account_snapshot()
            if _db_snap is not None:
                logger.warning(
                    "Returning stale DB-cached Robinhood snapshot (age %.1f h) "
                    "after live-fetch failure.",
                    _db_snap.age_hours(),
                )
                return _db_snap
        except Exception as _exc:
            logger.debug("DB snapshot read failed, falling through: %s", _exc)
        cached = _read_cache()
        if cached is not None:
            logger.warning(
                "Returning stale Robinhood snapshot (age %.1f h) after live-fetch failure.",
                cached.age_hours(),
            )
            return cached
        # No cache and no live data — propagate so the caller can handle it.
        raise


def account_snapshot_to_robinhood_positions(
    snapshot: Optional[AccountSnapshot],
) -> dict[str, RobinhoodPositionDTO]:
    """Convert an AccountSnapshot's positions into the RobinhoodPositionDTO shape
    that main_orchestrator.py's run_pipeline(robinhood_positions=...) parameter
    expects (dto_models.RobinhoodPositionDTO: ticker, shares, average_cost,
    total_dividends).

    This is a pure field-mapping adapter -- no network calls, no fabrication:
    quantity -> shares, average_cost -> average_cost (both already USD/per-share
    in PortfolioPosition), dividends_received -> total_dividends. Returns an
    empty dict for an empty/None snapshot (never raises -- CONSTRAINT #6).
    """
    try:
        if snapshot is None or not snapshot.positions:
            return {}
        return {
            symbol: RobinhoodPositionDTO(
                ticker=symbol,
                shares=pos.quantity,
                average_cost=pos.average_cost,
                total_dividends=pos.dividends_received,
            )
            for symbol, pos in snapshot.positions.items()
        }
    except Exception as exc:
        logger.warning("account_snapshot_to_robinhood_positions failed: %s", exc)
        return {}


def logout() -> None:
    """Log out of the active Robinhood session.

    Errors are swallowed and logged; logout failure must never crash the
    analysis pipeline.
    """
    try:
        r.logout()
        logger.info("Robinhood session logged out.")
    except Exception as exc:
        logger.warning("Robinhood logout error (ignored): %s", exc)
