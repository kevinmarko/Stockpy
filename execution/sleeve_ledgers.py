"""Routing for the paper-sleeve runners across the main and sleeves ledgers.

PR 2 of the paper-sleeves ledger (``.claude/paper_sleeves_ledger_implementation_plan.md``):
the forward-test (``execution/forward_test_sleeves.py``), signal-module
(``execution/module_sleeves.py``) and S3 rule-arm (``execution/rule_arm_sleeves.py``)
runners each build one :class:`SleeveLedgers` per cycle with :func:`resolve`.

Modes (keyed to the ET session date and the sticky marker,
``execution/paper_sleeves_ledger.entries_moved_reason``):

``MODE_MAIN``
    The switch has not happened (date unset or not reached, no marker): the
    runner trades the main account exactly as before. Only the main ledger is
    read.
``MODE_ROUTED``
    The switch is in effect and the sleeves ledger is open: entries open only
    on the sleeves ledger; an exit goes to the ledger holding the position
    (legacy positions on main wind down there; the forward-test sleeves close
    theirs at the switch and reopen on the sleeves ledger, operator Q3). Reads
    are the union of both ledgers' rows for the runner's own ids. Before its
    first routed order the runner records the switch marker
    (:meth:`SleeveLedgers.ensure_marked`), at the real wall clock.
``MODE_ENTRIES_BLOCKED``
    The switch is in effect (or its marker could not be read) but the sleeves
    ledger is disabled or unavailable, or the switch state itself is unknown:
    no sleeve entry anywhere (fail closed); exits of positions on main still
    run, positions on the sleeves ledger (when it can be read) still exit.

Pricing (F7, zero extra FMP calls): every open symbol of both ledgers that the
runner will mark is read from the tables first and priced with ONE
``pilots.price_provider.get_latest_prices`` call; the ledgers' own marks then
hit its TTL cache. On main only the runner's own legacy rows are marked
(``PaperAccountStore.get_open_positions_for_strategies``), never
main_pipeline's book.

Orders: one ``PreTradeRiskGate`` / ``OrderManager`` per ledger
(:meth:`SleeveLedgers.order_manager`), the runner's single
``RateWindowPacer`` across both. The client_order_id timestamp bucket of a
sleeves-ledger order is offset by :data:`SLEEVES_COID_OFFSET` (F9), so the
same (sleeve, symbol, side, qty) in one minute never shares an id across the
two ledgers. Legacy exits on main are judged without a main account snapshot
(only risk-increasing orders need one, and main never gets one from a sleeve
after the switch), which also keeps main_pipeline's book unmarked here.

Paper only. Never raises from :func:`resolve` (an unexpected error leaves the
runner in ``MODE_ENTRIES_BLOCKED`` when the switch is in effect, else
``MODE_MAIN``).
"""
from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from settings import settings

logger = logging.getLogger(__name__)

MAIN = "main"
SLEEVES = "sleeves"

MODE_MAIN = "main"
MODE_ROUTED = "routed"
MODE_ENTRIES_BLOCKED = "entries_blocked"

#: F9: client_order_id timestamp offset for orders on the sleeves ledger. A
#: whole number of 60 s buckets, far past any flip bump (+60 s), so a
#: sleeves-ledger id never equals a main-ledger id of the same intent.
SLEEVES_COID_OFFSET = timedelta(days=366)

#: Skip reason when no sleeve entry can open anywhere.
SKIP_LEDGER_UNAVAILABLE = "sleeves_ledger_unavailable"


def _wall_clock_utc() -> datetime:
    """The real time (UTC). Module level so tests can pin it."""
    return datetime.now(timezone.utc)


def sleeve_order_rate() -> int:
    """Orders per minute for the paper sleeves' own risk gates and pacers
    (``PAPER_SLEEVES_MAX_ORDER_RATE_PER_MIN``). main_pipeline's
    ``MAX_ORDER_RATE_PER_MIN`` does not apply to the sleeves."""
    return int(getattr(settings, "PAPER_SLEEVES_MAX_ORDER_RATE_PER_MIN", 60))


def coid_timestamp(ts: datetime, ledger: str) -> datetime:
    """The client_order_id timestamp for an order on ``ledger`` (F9)."""
    return ts + SLEEVES_COID_OFFSET if ledger == SLEEVES else ts


def tag(position: Any, ledger: str) -> Any:
    """Mark ``position`` with the ledger it was read from (``.ledger``)."""
    try:
        setattr(position, "ledger", ledger)
    except Exception:  # noqa: BLE001 -- a frozen fake: the caller keeps it as is
        pass
    return position


