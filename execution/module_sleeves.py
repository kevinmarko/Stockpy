"""Paper signal-module sleeves: every registered SignalModule, on the paper ledger.

Each ``SignalModule`` registered in ``signals/registry.py::global_registry``
becomes its own long-only sleeve in the main FMP paper account, ``strategy_id``
= ``"module/<module name>"`` (``execution/module_sleeve_ids.py``), plus one
control sleeve, ``"module/control_random"``, that holds random names from the
same universe. The point is a realized paper record per module: does buying
what this module ranks highest beat buying at random?

Selection (once per ET session)
    At the first regular-hours cycle of a session that has per-module scores,
    each module's sleeve targets the ``MODULE_SLEEVE_TOP_K`` universe names with
    the highest RAW module score, among strictly positive scores only. Fewer
    positives -> it holds fewer, never padded with non-positive names. Within
    an exact tie a name the sleeve already holds (and may keep) comes first,
    then a deterministic hash of (session, module, symbol), never the
    alphabet; a tie at the cutoff is disclosed in the selection's ``note``.
    This is what lets a binary or few-valued per-stock signal (aroon_trend,
    macd_momentum, relative_strength: +1/-1; dividend_quality: +0.4/0/-1;
    graham_value: +1/-0.33/-0.67) trade: its many tied positives are a real
    selection against its zeros and negatives, and holding the tied names
    already owned keeps the sleeve from churning its book every session.
    A held name leaves when it drops out of the top K or after
    ``MODULE_SLEEVE_MAX_HOLD_DAYS`` weekdays (then it is not re-bought that
    session). The scores are this cycle's ``StrategyEvalStep`` per-module
    outputs, the same rows ``signal_module_scores_daily`` records, read from
    the cycle context (never the DB): nothing after the cycle's own data is
    read, so selection is lookahead-free. The session's selection is frozen
    in ``OUTPUT_DIR/module_sleeves/module_sleeve_targets.json``; later cycles
    of the same session only retry what has not filled yet.

    A module is skipped (its held names kept, except those past max hold)
    when its scores are all zero / unmeasured, when it scored nothing this
    cycle, or when it is market-level: more positives than K and EVERY scored
    symbol has the same score (no cross-sectional dispersion, so no stock
    ranking to test). Tied positives next to zeros or negatives are not
    market-level (before 2026-11-30 they were skipped, so five stock-picking
    modules never traded). The reason is reported, never a guess
    (CONSTRAINT #4): "no scores this cycle" carries the score payload's
    ``unscored`` reason when StrategyEvalStep recorded one (every output a
    missing-input placeholder: lgbm_ranker's undeployable model,
    forecast_alignment's missing / fallback forecasts; pre_compute disabled
    or raised), and a module that declares ``SignalModule.sleeve_note``
    (macro_regime, regime_multiplier, edge_garch: overlays and penalties,
    not pickers) gets it appended. Notes never change a selection. "No
    positive score" is a measured answer (with its zero / negative counts):
    the sleeve then exits what it holds.

    The control draws ``K`` names (minus those it keeps) from the session's
    scored universe with a RNG seeded by the session date: deterministic,
    and independent of any score.

Sizing
    sleeve equity = ``MODULE_SLEEVE_CASH`` + the sleeve's realized P&L (net of
    costs) + unrealized P&L. A new entry buys ``equity / K`` at the live quote
    (6 dp); held names are not resized. New exposure stops when all module
    sleeves together would pass ``MODULE_SLEEVE_MAX_ACCOUNT_FRACTION`` of
    account equity (admitted round-robin by rank across sleeves, so a tight
    cap trims every sleeve's tail rather than starving the sleeves that sort
    last), and a buy may spend only the cash beyond the forward-test
    sleeves' short reserve. This step runs after main_pipeline's orders and
    the forward-test sleeves, so both get the account's cash first.

Gates
    Same as the forward-test sleeves: ``MODULE_SLEEVES_ENABLED``,
    ``ADVISORY_ONLY`` off, ``resolve_broker_backend()`` (None when going live:
    nothing is placed), regular US hours, then OrderManager + kill switch +
    PreTradeRiskGate per order, minus the regime vetoes while
    ``FORWARD_TEST_SKIP_REGIME_GATES`` is on
    (``sleeve_risk_skip_keeping_missing_macro``: the macro check stays on
    when the cycle's macro data is unavailable, a missing-data fail-closed
    rather than a regime veto, as for main_pipeline). Orders
    are paced under ``PAPER_SLEEVES_MAX_ORDER_RATE_PER_MIN`` (``RateWindowPacer``) and each
    is judged at its own submission time. The pipeline step checks the
    synthetic / abandoned-cycle gate. One failing order never stops the
    others (CONSTRAINT #6); an active kill switch stops them all.

Isolation from main_pipeline
    Module-sleeve trades never count toward the feature freeze (only
    ``main_pipeline``), are never bridged into ``transactions_store``
    (``PaperAccountStore._bridge_exclusion_reason``), are not in
    ``MODEL_TRADE_STRATEGIES`` (Kelly, the ML paper features) and never enter
    main_pipeline's risk context (``is_paper_sleeve_strategy``).
"""
from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
import math
import os
import random
import re
import tempfile
import time as _time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional

import numpy as np

from execution.forward_test_sleeves import (
    SHORT_COLLATERAL_CUSHION,
    PlannedOrder,
    SleevePlan,
    SleeveState,
    _json_num,
    _qty,
    apply_gross_cap,
    sleeve_equity,
    sleeve_income_by_strategy,
    sleeve_risk_skip_keeping_missing_macro,
    sleeve_short_reserve,
)
from execution.module_sleeve_ids import (
    CONTROL_MODULE,
    CONTROL_SLEEVE_ID,
    is_module_sleeve_strategy,
    module_of,
    module_sleeve_id,
)
from settings import settings

logger = logging.getLogger("ModuleSleeves")

TARGETS_DIRNAME = "module_sleeves"
TARGETS_FILENAME = "module_sleeve_targets.json"

#: Below this spread of positive scores a module's ranking is arbitrary
#: (degenerate-std guard convention: never an exact equality).
_NO_DISPERSION = 1e-12

#: Symbols the sleeves may trade: plain equity tickers (no index or FX codes).
_SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")

#: Share of PIPELINE_STEP_TIMEOUT_SECONDS the order loop may use; what is
#: left over is reported "deferred" and retried by the next cycle.
_DEADLINE_FRACTION = 0.8

CLOSE_LEFT_TOP_K = "left_top_k"
CLOSE_MAX_HOLD = "max_hold"
CLOSE_NOT_IN_UNIVERSE = "not_in_universe"


# ---------------------------------------------------------------------------
# Selection (pure)
# ---------------------------------------------------------------------------

@dataclass
class ModuleSelection:
    """One sleeve's targets for a session. ``targets`` rows are
    ``{"symbol", "rank", "raw_score"}`` (rank/score None for a name the
    sleeve keeps without a fresh ranking). ``exit_reasons`` maps a held
    symbol that must go to its close reason."""
    strategy_id: str
    module: str
    targets: List[Dict[str, Any]] = field(default_factory=list)
    exit_reasons: Dict[str, str] = field(default_factory=dict)
    skip: Optional[str] = None
    n_scored: int = 0
    n_positive: int = 0
    #: How a tie at the top-K cutoff was resolved (None: no tie at the cutoff).
    note: Optional[str] = None

    @property
    def target_symbols(self) -> List[str]:
        return [t["symbol"] for t in self.targets]


def _tiebreak(session_date: date, module: str, symbol: str) -> str:
    return hashlib.sha256(f"{session_date.isoformat()}:{module}:{symbol}".encode()).hexdigest()


def _entry_et_date(entry_ts: datetime) -> date:
    from shared.market_hours import et_session_date

    return et_session_date(entry_ts)


def held_too_long(entry_ts: Optional[datetime], session_date: date, max_hold_days: int) -> bool:
    """True when a position opened at ``entry_ts`` (naive UTC, as stored) has
    been held ``max_hold_days`` weekdays or more by ``session_date``. An
    unknown entry time counts as expired: its age cannot be shown to be
    within the limit (fail closed toward exiting, never holding forever)."""
    if entry_ts is None:
        return True
    try:
        held = int(np.busday_count(_entry_et_date(entry_ts), session_date))
    except Exception:  # noqa: BLE001 -- unreadable timestamp
        return True
    return held >= int(max_hold_days)


def _clean_scores(scores: Optional[Mapping[str, Any]]) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for sym, s in (scores or {}).items():
        try:
            f = float(s)
        except (TypeError, ValueError):
            continue
        key = str(sym).upper()
        if math.isfinite(f) and _SYMBOL_RE.fullmatch(key):
            out[key] = f
    return out


def _expired(held: Mapping[str, Optional[datetime]], session_date: date,
             max_hold_days: int) -> List[str]:
    return sorted(s for s, ts in held.items() if held_too_long(ts, session_date, max_hold_days))


def _with_note(reason: str, *notes: Optional[str]) -> str:
    extra = [n for n in notes if n]
    return f"{reason}: {'; '.join(extra)}" if extra else reason


def select_top_k(
    module: str,
    scores: Optional[Mapping[str, Any]],
    *,
    k: int,
    session_date: date,
    held: Optional[Mapping[str, Optional[datetime]]] = None,
    max_hold_days: int,
    unscored_reason: Optional[str] = None,
    sleeve_note: Optional[str] = None,
) -> ModuleSelection:
    """One module sleeve's targets from this session's raw scores. Pure.

    ``held`` maps each symbol the sleeve holds to its entry time.
    ``unscored_reason`` (why the module recorded no score this cycle, from
    the score payload) and ``sleeve_note`` (the module's own
    ``SignalModule.sleeve_note``) only enrich a skip reason; they never
    change which names are picked."""
    sid = module_sleeve_id(module)
    held = {str(s).upper(): ts for s, ts in (held or {}).items()}
    expired = _expired(held, session_date, max_hold_days)
    sel = ModuleSelection(sid, module, exit_reasons={s: CLOSE_MAX_HOLD for s in expired})
    finite = _clean_scores(scores)
    sel.n_scored = len(finite)
    positives = {s: v for s, v in finite.items() if v > 0}
    sel.n_positive = len(positives)

    def _keep(reason: str) -> ModuleSelection:
        # Unmeasured this session: keep what is held (bar max hold).
        sel.skip = reason
        sel.targets = [{"symbol": s, "rank": None, "raw_score": _json_num(finite.get(s))}
                       for s in sorted(held) if s not in sel.exit_reasons]
        return sel

    if scores is None or not finite:
        return _keep(_with_note("no scores this cycle", unscored_reason, sleeve_note))
    if all(abs(v) < _NO_DISPERSION for v in finite.values()):
        return _keep(_with_note("all scores zero or unmeasured", sleeve_note))
    if not positives:
        n_zero = sum(1 for v in finite.values() if abs(v) < _NO_DISPERSION)
        sel.skip = _with_note(
            f"no positive score this session ({len(finite)} scored: {n_zero} zero, "
            f"{len(finite) - n_zero} negative)", sleeve_note)
        for s in held:
            sel.exit_reasons.setdefault(s, CLOSE_LEFT_TOP_K)
        return sel
    # Market-level: EVERY scored symbol has the same score, so there is no
    # stock selection to test. A module whose positives tie but that scores
    # other names zero or negative DOES select (a binary pass/fail signal):
    # it is ranked below, the tie at the cutoff broken deterministically.
    if len(positives) > k and (max(finite.values()) - min(finite.values())) < _NO_DISPERSION:
        return _keep(_with_note(
            "market-level signal: every scored symbol has the same score "
            "(no cross-sectional dispersion, no stock ranking to test)", sleeve_note))
    # Highest score first. Within an exact tie a name the sleeve already holds
    # (and may keep) comes first, so a binary signal's sleeve does not churn
    # its whole book every session; then a hash of (session, module, symbol),
    # never the alphabet. All inputs are this session's: lookahead-free.
    incumbent = {s for s in held if s not in sel.exit_reasons}
    ranked = sorted(positives, key=lambda s: (-positives[s], s not in incumbent,
                                              _tiebreak(session_date, module, s)))
    eligible = [s for s in ranked if s not in sel.exit_reasons]  # past max hold: not re-bought
    for rank, s in enumerate(eligible[:k], start=1):
        sel.targets.append({"symbol": s, "rank": rank, "raw_score": positives[s]})
    if len(eligible) > k:
        cut = positives[eligible[k - 1]]
        tied = [s for s in eligible if abs(positives[s] - cut) < _NO_DISPERSION]
        if len(tied) > 1 and abs(positives[eligible[k]] - cut) < _NO_DISPERSION:
            n_in = sum(1 for t in sel.targets if abs(t["raw_score"] - cut) < _NO_DISPERSION)
            kept = sum(1 for t in sel.targets if t["symbol"] in incumbent
                       and abs(t["raw_score"] - cut) < _NO_DISPERSION)
            sel.note = (f"{len(tied)} names tied at score {cut:g} for the last {n_in} of "
                        f"{k} slots: {kept} kept as held, the rest by a per-session hash")
    keep = set(sel.target_symbols)
    for s in held:
        if s not in keep:
            sel.exit_reasons.setdefault(s, CLOSE_LEFT_TOP_K)
    return sel