def ledger_of(position: Any) -> str:
    """The ledger a position was read from (main when untagged)."""
    return str(getattr(position, "ledger", MAIN) or MAIN)


@dataclass
class SleeveLedgers:
    """The two ledgers one sleeve runner trades in one cycle."""

    main: Any
    sleeves: Any = None
    mode: str = MODE_MAIN
    #: ``entries_moved_reason``'s answer ("date" / "marker" / "unreadable" / None).
    moved_reason: Optional[str] = None
    #: Why entries are blocked (MODE_ENTRIES_BLOCKED), else None.
    blocked_reason: Optional[str] = None
    marker: Optional[Dict[str, Any]] = None
    actor: str = "sleeve_runner"
    dry_run: bool = False
    _oms: Dict[str, Any] = field(default_factory=dict)
    #: A table read on the sleeves ledger raised this cycle: it is no longer read
    #: (:meth:`stores`), and entries are blocked (:meth:`union_call_guarded`).
    _sleeves_unreadable: bool = False

    # -- what goes where -----------------------------------------------------
    @property
    def routed(self) -> bool:
        return self.mode == MODE_ROUTED

    @property
    def switched(self) -> bool:
        """The switch is in effect (routed or entries blocked after it)."""
        return self.mode != MODE_MAIN

    @property
    def entries_allowed(self) -> bool:
        return self.mode != MODE_ENTRIES_BLOCKED

    @property
    def entry_ledger(self) -> Optional[str]:
        if self.mode == MODE_MAIN:
            return MAIN
        return SLEEVES if self.mode == MODE_ROUTED else None

    def broker(self, ledger: str) -> Any:
        return self.sleeves if ledger == SLEEVES else self.main

    def store(self, ledger: str) -> Any:
        return getattr(self.broker(ledger), "store", None)

    def ledgers(self) -> List[str]:
        """The ledgers this cycle reads: main, plus sleeves once switched (when open)."""
        out = [MAIN]
        if self.switched and self.sleeves is not None:
            out.append(SLEEVES)
        return out

    def stores(self) -> List[Tuple[str, Any]]:
        return [(lg, self.store(lg)) for lg in self.ledgers()
                if self.store(lg) is not None
                and not (lg == SLEEVES and self._sleeves_unreadable)]

    def entry_broker(self) -> Any:
        lg = self.entry_ledger
        return None if lg is None else self.broker(lg)

    # -- orders ---------------------------------------------------------------
    def order_manager(self, ledger: str, *, risk_skip: Any, factory: Any = None) -> Any:
        """One OrderManager (with its own PreTradeRiskGate) per ledger."""
        if ledger not in self._oms:
            if factory is not None:
                self._oms[ledger] = factory(self.broker(ledger))
            else:
                from execution.order_manager import OrderManager
                from execution.risk_gate import PreTradeRiskGate

                gate = PreTradeRiskGate(max_order_rate_per_min=sleeve_order_rate())
                self._oms[ledger] = OrderManager(self.broker(ledger), dry_run=self.dry_run,
                                                 risk_gate=gate, risk_skip=risk_skip)
        return self._oms[ledger]

    def ensure_marked(self, may_persist: Any = None) -> Optional[Dict[str, Any]]:
        """Record the sticky switch marker (insert-once, at the real wall
        clock) before the first routed order. No-op unless routed, on a dry
        run, or when the cycle may not persist. Never raises."""
        if not self.routed or self.dry_run:
            return self.marker
        if self.marker is not None:
            return self.marker
        try:
            if may_persist is not None and not bool(may_persist()):
                return None
        except Exception:  # noqa: BLE001 -- unknown: write nothing
            return None
        from execution import paper_sleeves_ledger as psl

        main_engine = getattr(self.store(MAIN), "engine", None)
        # Once recorded the marker is cached in-process (``switch_marker``): a
        # known one means no write attempt (create_all + inspect + SELECT) per
        # runner per cycle. A failed or empty read falls through to the insert.
        try:
            known = psl.switch_marker(engine=main_engine)
        except Exception:  # noqa: BLE001 -- unknown: mark_switched is insert-once anyway
            known = None
        if known is not None:
            self.marker = known
            return self.marker

        res = psl.mark_switched(_wall_clock_utc(), actor=self.actor,
                                engine=getattr(self.store(MAIN), "engine", None))
        if res.get("ok"):
            self.marker = res.get("marker")
        else:
            logger.warning("paper sleeves ledger: switch marker not recorded (%s)", res.get("reason"))
        return self.marker

    # -- reads (union) ---------------------------------------------------------
    def main_open_ids(self, pred: Any) -> List[str]:
        """Open strategy ids on the MAIN ledger for which ``pred(id)`` is
        true, from the table only (a family's legacy sleeves). Raises on a
        database error."""
        fn = getattr(self.store(MAIN), "open_strategy_ids", None)
        if not callable(fn):
            return []
        return [i for i in fn() if pred(i)]

    async def open_positions(self, ids: Sequence[str], *, all_sleeves: bool = True) -> Dict[str, List[Any]]:
        """``{ledger: [PositionSnapshot tagged with .ledger]}``.

        Main: before the switch the whole main book (as the runners always
        read it, marked by the broker); after it only the rows of ``ids``
        (``get_open_positions_for_strategies``). Sleeves: every open row
        (``all_sleeves``; the forward-test short reserve needs them) after
        the switch. One ``get_latest_prices`` call over the union first
        (F7). A main read failure raises (the runner fails as before); a
        sleeves read failure leaves the sleeves list missing (the caller
        blocks entries)."""
        out: Dict[str, List[Any]] = {}
        if not self.switched:
            pos = await self.main.get_open_positions()
            out[MAIN] = [tag(p, MAIN) for p in pos]
            return out
        await asyncio.to_thread(self._prewarm_prices, list(ids))
        main_store = self.store(MAIN)
        fn = getattr(main_store, "get_open_positions_for_strategies", None)
        if callable(fn):
            pos = await asyncio.to_thread(fn, list(ids))
        else:
            wanted = set(ids)
            pos = [p for p in await self.main.get_open_positions()
                   if getattr(p, "strategy_id", None) in wanted]
        out[MAIN] = [tag(p, MAIN) for p in pos]
        if self.sleeves is not None:
            try:
                spos = await self.sleeves.get_open_positions()
                if not all_sleeves:
                    wanted = set(ids)
                    spos = [p for p in spos if getattr(p, "strategy_id", None) in wanted]
                out[SLEEVES] = [tag(p, SLEEVES) for p in spos]
            except Exception as exc:  # noqa: BLE001 -- unknown sleeves book: no entries
                logger.error("paper sleeves ledger: open positions unreadable (%s); no sleeve "
                             "entries this cycle", exc)
                self.block(f"sleeves ledger positions unreadable: {type(exc).__name__}")
        return out

    def _prewarm_prices(self, ids: Sequence[str]) -> None:
        syms: set = set()
        main_store = self.store(MAIN)
        try:
            rows = main_store.open_positions_by_strategy(list(ids)) or {}
            syms |= {str(r.get("symbol") or "").upper() for v in rows.values() for r in v}
        except Exception as exc:  # noqa: BLE001 -- the marks below fetch their own
            logger.debug("sleeve ledgers: main legacy symbols unreadable (%s)", exc)
        sstore = self.store(SLEEVES) if self.sleeves is not None else None
        if sstore is not None:
            try:
                syms |= set(sstore.open_symbols())
            except Exception as exc:  # noqa: BLE001
                logger.debug("sleeve ledgers: sleeves symbols unreadable (%s)", exc)
        syms.discard("")
        if not syms:
            return
        try:
            from data.paper_account_store import _fetch_stock_prices

            _fetch_stock_prices(sorted(s.split()[0] for s in syms))
        except Exception as exc:  # noqa: BLE001 -- best effort: the marks fetch their own
            logger.debug("sleeve ledgers: price prewarm failed (%s)", exc)

    async def account(self, ledger: str) -> Any:
        return await self.broker(ledger).get_account()

    def block(self, reason: str) -> None:
        """Switch to MODE_ENTRIES_BLOCKED (fail closed) with ``reason``."""
        if self.mode == MODE_MAIN:
            return
        self.mode = MODE_ENTRIES_BLOCKED
        self.blocked_reason = self.blocked_reason or reason

    def union_call_guarded(self, method: str, *args: Any) -> Any:
        """:meth:`union_call`, degrading when only the sleeves ledger is the
        problem: a read that raises once the switch is in effect leaves the
        sleeves ledger unread for the rest of the cycle, blocks entries
        everywhere (fail closed) and returns what main alone answers, so exits
        on main still run. A main failure still raises (as before)."""
        try:
            return self.union_call(method, *args)
        except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
            if not (self.switched and self.sleeves is not None and not self._sleeves_unreadable):
                raise
            logger.warning("paper sleeves ledger: %s read failed (%s: %s); no sleeve entries "
                           "this cycle, exits continue on what is readable", method,
                           type(exc).__name__, exc)
            self._sleeves_unreadable = True
            self.block(f"sleeves ledger read failed: {type(exc).__name__}")
            return self.union_call(method, *args)

    def union_call(self, method: str, *args: Any) -> Any:
        """Call ``store.<method>(*args)`` on every read ledger and merge:
        dicts of numbers summed per key (``{sid: {"realized_pnl": ..}}`` or
        ``{sid: float}``), sets/lists unioned, ``{key: value}`` maps merged.
        Raises when any ledger raises (callers already fail closed on that)."""
        merged: Any = None
        for _lg, st in self.stores():
            fn = getattr(st, method, None)
            if not callable(fn):
                continue
            got = fn(*args)
            merged = _merge(merged, got)
        return merged