def control_seed(session_date: date) -> int:
    digest = hashlib.sha256(f"{CONTROL_SLEEVE_ID}|{session_date.isoformat()}".encode()).hexdigest()
    return int(digest[:16], 16)


def select_control(
    universe: Iterable[str],
    *,
    k: int,
    session_date: date,
    held: Optional[Mapping[str, Optional[datetime]]] = None,
    max_hold_days: int,
) -> ModuleSelection:
    """The random control sleeve's targets. Keeps held names still in the
    universe (bar max hold) and fills up to K with names drawn by an RNG
    seeded only by the session date. Pure and deterministic."""
    held = {str(s).upper(): ts for s, ts in (held or {}).items()}
    uni = sorted({str(s).upper() for s in universe if _SYMBOL_RE.fullmatch(str(s).upper())})
    expired = _expired(held, session_date, max_hold_days)
    sel = ModuleSelection(CONTROL_SLEEVE_ID, CONTROL_MODULE,
                          exit_reasons={s: CLOSE_MAX_HOLD for s in expired})
    sel.n_scored = len(uni)
    if not uni:
        sel.skip = "no scored universe this cycle"
        sel.targets = [{"symbol": s, "rank": None, "raw_score": None}
                       for s in sorted(held) if s not in sel.exit_reasons]
        return sel
    uni_set = set(uni)
    kept = []
    for s in sorted(held):
        if s in sel.exit_reasons:
            continue
        if s not in uni_set:
            sel.exit_reasons[s] = CLOSE_NOT_IN_UNIVERSE
            continue
        kept.append(s)
    kept = kept[:k]
    for s in held:
        if s not in kept:
            sel.exit_reasons.setdefault(s, CLOSE_LEFT_TOP_K)
    pool = [s for s in uni if s not in held]
    n_new = max(0, min(k - len(kept), len(pool)))
    picks = random.Random(control_seed(session_date)).sample(pool, n_new) if n_new else []
    sel.targets = ([{"symbol": s, "rank": None, "raw_score": None} for s in kept]
                   + [{"symbol": s, "rank": i + 1, "raw_score": None} for i, s in enumerate(picks)])
    return sel


# ---------------------------------------------------------------------------
# Planning (pure)
# ---------------------------------------------------------------------------

@dataclass
class ModuleSleevePlan(SleevePlan):
    #: Per-symbol reasons a target was not bought (no quote, qty rounds to 0).
    notes: List[str] = field(default_factory=list)


def plan_module_sleeve(
    sel: ModuleSelection,
    positions: Mapping[str, SleeveState],
    *,
    realized_pnl: float,
    income_pnl: float = 0.0,
    quotes: Mapping[str, float],
    sleeve_cash: float,
    k: int,
    session_date: date,
) -> ModuleSleevePlan:
    """The orders taking one sleeve from ``positions`` (symbol -> state, longs)
    to its selection: sells first (closing), then equal-weight buys of the
    targets it does not hold. Pure."""
    nan = float("nan")
    held = {s: st for s, st in positions.items() if st.held_qty and st.held_qty > 0}
    unrealized = sum(float(st.unrealized_pl) for st in held.values())
    # Dividend income (paper corporate actions) is part of the sleeve's money.
    equity = sleeve_equity(sleeve_cash, realized_pnl + income_pnl, unrealized)
    plan = ModuleSleevePlan(sel.strategy_id, equity, nan, skip=sel.skip)
    targets = set(sel.target_symbols)
    for s in sorted(held):
        if s in targets:
            continue
        reason = sel.exit_reasons.get(s, CLOSE_LEFT_TOP_K)
        plan.orders.append(PlannedOrder(sel.strategy_id, "sell", held[s].held_qty, False, True,
                                        0.0, symbol=s, meta={"close_reason": reason}))
    buys = [t for t in sel.targets if t["symbol"] not in held]
    if not buys:
        return plan
    if any(st.mark_is_estimated for st in held.values()):
        plan.skip = "position mark is estimated (no live quote): no new entries"
        return plan
    if not (math.isfinite(equity) and equity > 0):
        plan.skip = "sleeve equity is not positive"
        return plan
    # Size new names at equity / k, but never past the sleeve's free cash:
    # equity minus what the names it keeps are worth now (sells this cycle free
    # their value). Without the cap, kept names that appreciated would push the
    # sleeve past 100% of its own equity, borrowing from the rest of the account.
    kept_value = sum(float(st.market_value) for s, st in held.items() if s in targets)
    free_cash = equity - kept_value
    if not (math.isfinite(free_cash) and free_cash > 0):
        plan.skip = "no free sleeve cash: kept positions already use the sleeve's equity"
        return plan
    per_name = min(equity / max(1, int(k)), free_cash / len(buys))
    for t in buys:
        s = t["symbol"]
        px = quotes.get(s, nan)
        try:
            px = float(px)
        except (TypeError, ValueError):
            px = nan
        if not (math.isfinite(px) and px > 0):
            plan.notes.append(f"{s}: no live quote")
            continue
        qty = _qty(per_name / px)
        if qty <= 0:
            plan.notes.append(f"{s}: quantity rounds to zero")
            continue
        plan.orders.append(PlannedOrder(
            sel.strategy_id, "buy", qty, False, False, qty, symbol=s,
            meta={"rank": t.get("rank"), "raw_score": t.get("raw_score"), "k": int(k),
                  "session_date": session_date.isoformat(), "n_positive": sel.n_positive}))
    return plan


# ---------------------------------------------------------------------------
# Targets file (frozen per session)
# ---------------------------------------------------------------------------

@dataclass
class ModuleSleeveReport:
    ran: bool
    reason: Optional[str]
    generated_at: str
    session_date: Optional[str] = None
    #: True when this cycle reused the session's frozen selection.
    selection_reused: bool = False
    skipped_risk_checks: List[str] = field(default_factory=list)
    #: Orders not submitted before the step's deadline (retried next cycle).
    deferred: int = 0
    #: ``{strategy_id: {"module", "targets", "exit_reasons", "skip",
    #: "n_scored", "n_positive"}}`` -- the session's frozen selection.
    selections: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    sleeves: List[Dict[str, Any]] = field(default_factory=list)
    #: Paper session the orders were for: "regular" / "pre" / "post".
    paper_session: Optional[str] = None
    #: execution/sleeve_ledgers.py mode: "main" (before the paper-sleeves
    #: switch), "routed" or "entries_blocked" (with the reason).
    ledger_mode: Optional[str] = None
    ledger_blocked_reason: Optional[str] = None


def targets_path(output_dir: Path) -> Path:
    return Path(output_dir) / TARGETS_DIRNAME / TARGETS_FILENAME


def write_targets_file(report: ModuleSleeveReport, output_dir: Path) -> None:
    """Atomic write of the latest report (session selection + order status)."""
    out = Path(output_dir) / TARGETS_DIRNAME
    out.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=out, prefix=".mod_", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(asdict(report), fh, indent=2, default=str, allow_nan=False)
        os.replace(tmp, out / TARGETS_FILENAME)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def read_frozen_selections(output_dir: Optional[Path], session_date: date) -> Dict[str, ModuleSelection]:
    """The selection frozen earlier this session, or {} (no file, another
    session, unreadable). Never raises."""
    if output_dir is None:
        return {}
    try:
        raw = json.loads(targets_path(output_dir).read_text(encoding="utf-8"))
        if raw.get("session_date") != session_date.isoformat():
            return {}
        out: Dict[str, ModuleSelection] = {}
        for sid, row in (raw.get("selections") or {}).items():
            if not is_module_sleeve_strategy(sid):
                continue
            out[sid] = ModuleSelection(
                sid, str(row.get("module") or module_of(sid)),
                targets=[dict(t) for t in row.get("targets") or [] if t.get("symbol")],
                exit_reasons={str(k): str(v) for k, v in (row.get("exit_reasons") or {}).items()},
                skip=row.get("skip"), n_scored=int(row.get("n_scored") or 0),
                n_positive=int(row.get("n_positive") or 0), note=row.get("note"))
        return out
    except Exception:  # noqa: BLE001 -- missing / corrupt: select afresh
        return {}


def _selection_row(sel: ModuleSelection) -> Dict[str, Any]:
    return {"module": sel.module, "targets": sel.targets, "exit_reasons": sel.exit_reasons,
            "skip": sel.skip, "n_scored": sel.n_scored, "n_positive": sel.n_positive,
            "note": sel.note}


# ---------------------------------------------------------------------------
# Running against the paper broker
# ---------------------------------------------------------------------------

def registered_modules() -> List[str]:
    """Names of every registered SignalModule, or [] when the registry cannot
    be read (the sleeves then use the modules present in the scores)."""
    try:
        from signals.registry import global_registry

        return sorted(str(n) for n in global_registry.get_all().keys())
    except Exception as exc:  # noqa: BLE001
        logger.warning("module sleeves: signal registry unreadable (%s)", exc)
        return []


def module_sleeve_notes() -> Dict[str, str]:
    """``{module: SignalModule.sleeve_note}`` for every registered module that
    declares one (a market-level overlay, a sizing carrier, a risk penalty),
    or {} when the registry cannot be read. Never raises."""
    try:
        from signals.registry import global_registry

        return {str(n): str(getattr(m, "sleeve_note", "") or "")
                for n, m in global_registry.get_all().items()
                if getattr(m, "sleeve_note", "")}
    except Exception as exc:  # noqa: BLE001
        logger.warning("module sleeves: signal registry unreadable for notes (%s)", exc)
        return {}


def select_all(
    scores_by_module: Mapping[str, Mapping[str, Any]],
    *,
    modules: Iterable[str],
    held_by_sleeve: Mapping[str, Mapping[str, Optional[datetime]]],
    k: int,
    session_date: date,
    max_hold_days: int,
    unscored: Optional[Mapping[str, str]] = None,
    notes: Optional[Mapping[str, str]] = None,
) -> Dict[str, ModuleSelection]:
    """Every sleeve's selection for the session (modules + control). Pure.

    ``unscored`` / ``notes`` (module -> text) only enrich skip reasons."""
    unscored = unscored or {}
    notes = notes or {}
    out: Dict[str, ModuleSelection] = {}
    names = set(modules) | set(scores_by_module)
    names |= {m for m in (module_of(s) for s in held_by_sleeve) if m and m != CONTROL_MODULE}
    for module in sorted(names):
        try:
            sid = module_sleeve_id(module)
        except ValueError:
            continue
        if module == CONTROL_MODULE:
            continue
        out[sid] = select_top_k(module, scores_by_module.get(module), k=k,
                                session_date=session_date, held=held_by_sleeve.get(sid),
                                max_hold_days=max_hold_days,
                                unscored_reason=unscored.get(module),
                                sleeve_note=notes.get(module))
    universe = set()
    for sc in scores_by_module.values():
        universe |= set(_clean_scores(sc))
    out[CONTROL_SLEEVE_ID] = select_control(universe, k=k, session_date=session_date,
                                            held=held_by_sleeve.get(CONTROL_SLEEVE_ID),
                                            max_hold_days=max_hold_days)
    return out


def _scores_from_payload(payload: Any) -> Optional[Dict[str, Dict[str, float]]]:
    if not isinstance(payload, Mapping):
        return None
    scores = payload.get("scores")
    if not isinstance(scores, Mapping) or not scores:
        return None
    return {str(m): dict(v) for m, v in scores.items() if isinstance(v, Mapping)}


def _unscored_from_payload(payload: Any) -> Dict[str, str]:
    """The payload's ``{module: why it has no score}`` block, or {}."""
    if not isinstance(payload, Mapping):
        return {}
    raw = payload.get("unscored")
    if not isinstance(raw, Mapping):
        return {}
    return {str(m): str(v) for m, v in raw.items() if v}