def _merge(a: Any, b: Any) -> Any:
    if a is None:
        return b
    if b is None:
        return a
    if isinstance(a, set) or isinstance(b, set):
        return set(a) | set(b)
    if isinstance(a, list) and isinstance(b, list):
        return a + b
    if isinstance(a, dict) and isinstance(b, dict):
        out = dict(a)
        for k, v in b.items():
            if k not in out:
                out[k] = v
            else:
                out[k] = _merge_value(out[k], v)
        return out
    return a


def _merge_value(a: Any, b: Any) -> Any:
    if isinstance(a, bool) or isinstance(b, bool):
        return a or b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a + b
    if isinstance(a, dict) and isinstance(b, dict):
        out = dict(a)
        for k, v in b.items():
            if k not in out:
                out[k] = v
            elif isinstance(v, (int, float)) and not isinstance(v, bool) and \
                    isinstance(out[k], (int, float)) and not isinstance(out[k], bool):
                out[k] = out[k] + v
            elif isinstance(v, str) and isinstance(out[k], str):
                out[k] = max(out[k], v)  # e.g. last_exit_ts (ISO strings sort)
            elif out[k] is None:
                out[k] = v
        return out
    if isinstance(a, list) and isinstance(b, list):
        return a + b
    return a


async def resolve(
    now: Optional[datetime],
    *,
    main_broker: Any,
    sleeves_broker: Any = None,
    quote_book: Any = None,
    actor: str = "sleeve_runner",
    dry_run: bool = False,
) -> SleeveLedgers:
    """The ledgers for one runner cycle. Never raises."""
    led = SleeveLedgers(main=main_broker, actor=actor, dry_run=dry_run)
    try:
        from execution import paper_sleeves_ledger as psl

        engine = getattr(getattr(main_broker, "store", None), "engine", None)
        reason = await asyncio.to_thread(psl.entries_moved_reason, now, engine=engine)
        led.moved_reason = reason
        if reason is None:
            return led
        if reason == psl.MOVED_UNREADABLE:
            led.mode = MODE_ENTRIES_BLOCKED
            led.blocked_reason = "switch marker unreadable: no sleeve entries this cycle (fail closed)"
        else:
            led.mode = MODE_ROUTED
        if sleeves_broker is None:
            sleeves_broker = await asyncio.to_thread(psl.open_sleeves_broker, quote_book=quote_book)
        led.sleeves = sleeves_broker
        if sleeves_broker is None:
            _url, why = psl.sleeves_ledger_url()
            led.block(f"{SKIP_LEDGER_UNAVAILABLE}: {why or 'the sleeves ledger could not be opened'}")
            logger.error("paper sleeves ledger unavailable after the switch: no sleeve entries "
                         "this cycle; exits on the main account still run (%s)", led.blocked_reason)
        if reason == psl.MOVED_BY_MARKER:
            led.marker = await asyncio.to_thread(psl.switch_marker, engine=engine)
        return led
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.error("sleeve ledgers: could not resolve the switch (%s)", exc)
        if led.mode != MODE_MAIN:
            led.block(f"switch resolution failed: {type(exc).__name__}")
        return led


def finite(x: Any) -> float:
    try:
        f = float(x)
    except (TypeError, ValueError):
        return float("nan")
    return f if math.isfinite(f) else float("nan")


def iter_ids(ids: Iterable[str]) -> List[str]:
    return sorted({str(i) for i in ids if i})