async def run_module_sleeves(
    *,
    scores_payload: Any,
    macro_dto: Any = None,
    now: Optional[datetime] = None,
    dry_run: bool = False,
    broker: Any = None,
    market_open: Optional[Callable[[datetime], bool]] = None,
    may_persist: Optional[Callable[[], bool]] = None,
    output_dir: Optional[Path] = None,
    pacer: Any = None,
    clock: Callable[[], float] = _time.monotonic,
    deadline_s: Optional[float] = None,
    modules: Optional[Iterable[str]] = None,
    quote_book: Any = None,
    sleeves_broker: Any = None,
) -> ModuleSleeveReport:
    """Select (or reuse the session's frozen selection) and place the paper
    orders. Never raises.

    Sessions: the paper session clock (``shared.market_hours.paper_session``
    with ``market_open(now)`` as the regular reading when given) opens the
    regular and the pre/post extended sessions. In pre/post every price is the
    shared ``quote_book``'s (execution/extended_quotes.py; the broker step's
    book, or one made here): BUYs sized and limited off the ask, SELLs
    limited off the bid, each a LIMIT with ``session`` set; a name with no
    usable quote is skipped with the book's reason. The selection stays
    frozen per ET date, so the day's first tradable cycle (often 04:00 ET
    pre-market) picks the session's names.

    ``may_persist`` (the step passes ``should_persist(ctx)``) is re-checked
    right before every write (the frozen selection, start-of-day equity, each
    paper order), so a run left going after a step timeout never writes or
    trades for an abandoned cycle. ``output_dir`` None means no targets-file IO at all.

    Ledgers (``execution/sleeve_ledgers.py``): before the paper-sleeves
    switch everything trades ``broker`` (the main account) as before. From
    the switch, buys open on the sleeves ledger (``sleeves_broker``, or the
    one ``execution/paper_sleeves_ledger.py`` opens), a sell goes to the
    ledger holding the name (legacy names on main wind down there, max-hold
    counted from their original entry), the selection, max-hold and "never
    re-buy a held name" read both ledgers, and the cash, the short reserve and
    the gross cap's base are the sleeves ledger's (gross counts both).
    Sleeves ledger unavailable: no buys anywhere, sells still run."""
    now = now or datetime.now(timezone.utc)
    report = ModuleSleeveReport(False, None, now.isoformat())
    t0 = clock()

    def _may_persist() -> bool:
        return may_persist is None or bool(may_persist())

    try:
        if not getattr(settings, "MODULE_SLEEVES_ENABLED", True):
            report.reason = "MODULE_SLEEVES_ENABLED is off"
            return report
        if getattr(settings, "ADVISORY_ONLY", True):
            report.reason = "ADVISORY_ONLY: paper order submission is quarantined"
            return report
        from execution.broker_selection import resolve_broker_backend

        if resolve_broker_backend() is None:
            report.reason = "going live: the automated paper path places no orders"
            return report
        from execution import extended_quotes as eq
        from shared.market_hours import et_session_date

        # paper_session may call FMP market hours: off the event loop. A clock
        # failure falls back to the regular reading (open -> regular, else closed).
        paper_sess = await asyncio.to_thread(
            eq.paper_session_or_regular, now, market_open, label="module sleeves")
        if paper_sess is None:
            report.reason = "US market closed"
            return report
        ext = paper_sess if eq.is_extended(paper_sess) else None
        report.paper_session = paper_sess
        session = et_session_date(now)
        report.session_date = session.isoformat()
        k = max(1, int(getattr(settings, "MODULE_SLEEVE_TOP_K", 5)))
        max_hold = max(1, int(getattr(settings, "MODULE_SLEEVE_MAX_HOLD_DAYS", 10)))
        sleeve_cash = float(getattr(settings, "MODULE_SLEEVE_CASH", 1500.0))
        cap_frac = float(getattr(settings, "MODULE_SLEEVE_MAX_ACCOUNT_FRACTION", 0.40))

        if ext is not None and quote_book is None:
            quote_book = eq.ExtendedQuoteBook()
        if broker is None:
            from execution.fmp_paper_broker import FMPPaperBroker

            broker = FMPPaperBroker(quote_book=quote_book)
        from execution import sleeve_ledgers as slg

        # Which ledger(s) this cycle trades (execution/sleeve_ledgers.py).
        led = await slg.resolve(now, main_broker=broker, sleeves_broker=sleeves_broker,
                                quote_book=quote_book, actor="module_sleeves", dry_run=dry_run)
        if led.routed:
            # The first routed cycle records the sticky switch marker.
            await asyncio.to_thread(led.ensure_marked, _may_persist)
        report.ledger_mode = led.mode
        report.ledger_blocked_reason = led.blocked_reason
        legacy_ids = (await asyncio.to_thread(led.main_open_ids, is_module_sleeve_strategy)
                      if led.switched else [])
        by_ledger = await led.open_positions(legacy_ids)
        open_pos = by_ledger.get(slg.MAIN, [])
        # The book the start-of-day rule and the short reserve read: the main
        # account before the switch, the sleeves ledger's after it.
        ledger_book = open_pos if not led.switched else by_ledger.get(slg.SLEEVES, [])
        mod_pos = [p for p in open_pos + by_ledger.get(slg.SLEEVES, [])
                   if is_module_sleeve_strategy(p.strategy_id)]
        held_ids = sorted({p.strategy_id for p in mod_pos})
        entry_ts = await asyncio.to_thread(led.union_call_guarded, "open_position_entry_ts_by_strategy",
                                           held_ids) or {}
        held_by_sleeve: Dict[str, Dict[str, Optional[datetime]]] = {}
        states: Dict[str, Dict[str, SleeveState]] = {}
        #: (sleeve, SYMBOL) -> {ledger: qty}: where a sell has to go.
        held_on: Dict[tuple, Dict[str, float]] = {}
        for p in mod_pos:
            sym = str(p.symbol).upper()
            held_by_sleeve.setdefault(p.strategy_id, {})[sym] = entry_ts.get((p.strategy_id, sym))
            lg = slg.ledger_of(p)
            on = held_on.setdefault((p.strategy_id, sym), {})
            on[lg] = on.get(lg, 0.0) + float(p.qty)
            prev = states.setdefault(p.strategy_id, {}).get(sym)
            if prev is None:
                states[p.strategy_id][sym] = SleeveState(
                    held_qty=float(p.qty), avg_entry_price=float(p.avg_entry_price),
                    market_value=float(p.market_value), unrealized_pl=float(p.unrealized_pl),
                    mark_is_estimated=bool(getattr(p, "mark_is_estimated", False)))
            else:
                # Held on both ledgers (never planned: a name held anywhere is
                # never re-bought): one combined state, sold on each ledger.
                logger.warning("module sleeves %s: %s is held on both ledgers", p.strategy_id, sym)
                prev.held_qty += float(p.qty)
                prev.market_value += float(p.market_value)
                prev.unrealized_pl += float(p.unrealized_pl)
                prev.mark_is_estimated = prev.mark_is_estimated or bool(
                    getattr(p, "mark_is_estimated", False))

        selections = read_frozen_selections(output_dir, session)
        if selections:
            report.selection_reused = True
        else:
            scores = _scores_from_payload(scores_payload)
            if scores is None:
                report.reason = "no per-module scores this cycle"
                return report
            mods = list(modules) if modules is not None else registered_modules()
            selections = select_all(scores, modules=mods, held_by_sleeve=held_by_sleeve,
                                    k=k, session_date=session, max_hold_days=max_hold,
                                    unscored=_unscored_from_payload(scores_payload),
                                    notes=module_sleeve_notes())
        # A sleeve holding names but missing from a frozen selection (it
        # bought after the file was written) keeps them until next session.
        for sid in held_ids:
            if sid not in selections:
                m = module_of(sid) or ""
                selections[sid] = ModuleSelection(
                    sid, m, targets=[{"symbol": s, "rank": None, "raw_score": None}
                                     for s in sorted(held_by_sleeve.get(sid, {}))],
                    skip="not in this session's selection: holding")
        report.selections = {sid: _selection_row(sel) for sid, sel in sorted(selections.items())}
        if output_dir is not None and not report.selection_reused and _may_persist():
            await asyncio.to_thread(write_targets_file, report, Path(output_dir))

        all_ids = sorted(selections)
        stats = await asyncio.to_thread(led.union_call_guarded, "closed_trade_stats_by_strategy", all_ids) or {}

        # A guarded read may have blocked entries above: report the final mode.
        report.ledger_mode = led.mode
        report.ledger_blocked_reason = led.blocked_reason

        def _income() -> Dict[str, float]:
            out_: Dict[str, float] = {}
            for _lg, st_ in led.stores():
                for k_, v_ in sleeve_income_by_strategy(st_, all_ids).items():
                    out_[k_] = out_.get(k_, 0.0) + float(v_)
            return out_

        income = await asyncio.to_thread(_income)

        # Live quotes only for names a sleeve may buy (the fill price).
        want = sorted({t["symbol"] for sid, sel in selections.items() for t in sel.targets
                       if t["symbol"] not in states.get(sid, {})})
        quotes: Dict[str, float] = {}
        # Extended sessions: the bid of every held name (the price a sell
        # gets) and each name's book reason when it has no usable quote.
        bids: Dict[str, float] = {}
        ext_reasons: Dict[str, Optional[str]] = {}
        if ext is not None:
            held_syms = sorted({sym for st_ in states.values() for sym in st_})
            nb = eq.session_not_before(now, ext)

            def _ext_quotes():
                # One bounded prefetch of the union (held first: exits), then
                # memo reads only: no FMP call after the deadline. Held names
                # are re-read for SELLs with the exit spread cap (memo only).
                got_ = eq.prefetch_then_peek(quote_book, held_syms + list(want), not_before=nb,
                                             may_continue=_may_persist)
                held_ = {s_: eq.call_with_exit(quote_book.peek, s_, not_before=nb)
                         for s_ in held_syms}
                return got_, held_

            try:
                got, held_got = await asyncio.to_thread(_ext_quotes)
            except Exception as exc:  # noqa: BLE001 -- no quotes: nothing is priced
                logger.warning("module sleeves: extended quotes failed (%s)", exc)
                got = {sym: (None, eq.EXT_FETCH_FAILED) for sym in set(want) | set(held_syms)}
                held_got = {sym: (None, eq.EXT_FETCH_FAILED) for sym in held_syms}
            for sym, (q, why) in got.items():
                ext_reasons[sym] = why
                if q is not None and sym in want:
                    quotes[sym] = float(q.ask)
            for sym, (q, why) in held_got.items():
                if q is None:
                    if sym not in want:
                        ext_reasons[sym] = why
                    continue
                bids[sym] = float(q.bid)
        else:
            quote_fn = getattr(broker, "get_live_quote_price", None)
            for sym in want:
                if quote_fn is None:
                    break
                try:
                    px = float(await quote_fn(sym))
                except Exception as exc:  # noqa: BLE001 -- no quote -> no buy
                    logger.debug("module sleeves: quote for %s failed (%s)", sym, exc)
                    continue
                if math.isfinite(px) and px > 0:
                    quotes[sym] = px

        plans: List[ModuleSleevePlan] = []
        for sid in all_ids:
            sel = selections[sid]
            realized = float((stats.get(sid) or {}).get("realized_pnl") or 0.0)
            plans.append(plan_module_sleeve(sel, states.get(sid, {}), realized_pnl=realized,
                                            income_pnl=float(income.get(sid, 0.0)),
                                            quotes=quotes, sleeve_cash=sleeve_cash, k=k,
                                            session_date=session))
        if ext is not None:
            # A pick with no usable extended-hours quote names the book's reason.
            for p in plans:
                p.notes = [
                    (f"{n} ({ext_reasons.get(n.split(':', 1)[0]) or eq.EXT_NOT_FETCHED})"
                     if n.endswith(": no live quote") else n)
                    for n in p.notes
                ]

        if not led.switched:
            account = await broker.get_account()
        elif led.sleeves is not None and slg.SLEEVES in by_ledger:
            account = await led.account(slg.SLEEVES)
        else:
            account = None
        if led.switched and not led.entries_allowed:
            # Fail closed: no buys anywhere; sells still run where held.
            for p in plans:
                if any(not o.closing for o in p.orders):
                    p.orders = [o for o in p.orders if o.closing]
                    p.skip = f"no sleeve entries: {led.blocked_reason}"
        # After the switch the cap's base is the sleeves ledger's equity and
        # the gross counts both ledgers' module positions (legacy included).
        equity = float(getattr(account, "equity", float("nan")))
        current_gross = 0.0
        for p in mod_pos:
            try:
                current_gross += abs(float(p.market_value))
            except (TypeError, ValueError):
                current_gross = float("nan")
        if math.isfinite(equity) and equity > 0 and math.isfinite(current_gross):
            def _price_of(o: PlannedOrder) -> float:
                if o.closing:  # the position's own mark frees its room
                    st = states.get(o.strategy_id, {}).get(o.symbol)
                    if st is None or not st.held_qty:
                        return float("nan")
                    return abs(float(st.market_value)) / abs(float(st.held_qty))
                return quotes.get(o.symbol, float("nan"))

            # Round-robin by rank, like the order loop below: a tight cap
            # trims every sleeve's lowest ranks first instead of starving the
            # sleeves that sort last alphabetically.
            apply_gross_cap(plans, current_gross=current_gross, cap=cap_frac * equity,
                            price=_price_of, cap_name="MODULE_SLEEVE_MAX_ACCOUNT_FRACTION",
                            round_robin=True)
        else:
            for p in plans:
                if any(not o.closing for o in p.orders):
                    p.orders = [o for o in p.orders if o.closing]
                    p.skip = "account equity or sleeve gross unknown: no new module-sleeve exposure"

        from execution.broker_base import OrderIntent, OrderPriority, OrderSide, OrderType
        from execution.kill_switch import KillSwitchActiveError
        from execution.order_manager import OrderManager
        from execution.priority_queue import RateWindowPacer
        from execution.risk_gate import PreTradeRiskGate, RiskContext
        from execution import start_of_day_equity as sod

        # Same start-of-day rule as main_pipeline (execution/unpriced_marks.py
        # for a book with cost-basis marks).
        def _record_sod():
            if account is None:
                return None
            kw = {} if not led.switched else {"ledger": slg.SLEEVES}
            return sod.for_risk_gate(account, ledger_book, now, record=bool(_may_persist()), **kw)

        start_of_day_equity = await asyncio.to_thread(_record_sod)

        # Missing macro data keeps the macro check on (sw111).
        risk_skip = sleeve_risk_skip_keeping_missing_macro(macro_dto)
        report.skipped_risk_checks = sorted(risk_skip)
        if not led.switched:
            gate = PreTradeRiskGate(max_order_rate_per_min=slg.sleeve_order_rate())
            om_main = OrderManager(broker, dry_run=dry_run, risk_gate=gate, risk_skip=risk_skip)

            def _om(_ledger: str) -> Any:
                return om_main
        else:
            def _om(ledger_: str) -> Any:
                return led.order_manager(ledger_, risk_skip=risk_skip)
        # One pacer for the run, across both ledgers' gates.
        pacer = pacer if pacer is not None else RateWindowPacer(slg.sleeve_order_rate())
        if deadline_s is None:
            deadline_s = _DEADLINE_FRACTION * float(
                getattr(settings, "PIPELINE_STEP_TIMEOUT_SECONDS", 1800) or 1800)
        pos_by_sleeve: Dict[tuple, list] = {}
        for p in mod_pos:
            pos_by_sleeve.setdefault((p.strategy_id, slg.ledger_of(p)), []).append(p)

        try:
            cash_now = float(getattr(account, "cash", float("nan")))
        except (TypeError, ValueError):
            cash_now = float("nan")
        _any_short, ft_reserve = sleeve_short_reserve(ledger_book)
        entry_ledger = led.entry_ledger or slg.SLEEVES

        def _sell_legs(o: PlannedOrder) -> List[PlannedOrder]:
            # Before the switch every sell is on main. After it, one sell per
            # ledger holding the name, main (the legacy position) first.
            if not led.switched:
                return [o]
            # Each leg sells exactly what that ledger holds: a planned sell is
            # always a full exit. Never ``_qty`` (truncation to 1e-6) here: a
            # held 10.9374989999997 then sold 10.937498 and left ~1e-6 of dust,
            # and that dust (9.99999997e-07) truncated to a 0.0 order the broker
            # rejected every cycle, so it never closed (CRM, 2026-12-08).
            on = held_on.get((o.strategy_id, o.symbol)) or {}
            legs = [dataclasses.replace(o, qty=float(q), meta={**(o.meta or {}), "ledger": lg})
                    for lg in (slg.MAIN, slg.SLEEVES) for q in [on.get(lg, 0.0)] if q > 0]
            return legs or [dataclasses.replace(o, meta={**(o.meta or {}), "ledger": entry_ledger})]

        # Exits first (they free cash and gross), then entries round-robin by
        # rank so no sleeve's whole book waits behind another's.
        sells = [leg for p in plans for o in p.orders if o.closing for leg in _sell_legs(o)]
        buy_lists = [[o for o in p.orders if not o.closing] for p in plans]
        buys: List[PlannedOrder] = []
        for i in range(max((len(b) for b in buy_lists), default=0)):
            buys.extend(b[i] for b in buy_lists if i < len(b))

        results: Dict[str, List[Dict[str, Any]]] = {}
        halted = False

        def _note(o: PlannedOrder, status: str, error: Optional[str] = None) -> None:
            results.setdefault(o.strategy_id, []).append(
                {"symbol": o.symbol, "side": o.side, "qty": o.qty, "status": status,
                 "error": error, **({"close_reason": o.meta.get("close_reason")}
                                    if o.closing and o.meta else {}),
                 **({"ledger": _ledger_of_order(o)} if led.switched else {})})

        def _ledger_of_order(o: PlannedOrder) -> str:
            if not led.switched:
                return slg.MAIN
            return (o.meta or {}).get("ledger") or entry_ledger

        for o in sells + buys:
            if halted:
                _note(o, "skipped", "kill switch active")
                continue
            if not _may_persist():
                # An abandoned cycle (the step timed out, the cycle ended)
                # places nothing more: a paper order is a durable write too.
                _note(o, "skipped", "cycle abandoned")
                continue
            if clock() - t0 > deadline_s:
                report.deferred += 1
                _note(o, "deferred", "step deadline: retried next cycle")
                continue
            px = quotes.get(o.symbol, float("nan"))
            if ext is not None and o.closing:
                px = bids.get(o.symbol, float("nan"))
                if not math.isfinite(px):
                    _note(o, "skipped", ext_reasons.get(o.symbol) or eq.EXT_NOT_FETCHED)
                    continue
            if ext is not None and not o.closing and not math.isfinite(px):
                _note(o, "skipped", ext_reasons.get(o.symbol) or eq.EXT_NOT_FETCHED)
                continue
            if not o.closing:
                need = o.qty * px * (1.0 + SHORT_COLLATERAL_CUSHION)
                free = cash_now - ft_reserve
                if not (math.isfinite(need) and math.isfinite(free) and need <= free):
                    _note(o, "skipped", "cash beyond main_pipeline / forward-test needs is too small (or unknown)")
                    continue
            try:
                intent = OrderIntent(
                    strategy_id=o.strategy_id, symbol=o.symbol,
                    side=OrderSide.BUY if o.side == "buy" else OrderSide.SELL,
                    qty=o.qty, order_type=OrderType.MARKET, priority=OrderPriority.NORMAL,
                    target_qty=abs(o.target_qty), allow_short=False,
                )
                if ext is not None:
                    # LIMIT a buffer through the touch (ask BUY / bid SELL). An
                    # exit re-reads the bid right before submission and uses
                    # the wider exit buffer.
                    intent.order_type = OrderType.LIMIT
                    if o.closing:
                        lim, bid, why = await asyncio.to_thread(
                            eq.fresh_exit_limit, quote_book, o.symbol, not_before=nb)
                        if lim is None:
                            _note(o, "skipped", why)
                            continue
                        px = bid
                        intent.limit_price = lim
                    else:
                        intent.limit_price = eq.ext_limit_price(o.side.upper(), px)
                # The known session (the fill is tagged with it).
                intent.session = ext or "regular"
                module = module_of(o.strategy_id) or ""
                if o.closing:
                    intent.decision_context = {
                        "kind": "exit",
                        "close_reason": (o.meta or {}).get("close_reason") or CLOSE_LEFT_TOP_K}
                else:
                    meta = o.meta or {}
                    indicators = {"module": module, "strategy_id": o.strategy_id,
                                  "rank": meta.get("rank"), "raw_score": meta.get("raw_score"),
                                  "k": meta.get("k"), "session_date": meta.get("session_date"),
                                  "n_positive": meta.get("n_positive")}
                    what = ("random control pick" if module == CONTROL_MODULE else
                            f"rank {meta.get('rank')} of top {meta.get('k')} by raw "
                            f"{module} score {meta.get('raw_score')}")
                    intent.decision_context = {
                        "kind": "entry", "provenance": "signal_driven",
                        "provenance_tag": f"module_sleeve:{module}"[:100],
                        "key_indicators_json": json.dumps(indicators, default=str),
                        "decision_rationale": f"module sleeve {o.strategy_id}: {what}"[:500],
                    }
                await pacer.wait_for_slot()
                # Re-checked after the last await before submission: the
                # rate wait (up to a minute) and the fresh exit-bid read can
                # outlast the step or the cycle.
                if not _may_persist():
                    _note(o, "skipped", "cycle abandoned")
                    continue
                if clock() - t0 > deadline_s:
                    report.deferred += 1
                    _note(o, "deferred", "step deadline: retried next cycle")
                    continue
                ts = now + timedelta(seconds=max(0.0, clock() - t0))
                o_ledger = _ledger_of_order(o)
                # A legacy sell on main after the switch: that sleeve's main
                # rows, no account snapshot (only risk-increasing orders need one).
                legacy_main = led.switched and o_ledger == slg.MAIN
                risk_ctx = RiskContext(
                    macro=macro_dto,
                    open_positions=pos_by_sleeve.get((o.strategy_id, o_ledger), []),
                    account=None if legacy_main else account,
                    current_prices={o.symbol: px} if math.isfinite(px) else {},
                    start_of_day_equity=None if legacy_main else start_of_day_equity,
                    timestamp=ts,
                    is_premium_sell_strategy=False,
                    paper_session=ext,
                )
                res = await _om(o_ledger).submit_order_with_idempotency(
                    intent, timestamp=slg.coid_timestamp(now, o_ledger), risk_context=risk_ctx)
                _note(o, res.status.value, res.error_message)
                status = str(res.status.value).lower()
                try:
                    filled = float(res.filled_qty or 0.0)
                except (TypeError, ValueError):
                    filled = float("nan")
                try:
                    fpx = float(res.filled_avg_price) if res.filled_avg_price else px
                except (TypeError, ValueError):
                    fpx = px
                ok = status in ("accepted", "filled", "partially_filled", "pending")
                has_fill = math.isfinite(filled) and filled > 0
                if legacy_main:
                    pass  # main's cash, not the cash the sleeves' buys spend
                elif o.side == "buy" and (ok or has_fill):
                    spent = max(o.qty * px, (filled if has_fill else 0.0) * fpx)
                    cash_now -= spent if math.isfinite(spent) else float("inf")
                elif o.side == "sell" and has_fill and math.isfinite(fpx):
                    cash_now += filled * fpx
            except KillSwitchActiveError as exc:
                logger.critical("module sleeves %s: kill switch active (%s)", o.strategy_id, exc)
                _note(o, "kill_switch", str(exc))
                halted = True
            except Exception as exc:  # noqa: BLE001 - one order never stops the rest
                logger.error("module sleeves %s %s: order failed: %s", o.strategy_id, o.symbol, exc)
                _note(o, "error", str(exc))

        for p in plans:
            sel = selections[p.strategy_id]
            held = states.get(p.strategy_id, {})
            report.sleeves.append({
                "strategy_id": p.strategy_id, "module": sel.module,
                "targets": sel.target_symbols, "skip": p.skip, "selection_note": sel.note,
                "held": sorted(held), "sleeve_equity": _json_num(p.sleeve_equity),
                "income_pnl": _json_num(float(income.get(p.strategy_id, 0.0))),
                "notes": p.notes, "orders": results.get(p.strategy_id, []),
            })
        report.ran = True
        n_orders = sum(1 for v in results.values() for r in v
                       if r["status"] not in ("skipped", "deferred"))
        logger.info("module sleeves: %d sleeves, %d orders submitted, %d deferred (session %s%s)",
                    len(plans), n_orders, report.deferred, session,
                    ", frozen selection" if report.selection_reused else "")
        return report
    except Exception as exc:  # noqa: BLE001 - never crash the cycle
        logger.error("module sleeves failed: %s", exc)
        report.reason = f"failed: {type(exc).__name__}: {exc}"
        return report
