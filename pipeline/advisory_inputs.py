"""Advisory-cycle input builders, moved out of the retired ``main.py`` (step 5.0).

These are the functions that build what ``engine.advisory.evaluate()`` needs
for one advisory cycle: the symbol universe, the macro DTO, the universe-wide
bars/fundamentals pre-fetch, and the cross-sectional/multifactor pre-compute
context. They used to be private helpers in ``main.py``. Step 5 of the shrink
plan (``.claude/shrink_step5_retire_main_py_implementation_plan.md``) moved the
agentic advisory into the orchestrator daemon, so the builders live here
where the daemon imports them without importing ``main``.

The code was moved verbatim (PR 5.0 was a no-behaviour-change prep step); only
the leading underscore was dropped from each name. ``main.py`` was archived to
``legacy/main.py`` in step 5.5, together with its re-exports of the old underscore
names and the ``run_once`` injection seams (``_build_universe`` and friends), so
``patch("main._build_universe")`` and similar patches no longer apply to anything
live.

Patch seams for calls made INSIDE this module (``discovery``,
``recently_closed_universe_symbols``, ``load_watchlist``, ``WATCHLIST_FILE``,
``get_macro_engine``, ``get_provider``, ``fetch_fundamentals_for_universe``,
``build_realized_vol_60d_map``) resolve through this module's globals, so a
test that wants to intercept one of them patches
``pipeline.advisory_inputs.<name>``. (The old guard against patching through the
``main.<name>`` re-export, ``test_advisory_inputs_patch_seams.py``, moved to
``legacy/tests/`` with ``main.py``.)

The logger keeps the ``InvestYo.main`` name so the advisory cycle's log output
is unchanged (the archived ``pipeline/steps.py`` used the same logger for the same reason).
"""

from __future__ import annotations

import inspect
import logging
import threading
from collections.abc import Mapping, Set as AbstractSet
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Tuple

import pandas as pd

from data.market_data import MarketDataProvider, get_provider
from data.robinhood_portfolio import AccountSnapshot
from dto_models import FundamentalDataDTO, MacroEconomicDTO, MarketBarDTO
from pilots.discovery import discovery
from settings import settings
from signals import global_registry
from signals.base import SignalContext

__all__ = [
    "WATCHLIST_FILE",
    "UniverseBuild",
    "build_context_extras",
    "build_macro_dto",
    "build_realized_vol_60d_map",
    "build_universe",
    "build_universe_detailed",
    "fetch_bars_for_universe",
    "fetch_fundamentals_for_universe",
    "get_macro_engine",
    "load_watchlist",
    "MACRO_SNAPSHOT_KEYS",
    "macro_as_of_from_engine",
    "macro_fabricated_keys_from_engine",
    "read_macro_snapshot",
    "recently_closed_universe_symbols",
    "reset_macro_engine_cache",
]

logger = logging.getLogger("InvestYo.main")

WATCHLIST_FILE = "watchlist.txt"      # one ticker per line; '#' lines ignored


# ---------------------------------------------------------------------------
# Per-process MacroEngine reuse (Task A4)
# ---------------------------------------------------------------------------
# build_macro_dto() is called once per run_once() cycle. In --interval / agent
# loop mode, run_once() is called repeatedly WITHIN THE SAME PROCESS. The
# regime/hmm_regime.py HMMRegimeDetector.fit() gate (retrain_freq_days) is only
# meaningful if the SAME detector instance persists across those cycles --
# constructing a fresh MacroEngine (and therefore a fresh, never-fitted
# HMMRegimeDetector) every cycle makes the gate a no-op and forces a full
# EM refit every single cycle. This module-level cache keeps one MacroEngine
# (and its DataEngine) alive for the lifetime of the process, keyed by the
# FRED API key so a mid-process key rotation still gets a correctly-scoped
# engine instead of silently reusing one built for a stale key.
_MACRO_ENGINE_CACHE: Dict[str, Any] = {}
_MACRO_ENGINE_LOCK = threading.Lock()


def get_macro_engine(fred_key: str):
    """Return a process-lifetime MacroEngine for ``fred_key``, constructing it
    once and reusing it on subsequent calls so the HMMRegimeDetector's
    retrain_freq_days gate is honored across --interval / agent-loop cycles.

    A distinct cache entry per fred_key means rotating the key mid-process
    (rare, but handled) gets a fresh engine/detector rather than silently
    reusing one fit against the old key's data.
    """
    cached = _MACRO_ENGINE_CACHE.get(fred_key)
    if cached is not None:
        return cached

    # Locked lazy init: read-only callers (metrics API threadpool, MCP) can
    # reach this concurrently through engine.advisory's macro resolver.
    with _MACRO_ENGINE_LOCK:
        cached = _MACRO_ENGINE_CACHE.get(fred_key)
        if cached is not None:
            return cached

        from data_engine import DataEngine
        from macro_engine import MacroEngine

        de = DataEngine(fred_key)
        me = MacroEngine(data_engine=de)
        _MACRO_ENGINE_CACHE.clear()  # only one key's engine needs to live at a time
        _MACRO_ENGINE_CACHE[fred_key] = me
        return me


def reset_macro_engine_cache() -> None:
    """Test-only helper: clears the process-lifetime MacroEngine cache so each
    test gets a fresh engine/detector instead of bleeding HMM fit state across
    tests."""
    with _MACRO_ENGINE_LOCK:
        _MACRO_ENGINE_CACHE.clear()


# ---------------------------------------------------------------------------
# Universe helpers
# ---------------------------------------------------------------------------

def load_watchlist(watchlist_file: Optional[str] = None) -> List[str]:
    """Return the union of uppercase tickers from WATCHLIST env var and watchlist.txt.

    Both sources are read (when present) and merged/deduped -- neither one
    takes precedence over the other. Returns an empty list when neither
    source is configured.

    Thin wrapper around ``data.portfolio_sync.load_env_watchlist`` — the
    logic now lives there so ``pipeline/production_steps.py``'s
    ``AsyncDataFetchStep`` (the daemon's per-cycle universe builder) can
    share it instead of never reading WATCHLIST/watchlist.txt at all, which
    was the root cause of a symbol silently never reaching the daemon's
    tracked universe. See docs/known_issues/daemon_universe_watchlist_divergence.md.
    ``WATCHLIST_FILE`` stays a module attribute (read here, not baked into a
    default argument) so a test can redirect it with
    ``monkeypatch.setattr(pipeline.advisory_inputs, "WATCHLIST_FILE", ...)``.

    ``watchlist_file`` overrides that module attribute for one call. The
    daemon's ``AsyncDataFetchStep`` passes its ``RunContext.watchlist_file``
    here (step 5.1); ``None`` (the default) reads ``WATCHLIST_FILE``.
    """
    from data.portfolio_sync import load_env_watchlist

    return load_env_watchlist(WATCHLIST_FILE if watchlist_file is None else watchlist_file)


def recently_closed_universe_symbols(held: set) -> set:
    """Symbols retained by settings.CLOSED_POSITION_RETENTION_DAYS (a
    fully-sold symbol stays visible to the advisory pipeline for a bounded
    window after its most recent real Robinhood SELL fill). Never raises;
    degrades to an empty set on any failure so a store outage can never
    shrink the universe (CONSTRAINT #6). `held` symbols are excluded --
    retention only matters for a symbol that has already dropped out of
    held positions.
    """
    try:
        retention_days = int(getattr(settings, "CLOSED_POSITION_RETENTION_DAYS", 0) or 0)
    except (TypeError, ValueError):
        return set()
    if retention_days <= 0:
        return set()
    try:
        from data.broker_fills_store import recently_closed_symbols

        recent = recently_closed_symbols(
            retention_days=retention_days,
            max_symbols=settings.CLOSED_POSITION_RETENTION_MAX_SYMBOLS,
        )
        return {s.upper() for s in recent} - held
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "_recently_closed_universe_symbols failed (%s) — universe unaffected.", exc
        )
        return set()


@dataclass(frozen=True)
class UniverseBuild:
    """One cycle's resolved universe plus the per-source sets behind it.

    ``symbols`` is exactly what :func:`build_universe` returns. The other
    fields are the inputs, kept so the daemon's ``universe_funnel``
    diagnostic can report per-source counts without re-reading any source.
    """

    symbols: List[str]
    held: FrozenSet[str]
    watchlist: FrozenSet[str]
    discovered: FrozenSet[str]
    recently_closed: FrozenSet[str]
    #: Symbols held in the separate Robinhood Agentic account, read from the
    #: MCP-fed ``OUTPUT_DIR/agentic/agentic_holdings.json``
    #: (``execution/agentic_holdings.py``). They get the same protection as
    #: ``held`` (never rating-dropped); ``held`` itself stays main-account only.
    agentic_held: FrozenSet[str] = frozenset()
    #: Open ``main_pipeline`` positions on the FMP paper ledger (step 6 below).
    #: Recorded so a partial data fetch can insist on bars for every symbol the
    #: platform holds (``main_orchestrator._salvage_partial``).
    pipeline_held: FrozenSet[str] = frozenset()
    #: Symbols with an open shadow leg of an active rule study
    #: (``data/rule_shadow_store.py``) that are in the universe: the ones
    #: another source already added plus the ones step 7 below added for the
    #: leg alone (``RULE_STUDY_MAX_UNIVERSE_SYMBOLS`` per study, newest first),
    #: so a leg main_pipeline already closed still gets a dashboard row to exit on.
    rule_study_legs: FrozenSet[str] = frozenset()
    #: The subset of ``rule_study_legs`` that is in the universe ONLY because
    #: of a shadow leg (no other source added it), plus names in it only because
    #: an agent-test arm holds them (step 8). These are observe-only:
    #: kept out of the tradeable inner pipeline and scored in a separate
    #: compute-only pass against its cross-section (``pipeline/production_steps.py
    #: ::RunPipelineStep``), so they change no tradeable name's score and no
    #: durable per-symbol record, and no advisory, queue, broker or sleeve path
    #: can trade a name a paper study kept alive.
    rule_study_observe_only: FrozenSet[str] = frozenset()
    #: Operator-alert text when the merged discovery candidates are older than
    #: ``_DISCOVERY_STALE_AFTER_DAYS``, else None. The builder only reports
    #: it; the daemon cycle (``AsyncDataFetchStep``) sends the once-per-day
    #: alert after its synthetic-data decision, so scripts, ``make verify``'s
    #: dry run and synthetic cycles never push it.
    stale_discovery_alert: Optional[str] = None

    @property
    def default_tickers_is_fallback(self) -> bool:
        """True when held ∪ agentic_held ∪ watchlist ∪ discovered was empty,
        i.e. the ``DEFAULT_TICKERS`` fallback was eligible to fire this cycle
        (the same presence test the daemon's funnel used before step 5.1, now
        including ``held``). It ignores the rating-exclusion subtraction."""
        return not (self.held or self.agentic_held or self.watchlist or self.discovered)


def build_universe(snapshot: AccountSnapshot) -> List[str]:
    """Return the evaluation universe (the former ``main.py`` entry point).

    Thin wrapper around :func:`build_universe_detailed`, which holds the
    logic and is documented there. Since step 5.1 the daemon's
    ``AsyncDataFetchStep`` calls ``build_universe_detailed`` directly; only
    tests call this wrapper now that ``main.py`` is archived.
    """
    return build_universe_detailed(snapshot).symbols


# Must equal main_orchestrator.PIPELINE_STRATEGY_ID (pinned by a test); not
# imported from there to keep this module off the orchestrator import chain.
_PIPELINE_STRATEGY_ID = "main_pipeline"


def _open_pipeline_paper_symbols() -> set:
    """Symbols the automated pipeline currently holds on the FMP paper ledger.

    Database only (no price marking). They must stay in the evaluation
    universe so the position keeps getting scored and can receive its exit
    signal even after it drops out of the watchlist/scan or is rating-excluded.
    Fails soft to an empty set (CONSTRAINT #6).
    """
    try:
        from data.paper_account_store import PaperAccountStore

        return PaperAccountStore(readonly=True).open_position_symbols(_PIPELINE_STRATEGY_ID)
    except Exception as exc:  # noqa: BLE001 -- universe build must never fail on this
        logger.warning("Universe: could not read open pipeline paper positions: %s", exc)
        return set()


def _agent_paper_held_symbols() -> set:
    """Symbols an arm of the agent paper test holds on its own ledger
    (``execution/paper_agent_ledger.py``). Database only. Fails soft to an empty
    set (CONSTRAINT #6); no ledger yet (or switched off) is an empty set."""
    try:
        from execution.paper_agent_ledger import open_agent_store

        store = open_agent_store(readonly=True)
        if store is None:
            return set()
        try:
            return store.all_open_position_symbols()
        finally:
            store.release()
    except Exception as exc:  # noqa: BLE001 -- universe build must never fail on this
        logger.warning("Universe: could not read open agent-test paper positions: %s", exc)
        return set()


def _rule_study_leg_symbols(universe: Iterable[str]) -> Tuple[set, set]:
    """``(legs, added)`` for universe source 7 (rule studies: shadow legs and
    the rule-arm paper sleeves).

    Two independent parts, each with its own gate, read and cap, so neither
    can starve or silence the other:

    * **Rule-arm paper sleeves** (``rulearm/<study>/<arm>``,
      ``execution/rule_arm_sleeves.py``), real paper positions: always read
      (not gated on ``RULE_ARM_SLEEVES_ENABLED`` or ``RULE_STUDIES_ENABLED``:
      with the sleeves off the runner still exits held positions, and a held
      position without a row has no ATR stop), for EVERY registered entry
      study (an inactive study's held sleeves are still managed by the
      runner), and **uncapped**: like the held-positions source, a real
      position always gets its row. The sleeves' own sizing bounds how many
      names they can hold.
    * **Shadow legs** of each ACTIVE study (``execution/rule_studies.py::
      active_studies``, the set ``run_rule_shadow`` evaluates; a closed or
      removed study's legs pin nothing), newest source entry first, gated on
      ``RULE_STUDIES_ENABLED``, with the same per-study cap.

    The legs' cap counts only symbols no other source (and no sleeve)
    already put in ``universe``, so names main_pipeline still holds never
    use it up. ``added`` is the union of both parts; ``legs`` is
    ``added`` plus the rule-study symbols already in the universe. A part
    shadow-leg part whose cap is 0 or whose gate is off adds nothing. Read-only, database
    only. Each part fails soft on its own to empty with a warning
    (CONSTRAINT #6); a shadow leg beyond its cap gets no row and is reported
    ``row_lost`` by the shadow runner.
    """
    present = {str(s).upper() for s in universe}
    cap = int(getattr(settings, "RULE_STUDY_MAX_UNIVERSE_SYMBOLS", 0) or 0)
    added: set = set()
    every: set = set()

    def _take(ordered: List[str], label: str, sid: str, limit: Optional[int]) -> None:
        every.update(ordered)
        candidates = [s for s in ordered if s not in present and s not in added]
        added.update(candidates if limit is None else candidates[:limit])
        dropped = [] if limit is None else candidates[limit:]
        if dropped:
            logger.warning(
                "Universe: %d %s symbol(s) of %s are beyond the "
                "RULE_STUDY_MAX_UNIVERSE_SYMBOLS=%d (per study) cap: %s",
                len(dropped), label, sid, cap, ", ".join(dropped),
            )

    # 1. Rule-arm paper sleeves (real positions) first, uncapped.
    try:
        from execution.rule_studies import KIND_ENTRY, registered_studies

        entry_studies = [s for s in registered_studies() if getattr(s, "kind", None) == KIND_ENTRY]
        sleeves_by_study = _rule_arm_sleeve_symbols(entry_studies)
    except Exception as exc:  # noqa: BLE001 -- universe build must never fail on this
        logger.warning("Universe: could not read open rule-arm sleeve positions: %s", exc)
        sleeves_by_study = {}
    for sid, ordered in sleeves_by_study.items():
        _take(list(ordered or []), "rule-arm sleeve", sid, None)

    # 2. Shadow legs of the active studies.
    if cap > 0 and bool(getattr(settings, "RULE_STUDIES_ENABLED", False)):
        try:
            from data.rule_shadow_store import RuleShadowStore
            from execution.rule_studies import active_studies

            study_ids = [s.study_id for s in active_studies()]
            by_study = (RuleShadowStore(readonly=True).open_leg_symbols_by_study(study_ids)
                        if study_ids else {})
        except Exception as exc:  # noqa: BLE001 -- universe build must never fail on this
            logger.warning("Universe: could not read open rule-study shadow legs: %s", exc)
            study_ids, by_study = [], {}
        for sid in study_ids:
            _take([str(x).upper() for x in (by_study.get(sid) or [])], "shadow-leg", sid, cap)

    unkept = sorted(s for s in every if s not in present and s not in added)
    if unkept:
        logger.warning(
            "Universe: rule-study symbols (sleeves or shadow legs) that get no row this cycle: %s",
            ", ".join(unkept),
        )
    return {s for s in every if s in present} | added, added


def _rule_arm_sleeve_symbols(studies: Iterable[Any]) -> Dict[str, List[str]]:
    """``{study_id: symbols its rule-arm paper sleeves hold, newest entry
    first}``, one database-only read (no mark-to-market, no quote fetch).
    Every list is empty when the read fails (logged): the sleeve then keeps a
    row only if another source has the name, and its runner holds on a
    missing row rather than selling (CONSTRAINT #6)."""
    out: Dict[str, List[str]] = {}
    ids: Dict[str, str] = {}
    try:
        from execution.rule_arm_ids import rule_arm_id

        for st in studies:
            out[st.study_id] = []
            for arm in getattr(st, "arms", {}) or {}:
                ids[rule_arm_id(st.study_id, arm)] = st.study_id
        if not ids:
            return out
        from data.paper_account_store import PaperAccountStore

        main_store = PaperAccountStore(readonly=True)
        # Keyed by (ledger, strategy_id, symbol) (batch review 15, br016): an
        # arm holding one name on both ledgers is ranked by its NEWER entry.
        entry_ts = {("main", k_sid, k_sym): ts for (k_sid, k_sym), ts in
                    (main_store.open_position_entry_ts_by_strategy(list(ids)) or {}).items()}
    except Exception as exc:  # noqa: BLE001 -- universe build must never fail on this
        logger.warning("Universe: could not read open rule-arm sleeve positions: %s", exc)
        return {sid: [] for sid in out}
    # From the paper-sleeves switch new rule-arm positions open on the sleeves
    # ledger (legacy ones wind down on main): both ledgers' holdings.
    try:
        from execution.paper_sleeves_ledger import sleeves_reader_store

        sl_store = sleeves_reader_store(main_engine=getattr(main_store, "engine", None))
        if sl_store is not None:
            for (k_sid, k_sym), ts in (sl_store.open_position_entry_ts_by_strategy(list(ids)) or {}).items():
                entry_ts[("sleeves", k_sid, k_sym)] = ts
    except Exception as exc:  # noqa: BLE001 -- main's holdings still count
        logger.warning("Universe: could not read rule-arm sleeve positions on the paper-sleeves "
                       "ledger: %s", exc)
    latest: Dict[str, Dict[str, float]] = {}
    for (_ledger, strategy_id, sym), ts in (entry_ts or {}).items():
        sid = ids.get(str(strategy_id))
        if sid is None:
            continue
        key = float(ts.timestamp()) if hasattr(ts, "timestamp") else float("-inf")
        sym_u = str(sym).upper()
        latest.setdefault(sid, {})
        latest[sid][sym_u] = max(latest[sid].get(sym_u, float("-inf")), key)
    for sid, syms in latest.items():
        out[sid] = [s for s, _ in sorted(syms.items(), key=lambda kv: (-kv[1], kv[0]))]
    return out


def _agentic_held_symbols() -> set:
    """Symbols in the saved Agentic-account holdings (``execution/agentic_holdings.py``).

    Resolved through ``settings.OUTPUT_DIR`` at call time. Only positions the
    reader can evaluate (cost basis and price present, quantity > 0) count.
    Never raises; any failure -> empty set (CONSTRAINT #6), and a missing or
    stale file leaves the universe exactly as before.
    """
    try:
        from execution.agentic_holdings import load_agentic_positions

        return {str(s).upper() for s in load_agentic_positions(settings.OUTPUT_DIR)}
    except Exception as exc:  # noqa: BLE001 -- universe build must never fail on this
        logger.warning("Universe: could not read Agentic holdings: %s", exc)
        return set()


_DISCOVERY_STALE_AFTER_DAYS = 7


def _warn_if_discovery_stale(generated_at: Any) -> Optional[str]:
    """Observability only: WARN when the discovery candidates file is old,
    and return the operator-alert text (None when fresh, undated or on error).

    Stale (or undated) candidates still merge into the universe exactly as
    before -- this never changes which symbols enter it and never raises
    (CONSTRAINT #6). See docs/known_issues/agentic_discovery_wrote_repo_relative_output.md.
    """
    try:
        try:
            from pilots.discovery import _default_path
            path = str(_default_path())
        except Exception:  # noqa: BLE001
            path = "<scan_candidates.json under settings.OUTPUT_DIR>"
        parsed = None
        if isinstance(generated_at, str) and generated_at.strip():
            try:
                parsed = datetime.fromisoformat(generated_at.strip().replace("Z", "+00:00"))
            except ValueError:
                parsed = None
        if parsed is None:
            logger.warning(
                "Universe: discovery candidates in %s have a missing or unparseable "
                "generated_at (%r); cannot tell how old they are.", path, generated_at,
            )
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        age_days = (datetime.now(timezone.utc) - parsed).total_seconds() / 86400.0
        if age_days > _DISCOVERY_STALE_AFTER_DAYS:
            logger.warning(
                "Universe: discovery candidates in %s are %.1f days old (generated_at=%s, "
                "threshold %d days); they are still merged into the universe. Re-run the "
                "agentic-discovery skill if they should be fresh.",
                path, age_days, generated_at, _DISCOVERY_STALE_AFTER_DAYS,
            )
            return (
                f"Discovery candidates ({path}) are {age_days:.1f} days old "
                f"(threshold {_DISCOVERY_STALE_AFTER_DAYS} days) and are still merged "
                "into the trading universe. Re-run the agentic-discovery skill, or "
                "decide whether stale candidates should keep being merged."
            )
        return None
    except Exception as exc:  # noqa: BLE001 -- observability must never break the build
        logger.debug("discovery staleness check failed: %s", exc)
        return None


def build_universe_detailed(
    snapshot: Optional[AccountSnapshot],
    *,
    watchlist_file: Optional[str] = None,
    warn_stale_discovery: bool = True,
) -> UniverseBuild:
    """Return the evaluation universe: held symbols ∪ watchlist, deduped, sorted.

    Called by the persistent daemon's
    ``pipeline/production_steps.py::AsyncDataFetchStep`` (step 5.1); the archived ``main.py`` shared it.
    ``watchlist_file`` defaults to the module's ``WATCHLIST_FILE``; the
    daemon passes its ``RunContext.watchlist_file``. A ``None`` snapshot (or
    one without positions) is treated as an account with no holdings.

    priority order when building the universe:
      1. Robinhood held positions (always included when available), plus the
         Agentic account's holdings from ``OUTPUT_DIR/agentic/agentic_holdings.json``
         (same rating-drop protection; reported as ``agentic_held``, never in ``held``).
      2. WATCHLIST env var or watchlist.txt (always merged in when present).
      3. Discovered scan candidates from `scan_candidates.json` (always merged).
      4. `settings.DEFAULT_TICKERS` (fallback if 1+2+3 are empty).
      5. Recently-closed positions (settings.CLOSED_POSITION_RETENTION_DAYS,
         always merged in LAST — see below for why the ordering matters).
      6. Open ``main_pipeline`` paper positions and 7. symbols with an open
         shadow leg of an active rule study (the ones no other source added,
         up to ``RULE_STUDY_MAX_UNIVERSE_SYMBOLS`` per study), unioned after 5 for the
         same reasons.
      8. Symbols an agent-test arm holds (observe-only).

    When ``settings.SYMBOL_RATING_AUTO_DROP_ENABLED`` is on, the held ∪
    watchlist ∪ discovered union is additionally subtracted by whatever
    ``rating.symbol_rating_store.SymbolRatingStore.get_excluded_symbols``
    reports (a non-held symbol on a long enough consecutive-BAD streak — see
    ``rating/symbol_rating.py::should_exclude``). Held symbols are never
    dropped, and the lookup fails OPEN: any exception leaves the universe
    untouched and only logs a warning (CONSTRAINT #6). Both the exclusion
    and the ``DEFAULT_TICKERS`` fallback live inside
    ``data.portfolio_sync.compute_tracked_universe`` (shared with
    ``pipeline/production_steps.py``'s ``AsyncDataFetchStep`` so the daemon
    and this orchestrator can't silently diverge on the logic). If that whole
    union (including the ``DEFAULT_TICKERS`` fallback) is still empty, the
    universe is empty — the Google-Sheets Sheet2 last-resort fallback that
    used to sit here was retired in step 4e (2026-09); see CLAUDE.md.

    Source 5 (recently-closed retention) is unioned in LAST, after both the
    auto-drop subtraction and the empty-fallback decision, deliberately:
      * a retained symbol has ``held=False``, so unioning it before the
        auto-drop subtraction (inside ``compute_tracked_universe``) would let
        it be immediately re-subtracted -- reproducing the exact "sold
        symbol silently disappears" bug this feature exists to fix, through
        a different door;
      * unioning it before the ``if not universe:`` check would silently
        suppress the ``DEFAULT_TICKERS`` fallback on an otherwise-cold
        account (the fallback must be decided on the pre-retention set).
    """
    from data.portfolio_sync import compute_tracked_universe

    positions = getattr(snapshot, "positions", None) or {}
    held = set(positions.keys())
    # Agentic-account holdings (contract K2): protected like held positions so
    # the daemon keeps scoring them and can emit their exit. Read from
    # settings.OUTPUT_DIR at call time (tests redirect it); no file -> empty.
    agentic_held = _agentic_held_symbols()
    # Call load_watchlist() with no argument on the default path so a test
    # that patches pipeline.advisory_inputs.load_watchlist with a zero-arg
    # stub keeps working.
    watchlist = set(load_watchlist() if watchlist_file is None else load_watchlist(watchlist_file))

    # 3. Discovered candidates
    discovered = set()
    stale_alert: Optional[str] = None
    try:
        discovery_result = discovery(limit=None)
        candidates = discovery_result.get("candidates", [])
        discovered = {c["symbol"].upper().strip() for c in candidates if c.get("symbol")}
        if discovered:
            logger.info("Loaded %d candidates from scan discovery.", len(discovered))
            # The cycle's own build (AsyncDataFetchStep) warns; secondary
            # builders of the same universe in the same process (the daemon's
            # Google Trends refresh) pass False, so a stale file is reported
            # once per cycle instead of once per builder.
            if warn_stale_discovery:
                stale_alert = _warn_if_discovery_stale(discovery_result.get("generated_at"))
    except Exception as exc:
        logger.warning("Failed to load discovery candidates: %s", exc)

    # Union + rating-exclusion + DEFAULT_TICKERS-fallback-if-empty all live in
    # compute_tracked_universe() now, shared with pipeline/production_steps.py's
    # AsyncDataFetchStep (the daemon's own per-cycle universe builder) so the
    # two can no longer silently diverge on this logic.
    universe = compute_tracked_universe(
        held=held | agentic_held,
        watchlist=watchlist,
        discovered=discovered,
        default_tickers=settings.DEFAULT_TICKERS,
    )
    # If held ∪ watchlist ∪ discovered ∪ DEFAULT_TICKERS are all empty (or
    # rating-exclusion emptied them), `universe` is simply []. The Google
    # Sheets Sheet2 last-resort fallback that used to run here was retired
    # in step 4e (2026-09) — see CLAUDE.md.

    # 5. Recently-closed retention — applied LAST, after both the rating-
    # exclusion subtraction and the DEFAULT_TICKERS fallback decision above
    # (both now live inside compute_tracked_universe()), for the exact
    # reasons in this function's own docstring.
    recently_closed = recently_closed_universe_symbols(held | agentic_held)
    if recently_closed:
        logger.info(
            "Universe: retaining %d recently-closed symbol(s): %s",
            len(recently_closed), ", ".join(sorted(recently_closed)),
        )
    universe = sorted(set(universe) | recently_closed)

    # 6. Open pipeline paper positions -- unioned LAST for the same reasons as
    # retention: never rating-excluded, never suppressing the DEFAULT_TICKERS
    # decision, always scored so the position can receive its exit signal.
    # UniverseBuild.held stays Robinhood-only.
    open_paper = _open_pipeline_paper_symbols()
    pipeline_held = open_paper - set(universe)
    if pipeline_held:
        logger.info(
            "Universe: retaining %d open pipeline paper position(s): %s",
            len(pipeline_held), ", ".join(sorted(pipeline_held)),
        )
        universe = sorted(set(universe) | pipeline_held)

    # 7. Open rule-study shadow legs (execution/rule_shadow.py) -- unioned
    # last for the same reasons, so a leg whose main_pipeline position has
    # closed keeps getting the dashboard row it exits on. Its own named source.
    rule_study_legs, rule_study_added = _rule_study_leg_symbols(universe)
    if rule_study_added:
        logger.info(
            "Universe: retaining %d symbol(s) with open rule-study shadow legs: %s",
            len(rule_study_added), ", ".join(sorted(rule_study_added)),
        )
        universe = sorted(set(universe) | rule_study_added)

    # 8. Agent-test paper positions (both arms): a held name no other source
    # added keeps a row to exit on, observe-only like a rule-study symbol, so
    # an arm's holding never becomes a main_pipeline or queue candidate.
    agent_added = _agent_paper_held_symbols() - set(universe)
    if agent_added:
        logger.info(
            "Universe: retaining %d open agent-test paper position(s), observe-only: %s",
            len(agent_added), ", ".join(sorted(agent_added)),
        )
        universe = sorted(set(universe) | agent_added)

    logger.info(
        "Universe: %d symbols (%d held, %d watchlist-only, %d discovered, %d recently-closed).",
        len(universe),
        len(held),
        len((watchlist - held) - discovered),
        len(discovered - held),
        len(recently_closed),
    )
    if agentic_held:
        logger.info(
            "Universe: %d Agentic-account holding(s) protected (%d not also held in main): %s",
            len(agentic_held), len(agentic_held - held), ", ".join(sorted(agentic_held)),
        )
    return UniverseBuild(
        symbols=universe,
        held=frozenset(held),
        watchlist=frozenset(watchlist),
        discovered=frozenset(discovered),
        recently_closed=frozenset(recently_closed),
        agentic_held=frozenset(agentic_held),
        pipeline_held=frozenset(open_paper),
        rule_study_legs=frozenset(rule_study_legs),
        rule_study_observe_only=frozenset(rule_study_added | agent_added),
        stale_discovery_alert=stale_alert,
    )


# ---------------------------------------------------------------------------
# Macro context (FRED + HMM second opinion)
# ---------------------------------------------------------------------------

def _last_bar_date(df: Optional[pd.DataFrame]) -> Optional[str]:
    """ISO date (US/Eastern trading day) of *df*'s last index row, or None.

    Never raises and never guesses: an empty/None frame or an index that is
    not a date gives None. A tz-aware index (yfinance) is converted to
    America/New_York first, so a bar is dated by its trading day, not UTC.
    """
    if df is None or getattr(df, "empty", True):
        return None
    if not isinstance(df.index, pd.DatetimeIndex):
        return None  # a positional index is not a date; never cast ints to 1970
    try:
        ts = pd.Timestamp(df.index.max())
        if pd.isna(ts):
            return None
        if ts.tzinfo is not None:
            ts = ts.tz_convert("America/New_York")
        return ts.date().isoformat()
    except Exception as exc:  # noqa: BLE001 -- reporting only, never breaks the DTO
        logger.debug("SPY last-bar date unreadable: %s", exc)
        return None


def macro_fabricated_keys_from_engine(de: Any) -> FrozenSet[str]:
    """``de.last_macro_raw_fabricated_keys`` as a frozenset, validated.

    ``DataEngine.fetch_macro_raw()`` publishes the macro keys that hold a
    hardcoded placeholder as this attribute. Read it right after the fetch,
    on the same thread. Anything that is not a collection of keys (a missing
    attribute, a test double's auto-attribute) reads as ``frozenset()``,
    which is what the plain ``getattr(de, ..., frozenset())`` it replaces
    gave for a missing attribute.
    """
    value = getattr(de, "last_macro_raw_fabricated_keys", None)
    if isinstance(value, (set, frozenset, list, tuple)):
        return frozenset(str(k) for k in value)
    return frozenset()


def macro_as_of_from_engine(de: Any) -> Optional[Dict[str, Optional[str]]]:
    """``de.last_macro_raw_as_of`` (key -> ISO date or None) as a dict, else None.

    Reporting-only: the observation date behind each macro value. A missing or
    mistyped attribute reads as ``None`` (unknown), never an invented date.
    """
    value = getattr(de, "last_macro_raw_as_of", None)
    if isinstance(value, dict):
        return dict(value)
    return None


#: The keys a fail-closed snapshot read reports fabricated: every key of the
#: current macro snapshot (data_engine.DataEngine._MACRO_HARDCODED_FALLBACK).
_MACRO_SNAPSHOT_KEYS: FrozenSet[str] = frozenset({"T10Y2Y", "BAMLH0A0HYM2", "UNRATE", "VIXCLS"})


def _snapshot_triple(snapshot: Any) -> Tuple[Dict[str, Any], FrozenSet[str], Optional[Dict[str, Optional[str]]]]:
    """``(values, fabricated_keys, as_of)`` from a ``MacroRawSnapshot``-shaped
    object, checked by duck typing so it survives an
    ``importlib.reload(data_engine)`` (which makes ``isinstance`` against the
    reloaded class fail for a snapshot built by an engine created before it).

    Fails closed rather than reading again: ``values`` that is not a Mapping
    (a ``MagicMock`` auto-creates every attribute) gives an empty dict with
    every snapshot key reported fabricated; ``fabricated_keys`` that is not a
    set/list/tuple of strings reports every key of ``values`` fabricated.
    """
    values = getattr(snapshot, "values", None)
    if not isinstance(values, Mapping):
        logger.warning(
            "fetch_macro_raw_snapshot() returned no usable snapshot (%s); "
            "treating every macro key as fabricated.", type(snapshot).__name__,
        )
        return {}, _MACRO_SNAPSHOT_KEYS, None
    values = dict(values)
    raw_fabricated = getattr(snapshot, "fabricated_keys", None)
    if isinstance(raw_fabricated, (AbstractSet, list, tuple)) and all(
        isinstance(k, str) for k in raw_fabricated
    ):
        fabricated_keys = frozenset(raw_fabricated)
    else:
        logger.warning(
            "fetch_macro_raw_snapshot() returned unusable fabricated_keys (%s); "
            "treating every macro key as fabricated.", type(raw_fabricated).__name__,
        )
        fabricated_keys = frozenset(values) | _MACRO_SNAPSHOT_KEYS
    raw_as_of = getattr(snapshot, "as_of", None)
    as_of = dict(raw_as_of) if isinstance(raw_as_of, Mapping) else None
    return values, fabricated_keys, as_of


def _read_macro_snapshot(de: Any) -> Tuple[Dict[str, Any], Any, Optional[Dict[str, Optional[str]]]]:
    """``(macro_raw, fabricated_keys, as_of)`` from ONE macro read of ``de``.

    An engine that really defines ``fetch_macro_raw_snapshot`` (``DataEngine``,
    ``MockDataEngine``, every ``IDataProvider``) is read through it, so the
    three parts always belong to the same fetch; its result is used as-is or,
    if malformed, fails closed (see ``_snapshot_triple``) -- never a second
    ``fetch_macro_raw()`` network read. "Really defines" is checked with
    ``inspect.getattr_static``, which does not trigger ``__getattr__``: a
    ``MagicMock`` (which would auto-create the method) or a hand-written
    double with only ``fetch_macro_raw()`` gets the older path instead --
    ``fetch_macro_raw()`` and then the ``last_macro_raw_*`` attributes, read
    through ``macro_fabricated_keys_from_engine`` / ``macro_as_of_from_engine``
    (#1185's validated readers). ``as_of`` is None unless it is a dict.
    """
    if callable(inspect.getattr_static(de, "fetch_macro_raw_snapshot", None)):
        return _snapshot_triple(de.fetch_macro_raw_snapshot())
    macro_raw = de.fetch_macro_raw()
    return macro_raw, macro_fabricated_keys_from_engine(de), macro_as_of_from_engine(de)


#: Public names for cross-module callers (``main_orchestrator``,
#: ``pipeline/production_steps.py``); the underscored names stay for existing
#: importers.
read_macro_snapshot = _read_macro_snapshot
MACRO_SNAPSHOT_KEYS = _MACRO_SNAPSHOT_KEYS


def build_macro_dto(*, persist: bool = True) -> MacroEconomicDTO:
    """Fetch FRED macro data and build MacroEconomicDTO with HMM probability.

    Degrades gracefully to neutral defaults when FRED_API_KEY is absent or
    FRED is unreachable.  Never raises.

    ``persist=False`` (the repo's synthetic-gate / read-only convention) makes
    the read leave nothing durable behind: the SPY bars come from a
    ``HistoricalStore(readonly=True)`` (a stale cache is live-fetched, never
    upserted into ``price_bars``), and
    ``MacroEngine.compute_hmm_risk_on_probability(persist=False)`` reads the
    macro history straight from the DataEngine (no ``macro_history`` upsert)
    and fits a deep copy of the process-wide warm HMM (the cached detector is
    not refitted). Used by ``execution/regime_explainer.py`` (and so the
    agentic preflight's live regime read). The default ``True`` is the
    daemon's unchanged behaviour.

    The DTO's ``hmm_data_as_of`` is the trading date of the last SPY bar handed
    to the HMM (None when there was none) -- the reading's data as-of, which a
    stale bars cache can leave days behind the wall clock. With
    ``HMM_REGIME_CALIBRATION_ENABLED`` it is instead the calibrated session
    date (``calibrated_as_of``; None when unknown), and the DTO also carries
    the raw P(bull) as ``hmm_raw_risk_on_probability``
    (``macro_engine.hmm_calibration_dto_kwargs``).

    data_unavailable is set True on every branch that returns a fully or
    partially fabricated DTO (no FRED_API_KEY, an exception mid-construction,
    or a live macro_raw missing T10Y2Y/BAMLH0A0HYM2/VIXCLS, or a Sahm value
    that came from calculate_sahm_rule's fallback) -- see
    dto_models.py::MacroEconomicDTO.killSwitch/_rules_based_regime for what
    this forces (CONSTRAINT #4/#6: a substituted benign default must never
    read as a real "risk on" measurement for this safety-critical gate).
    """
    # Read via the `settings` singleton, not os.environ — pydantic-settings
    # loads .env into Settings only, never into the real process environment.
    fred_key = (settings.FRED_API_KEY or "").strip()
    if not fred_key:
        logger.info("FRED_API_KEY not configured; using neutral macro defaults.")
        return MacroEconomicDTO(
            yield_curve_10y_2y=0.50,
            high_yield_oas=3.50,
            inflation_rate=3.0,
            nominal_10y=4.5,
            vix_value=18.0,
            sahm_rule_indicator=0.0,
            data_unavailable=True,
        )

    try:
        from macro_engine import hmm_calibration_dto_kwargs, macro_killswitch_data_unavailable

        # Reuse ONE MacroEngine (and therefore one HMMRegimeDetector) across
        # every run_once() cycle within this process -- see get_macro_engine()
        # docstring / Task A4. This makes the HMM's retrain_freq_days gate
        # meaningful in --interval / agent-loop mode instead of forcing a full
        # refit every single cycle.
        me = get_macro_engine(fred_key)
        de = me.data_engine
        # Populated-but-fabricated blind spot: de.fetch_macro_raw()'s hardcoded
        # emergency fallback populates EVERY key with a benign literal, so
        # macro_killswitch_data_unavailable()'s plain presence check alone
        # would report "available" even during a total FRED outage. See
        # data_engine.py::fetch_macro_raw_detailed()'s docstring. The values,
        # the fabricated keys and the reporting-only observation dates all
        # come from ONE read (_read_macro_snapshot): ``de`` is shared across
        # cycles and callers, so its last_macro_raw_* attributes can belong to
        # a different, overlapping fetch.
        macro_raw, macro_raw_fabricated_keys, macro_data_as_of = _read_macro_snapshot(de)

        # SPY history for the HMM regime detector now routes through
        # HistoricalStore.get_bars() (mirroring fetch_bars_for_universe's
        # DB-first pattern a few lines below) instead of always calling
        # DataEngine.fetch_technical_raw(["SPY"]) directly -- closing a gap
        # where this was the one bars fetch in this file that bypassed the
        # DB even though every other symbol's bars already went through it.
        # de.fetch_macro_raw() two lines above (the current-snapshot FRED
        # read feeding the kill switch) is deliberately left untouched --
        # that path must always see the freshest reading, never a cached one.
        spy_df: Optional[pd.DataFrame] = None
        spy_from_store = False
        if settings.HISTORICAL_STORE_ENABLED:
            try:
                from data.historical_store import HistoricalStore
                # persist=False: a database-level read-only store, so a stale
                # cache's top-up is live-fetched instead of upserted.
                _spy_store = HistoricalStore(readonly=True) if not persist else HistoricalStore()
                market = get_provider()
                # The window the pipeline's HMM sees in ctx.tech_raw["SPY"]
                # (batch review 32 br014: a literal 504 matched it only while
                # BARS_BACKFILL_DAYS was 504).
                from data.bars_window import serving_lookback_days

                _spy_candidate = _spy_store.get_bars(
                    "SPY", lookback_days=serving_lookback_days(), provider=market)
                if _spy_candidate is not None and not _spy_candidate.empty:
                    spy_df = _spy_candidate
                    spy_from_store = True
            except Exception as store_exc:
                logger.debug(
                    "HistoricalStore SPY fetch for HMM unavailable (%s); "
                    "falling back to direct DataEngine fetch.",
                    store_exc,
                )

        if not spy_from_store:
            try:
                spy_raw = de.fetch_technical_raw(["SPY"])
                spy_df = spy_raw.get("SPY")
            except Exception as spy_exc:
                logger.debug("SPY history for HMM unavailable: %s", spy_exc)

        hmm_data_as_of = _last_bar_date(spy_df)
        # Read as compute_hmm_risk_on_probability reads it. Off: no extra DTO
        # kwargs (the DTO is exactly as before).
        hmm_calibration_enabled = bool(settings.HMM_REGIME_CALIBRATION_ENABLED)
        if persist:
            # The daemon path: exactly the call made before ``persist`` existed.
            hmm_result = me.compute_hmm_risk_on_probability(spy_df)
        else:
            hmm_result = me.compute_hmm_risk_on_probability(spy_df, persist=False)
        hmm_prob = hmm_result["risk_on_probability"] if hmm_result else None
        hmm_state = hmm_result["regime_state_label"] if hmm_result else None
        # Flag on: hmm_prob is the calibrated measure; keep the raw P(bull)
        # beside it and date the reading by the calibrated session
        # (calibrated_as_of), not the SPY last bar. Flag off: {}.
        hmm_cal_kwargs = hmm_calibration_dto_kwargs(
            hmm_result, calibration_enabled=hmm_calibration_enabled,
        )
        if hmm_cal_kwargs:
            hmm_data_as_of = hmm_cal_kwargs.pop("hmm_data_as_of")

        # NOTE: SAHMREALTIME is never a key in macro_raw -- de.fetch_macro_raw()
        # only ever populates T10Y2Y/BAMLH0A0HYM2/UNRATE/VIXCLS (see
        # data_engine.py::fetch_macro_raw / _MACRO_HARDCODED_FALLBACK). Reading
        # macro_raw.get("SAHMREALTIME", 0.0) here was therefore dead code --
        # it silently returned 0.0 every cycle regardless of FRED health,
        # meaning this DTO's Sahm-driven kill-switch input never reflected a
        # real reading. Fixed by actually computing it via
        # MacroEngine._calculate_sahm_rule_detailed(), the same primitive
        # pipeline/production_steps.py's MacroStep already uses.
        sahm_val, sahm_used_fallback = me._calculate_sahm_rule_detailed()

        data_unavailable = (
            macro_killswitch_data_unavailable(macro_raw, fabricated_keys=macro_raw_fabricated_keys)
            or sahm_used_fallback
        )

        dto = MacroEconomicDTO(
            yield_curve_10y_2y=float(macro_raw.get("T10Y2Y", 0.5)),
            high_yield_oas=float(macro_raw.get("BAMLH0A0HYM2", 3.5)),
            # Never fetched into macro_raw -> NaN (unmeasured), not the old
            # 2.0 / 4.0 literals that fabricated a 2.0 real yield (CONSTRAINT #4).
            inflation_rate=float(macro_raw.get("CPIAUCSL_YoY", float("nan"))),
            nominal_10y=float(macro_raw.get("DGS10", float("nan"))),
            vix_value=float(macro_raw.get("VIXCLS", 18.0)),
            sahm_rule_indicator=sahm_val,
            hmm_risk_on_probability=hmm_prob,
            hmm_regime_state=hmm_state,
            data_unavailable=data_unavailable,
            sahm_used_fallback=bool(sahm_used_fallback),
            hmm_data_as_of=hmm_data_as_of,
            macro_data_as_of=macro_data_as_of,
            **hmm_cal_kwargs,
        )
        logger.info(
            "Macro DTO built — regime=%s  VIX=%.1f  HMM=%.2f  data_unavailable=%s  "
            "SPY last bar=%s.",
            dto.market_regime,
            dto.vix,
            hmm_prob if hmm_prob is not None else float("nan"),
            data_unavailable,
            hmm_data_as_of,
        )
        return dto

    except Exception as exc:
        logger.warning("Macro DTO construction failed (%s); using neutral defaults.", exc)
        return MacroEconomicDTO(
            yield_curve_10y_2y=0.50,
            high_yield_oas=3.50,
            inflation_rate=3.0,
            nominal_10y=4.5,
            vix_value=18.0,
            sahm_rule_indicator=0.0,
            data_unavailable=True,
        )


# ---------------------------------------------------------------------------
# Context pre-compute (cross-sectional ranks + multifactor composites)
# ---------------------------------------------------------------------------

#: The benchmark the pipeline's relative strength is measured against
#: (``processing_engine.calculate_technical_metrics`` reads ``raw['SPY']``).
BENCHMARK_SYMBOL = "SPY"

#: Floor on the advisory bars window: the 12-1m cross-sectional momentum in
#: ``build_context_extras`` needs ``252 + 22 + 1 = 275`` *trading* days, and
#: 450 calendar days (~310 trading days) clears that with headroom (it also
#: maps yfinance to its "2y" period, avoiding a "1y" pull that tops out near
#: 252 rows).
_MIN_BARS_LOOKBACK_DAYS = 450  # == data.bars_window.MIN_SERVING_LOOKBACK_DAYS (pinned by a test)


def advisory_bars_lookback_days() -> int:
    """Calendar-day bars window for the advisory (live-queue) path.

    The pipeline computes its technicals on ``DataEngine.fetch_technical_raw_cached``
    bars, ``settings.BARS_BACKFILL_DAYS`` calendar days. The advisory path uses
    the same window so the indicators that depend on the window length are the
    same numbers on both paths: ROC_12M needs 254 rows (a 252-row window left it
    unmeasured, so timeseries_momentum scored 0 on every live-queue symbol --
    scoring-parity reason G), and "RS vs SPY", Sortino and max drawdown are
    measured over the whole window. Never below ``_MIN_BARS_LOOKBACK_DAYS``.

    Since 2026-12-21 the pipeline applies the same floor
    (``data.bars_window.serving_lookback_days``), so both paths serve one
    window whatever ``BARS_BACKFILL_DAYS`` says.
    """
    from data.bars_window import serving_lookback_days

    return serving_lookback_days()


def _fetch_bars_one(sym: str, market: MarketDataProvider, store: Any, lookback_days: int) -> Optional[pd.DataFrame]:
    """One symbol's bars: HistoricalStore when given, else the provider."""
    if store is not None:
        return store.get_bars(sym, lookback_days=lookback_days, provider=market)
    return market.get_intraday_bars(sym, lookback_days=lookback_days)


def _bars_store() -> Any:
    if not settings.HISTORICAL_STORE_ENABLED:
        return None
    try:
        from data.historical_store import HistoricalStore
        return HistoricalStore()
    except Exception as exc:
        logger.warning("HistoricalStore unavailable; using direct provider. %s", exc)
        return None


def fetch_bars_for_universe(
    symbols: List[str],
    market: MarketDataProvider,
) -> Dict[str, pd.DataFrame]:
    """Fetch OHLCV history for all symbols via the market provider, over
    :func:`advisory_bars_lookback_days` calendar days (the pipeline's window).

    Returns a dict symbol → DataFrame.  Failures are dead-lettered per symbol
    so one bad ticker never aborts the pre-compute pass.
    """
    _store = _bars_store()
    lookback_days = advisory_bars_lookback_days()

    bars: Dict[str, pd.DataFrame] = {}
    for sym in symbols:
        try:
            df = _fetch_bars_one(sym, market, _store, lookback_days)
            if df is not None and not df.empty:
                bars[sym] = df
        except Exception as exc:
            logger.debug("Bars pre-fetch skipped for %s: %s", sym, exc)
    logger.info("Pre-fetched bars for %d / %d symbols.", len(bars), len(symbols))
    return bars


def fetch_benchmark_bars(
    market: MarketDataProvider,
    bars_dict: Optional[Dict[str, pd.DataFrame]] = None,
) -> Optional[pd.DataFrame]:
    """The benchmark's (SPY) bars over the advisory window, for relative
    strength on the advisory path. Reuses ``bars_dict['SPY']`` when the
    universe already holds SPY. ``None`` when unavailable (relative strength
    is then unmeasured -- NaN, never a fabricated 0.0). Never raises."""
    if bars_dict:
        held = bars_dict.get(BENCHMARK_SYMBOL)
        if held is not None and not held.empty:
            return held
    try:
        df = _fetch_bars_one(BENCHMARK_SYMBOL, market, _bars_store(), advisory_bars_lookback_days())
    except Exception as exc:
        logger.warning("Benchmark %s bars unavailable for the advisory path (%s); "
                       "relative strength is unmeasured this cycle.", BENCHMARK_SYMBOL, exc)
        return None
    if df is None or df.empty:
        logger.warning("Benchmark %s bars empty for the advisory path; relative strength "
                       "is unmeasured this cycle.", BENCHMARK_SYMBOL)
        return None
    return df


def fetch_fundamentals_for_universe(
    symbols: List[str],
    market: MarketDataProvider,
) -> Dict[str, FundamentalDataDTO]:
    """Fetch fundamentals for the full universe and build FundamentalDataDTOs.

    Feeds the multifactor raw-input pre-compute in ``build_context_extras``
    (value/quality/low-vol/size come from each DTO's ``raw_info`` via
    ``ProcessingEngine.calculate_fundamental_metrics()``). Same
    HistoricalStore-first-then-direct-provider routing as
    ``engine.advisory.evaluate()``'s own Step 3, generalized across the whole
    universe up front instead of one symbol at a time mid-loop.

    Returns a dict symbol → FundamentalDataDTO. Failures are dead-lettered per
    symbol so one bad ticker never aborts the pre-compute pass.
    """
    _store = None
    if settings.HISTORICAL_STORE_ENABLED:
        try:
            from data.historical_store import HistoricalStore
            _store = HistoricalStore()
        except Exception as exc:
            logger.warning(
                "HistoricalStore unavailable for fundamentals pre-fetch; using direct provider. %s", exc
            )

    fund_dtos: Dict[str, FundamentalDataDTO] = {}
    for sym in symbols:
        try:
            raw: Dict[str, Any] = {}
            if _store is not None:
                raw = _store.get_fundamentals_raw(
                    sym, max_age_days=settings.FUNDAMENTALS_REFRESH_DAYS, provider=market
                ) or {}
            if not raw:
                raw = market.get_fundamentals(sym) or {}
            if raw:
                fund_dtos[sym] = FundamentalDataDTO.from_raw_dict(sym, raw)
        except Exception as exc:
            logger.debug("Fundamentals pre-fetch skipped for %s: %s", sym, exc)
    logger.info("Pre-fetched fundamentals for %d / %d symbols.", len(fund_dtos), len(symbols))
    return fund_dtos


def build_realized_vol_60d_map(bars_dict: Dict[str, pd.DataFrame], processing_engine: Any) -> Dict[str, float]:
    """Per-ticker 60-day annualized realized vol, sourced from
    ``ProcessingEngine.calculate_momentum_metrics()`` (the SAME formula
    ``main_orchestrator.py``'s technical pipeline uses) so the multifactor
    low-volatility factor input is computed identically in both entry points.

    Feeds ``calculate_fundamental_metrics()``'s ``low_vol_score``. Missing or
    insufficient-history (< 253 rows) tickers are simply absent from the
    returned map — NaN downstream, never fabricated (CONSTRAINT #4).
    """
    realized_vol_60d_map: Dict[str, float] = {}
    for sym, df in bars_dict.items():
        try:
            momentum_df = processing_engine.calculate_momentum_metrics(df.copy())
            if momentum_df.empty:
                continue
            vol = momentum_df["Realized_Vol_60D"].iloc[-1]
            if pd.notna(vol):
                realized_vol_60d_map[sym] = float(vol)
        except Exception as exc:
            logger.debug("Realized_Vol_60D skipped for %s: %s", sym, exc)
    return realized_vol_60d_map


def build_scoring_edge_ratio_map(
    bars_dict: Optional[Dict[str, pd.DataFrame]], store: Any
) -> Dict[str, float]:
    """``{symbol: Edge Ratio}`` for scoring, from ``store``'s past closed trades.

    The one wrapper both scoring paths call (``StrategyEvalStep`` and
    ``build_context_extras`` -> ``engine.advisory.evaluate``), so paper and the
    live queue score the same value. Reads the closed-trades table through
    ``sizing.kelly.cached_closed_trades`` -- inside ``sizing_cycle_cache()``
    that is the same single read Kelly sizing already made this cycle, not
    one per symbol.

    Model trades only: the ledger is passed through
    ``execution.model_trade_policy.filter_model_trades(closed,
    strategy_col="strategy")`` (allowlisted ``settings.MODEL_TRADE_STRATEGIES``,
    no option contracts, operator-excluded trades dropped; no date cut), then
    ``group_round_trips_df`` (the partial closes of one position are one
    trade), so a manual MCP trade or a non-model strategy never moves a
    symbol's score.
    Math, lookahead rule, unmeasurable-trade skips, shrinkage and NaN cases:
    ``evaluation_engine.scoring_edge_ratios``; thresholds:
    ``settings.EDGE_RATIO_SCORING_MIN_TRADES`` /
    ``EDGE_RATIO_SCORING_LOOKBACK_TRADES`` / ``EDGE_RATIO_SCORING_PRIOR_TRADES``
    / ``EDGE_RATIO_SCALE_TOLERANCE``. Any failure -> ``{}`` (every symbol
    unmeasured, NaN), never a raise.
    """
    if store is None or not bars_dict:
        return {}
    try:
        from evaluation_engine import scoring_edge_ratios
        from execution.model_trade_policy import filter_model_trades, group_round_trips_df
        from settings import settings as _settings
        from sizing.kelly import cached_closed_trades

        # One position round trip is one trade toward the per-symbol minimum
        # and lookback (a capped exit spread over k cycles is not k trades).
        closed = group_round_trips_df(
            filter_model_trades(cached_closed_trades(store), strategy_col="strategy")
        )
        return scoring_edge_ratios(
            closed,
            bars_dict,
            min_trades=int(getattr(_settings, "EDGE_RATIO_SCORING_MIN_TRADES", 10)),
            lookback_trades=int(getattr(_settings, "EDGE_RATIO_SCORING_LOOKBACK_TRADES", 20)),
            prior_trades=int(getattr(_settings, "EDGE_RATIO_SCORING_PRIOR_TRADES", 10)),
            scale_tolerance=float(getattr(_settings, "EDGE_RATIO_SCALE_TOLERANCE", 0.02)),
        )
    except Exception as exc:  # noqa: BLE001 - unmeasured Edge Ratio, never a crash
        logger.debug("Scoring Edge Ratio map unavailable: %s", exc)
        return {}


def build_context_extras(
    symbols: List[str],
    bars_dict: Dict[str, pd.DataFrame],
    macro_dto: MacroEconomicDTO,
    market: MarketDataProvider,
    *,
    benchmark_bars: Optional[pd.DataFrame] = None,
    shared_context: Optional[SignalContext] = None,
) -> Dict[str, Any]:
    """Build universe-wide pre-computed signal context for injection into advisory.

    Computes 12-1m cross-sectional momentum ranks and Fama-French multifactor
    composites by running global_registry.run_pre_compute() on a minimal
    universe DataFrame.  The result is passed as context_extras to each
    advisory.evaluate() call so cross-sectional and multifactor signals score
    with real data instead of their neutral-0 fallback.

    Every pre-computed ``SignalContext`` field
    (``strategy_engine.precomputed_context_fields()``) is exported under its
    own name, so ``StrategyEngine.evaluate_security`` hands the advisory path
    the same context the pipeline scores with.

    ``shared_context``: the pipeline's own context after its
    ``run_pre_compute`` this cycle (``ctx.context_extras["shared_context"]``).
    When given, its pre-computed fields are used as-is and the pass is not run
    a second time (one source of truth for the cycle's ranks). When ``None``
    the pass runs here over ``symbols`` -- the cycle universe.

    ``benchmark_bars``: the cycle's SPY bars (``ctx.tech_raw["SPY"]``). When
    ``None`` they are fetched over the advisory window; exported as
    ``"benchmark_bars"`` (absent when unavailable) so the advisory path's
    technicals measure relative strength against SPY like the pipeline's.

    Returns an empty dict (and logs a warning) if pre_compute raises.
    """
    # This is a THIRD hand-duplicated copy of the same Jegadeesh-Titman (1993)
    # 12-1m momentum formula -- see main_orchestrator.py::compute_xsec_momentum_ranks
    # (the reference implementation) and pipeline/production_steps.py::
    # _compute_xsec_momentum (the live orchestrator-path copy, whose own
    # docstring names all three and cross-references this one). If
    # SKIP_DAYS/LOOKBACK_DAYS ever change here, change them in both of those
    # too -- tests/test_xsec_momentum_advisory_parity.py numerically verifies
    # all three stay in agreement at their shared default constants and will
    # fail CI on drift (this copy hardcodes the constants as locals rather
    # than parameters, so only the default-constants comparison applies to it).
    SKIP_DAYS = 22       # 1-month skip for Jegadeesh-Titman momentum
    LOOKBACK_DAYS = 252  # 12-month lookback
    REQUIRED = LOOKBACK_DAYS + SKIP_DAYS + 1

    try:
        # ── Step 1: compute 12-1m cross-sectional returns ────────────────────
        xsec_return: Dict[str, float] = {}
        for sym, df in bars_dict.items():
            close = df["Close"].dropna()
            if len(close) < REQUIRED:
                continue
            p_recent = float(close.iloc[-(SKIP_DAYS + 1)])
            p_old = float(close.iloc[-(LOOKBACK_DAYS + 1)])
            if p_old > 0:
                xsec_return[sym] = p_recent / p_old - 1.0

        if xsec_return:
            ret_series = pd.Series(xsec_return)
            xsec_rank_series = ret_series.rank(pct=True, ascending=True)
        else:
            xsec_rank_series = pd.Series(dtype=float)

        # ── Step 1b: fundamentals-derived multifactor raw inputs ─────────────
        # Mirrors main_orchestrator.py's calculate_fundamental_metrics() call so
        # signals/multifactor.py's Value/Quality/Low-Vol/Size composite gets real
        # inputs in this (advisory) path too, instead of silently scoring
        # 0 for every symbol every cycle. Any failure here degrades to an empty
        # dict (below) rather than aborting the whole pre-compute pass.
        #
        # With the pipeline's shared_context the pass below is skipped, so the
        # realized-vol map, the fundamental metrics and the universe frame --
        # which only feed run_pre_compute -- are not built. The fundamentals
        # DTOs are still fetched: they are exported as extras["fundamentals"]
        # (evaluate()'s Step 3 reuses them instead of a per-symbol fetch).
        fund_dtos: Dict[str, FundamentalDataDTO] = {}
        if shared_context is not None:
            try:
                fund_dtos = fetch_fundamentals_for_universe(symbols, market)
            except Exception as exc:
                logger.warning("Fundamentals pre-fetch failed (%s); the advisory "
                               "path fetches per symbol this cycle.", exc)
            # The pipeline already ran the pass over the same universe this
            # cycle: reuse its context rather than recompute it.
            shared_ctx = shared_context
            _ctx_source = "pipeline shared_context"
        else:
            fund_metrics: Dict[str, Dict[str, Any]] = {}
            try:
                from processing_engine import ProcessingEngine

                _pe = ProcessingEngine()
                realized_vol_60d_map = build_realized_vol_60d_map(bars_dict, _pe)
                fund_dtos = fetch_fundamentals_for_universe(symbols, market)
                fund_metrics = _pe.calculate_fundamental_metrics(fund_dtos, realized_vol_60d_map)
            except Exception as exc:
                logger.warning(
                    "Multifactor raw-input pre-compute failed (%s); "
                    "MultifactorSignal will score 0 for this cycle.", exc,
                )

            # ── Step 2: build a minimal universe DataFrame for pre_compute ────
            rows = []
            for sym in symbols:
                df = bars_dict.get(sym)
                price = float(df["Close"].iloc[-1]) if df is not None and not df.empty else 0.0
                fm = fund_metrics.get(sym, {})
                rows.append({
                    "Symbol": sym,
                    "Price": price,
                    "XSec_12_1M": xsec_return.get(sym, float("nan")),
                    "XSec_Momentum_Rank": (
                        float(xsec_rank_series[sym])
                        if sym in xsec_rank_series.index
                        else float("nan")
                    ),
                    "Market Cap": fm.get("Market Cap", float("nan")),
                    "book_to_market": fm.get("book_to_market", float("nan")),
                    "earnings_yield": fm.get("earnings_yield", float("nan")),
                    "quality_factor_score": fm.get("quality_factor_score", float("nan")),
                    "low_vol_score": fm.get("low_vol_score", float("nan")),
                    "log_market_cap": fm.get("log_market_cap", float("nan")),
                })
            universe_df = pd.DataFrame(rows)

            # ── Step 3: run global_registry.run_pre_compute() ────────────────
            stub_bar = MarketBarDTO(
                date=datetime.now(),
                ticker="__UNIVERSE__",
                open_price=100.0,
                high_price=100.0,
                low_price=100.0,
                close_price=100.0,
                volume=0,
            )
            # Universe stub for pre_compute (which reads the universe frame, never
            # this): every fundamentals field "not reported", not fabricated zeros.
            stub_fund = FundamentalDataDTO.unavailable("__UNIVERSE__", company_name="Universe stub")
            shared_ctx = SignalContext(bar=stub_bar, fundamentals=stub_fund, macro=macro_dto)
            global_registry.run_pre_compute(universe_df, shared_ctx)
            _ctx_source = "advisory pre_compute"

        logger.info(
            "Context pre-compute (%s): %d xsec ranks, %d multifactor scores.",
            _ctx_source,
            len(shared_ctx.xsec_percentile_ranks),
            len(shared_ctx.multifactor_scores),
        )
        from strategy_engine import precomputed_context_fields

        extras: Dict[str, Any] = {
            # Every pre-computed SignalContext field under its own name
            # (xsec_percentile_ranks, multifactor_scores, lgbm_scores,
            # news_sentiment_scores, earnings_dates,
            # sentiment_credibility_scores, sector_quality_ranks).
            # (Both xsec_percentile_ranks and multifactor_scores are among
            # them; they are not listed a second time.)
            **{name: getattr(shared_ctx, name) for name in precomputed_context_fields()},
            # Raw 12-1m cross-sectional return per symbol (already computed above
            # as `xsec_return`); surfaced so the advisory path reaches parity with
            # main_orchestrator's rich snapshot for factors.xsec_12_1m. {} when no
            # symbol had enough history — a missing symbol degrades to NaN/null
            # downstream, never a fabricated 0.0 (CONSTRAINT #4).
            "xsec_12_1m": dict(xsec_return),
            "bars": bars_dict,
            "fundamentals": fund_dtos,
        }

        # SPY bars for the advisory path's relative strength (reason E).
        # Absent when unavailable: relative strength is then NaN, never 0.0.
        _bench = benchmark_bars
        if _bench is None or getattr(_bench, "empty", True):
            _bench = fetch_benchmark_bars(market, bars_dict)
        if _bench is not None and not _bench.empty:
            extras["benchmark_bars"] = _bench
            # Its sorted closes, once per cycle: evaluate() measures each
            # symbol's relative strength against these instead of re-running
            # SPY's whole indicator set per symbol
            # (engine.advisory.technical_metrics_vs_benchmark).
            if "Close" in _bench.columns:
                extras["benchmark_close"] = _bench.sort_index()["Close"]
                # ...and normalized once (NaNs dropped, tz-naive dates, sorted,
                # de-duplicated) so each symbol's window return is a lookup, not a
                # re-normalization of the whole SPY series. Same value as the raw
                # series gives (tests/test_advisory_prepared_benchmark_parity.py).
                try:
                    from processing_engine import PreparedBenchmark

                    extras["benchmark_prepared"] = PreparedBenchmark(extras["benchmark_close"])
                except Exception as exc:  # noqa: BLE001 -- evaluate() falls back to the raw series
                    logger.debug("advisory inputs: prepared benchmark unavailable — %s", exc)

        # news_catalyst.pre_compute() (run inside run_pre_compute above) wrote
        # per-symbol FinBERT scores onto shared_ctx.news_sentiment_scores. Empty /
        # absent when the module didn't run (news provider not configured, unregistered) — a
        # symbol absent then degrades to null downstream, never fabricated.
        _news = getattr(shared_ctx, "news_sentiment_scores", None)
        if isinstance(_news, dict) and _news:
            extras["news_sentiment"] = dict(_news)

        # CoVaR proxy (portfolio-wide max pairwise |corr|). Mirrors
        # processing_engine.calculate_technical_metrics()'s Topic-30 computation
        # over the universe returns matrix, so the advisory path reaches parity for
        # risk.covar_proxy. Portfolio-wide scalar (the advisory writer broadcasts it
        # to every symbol, same as the rich path). Emitted only when ≥2 symbols have
        # real returns AND the engine returns a non-zero value — its 0.0 no-data /
        # error sentinel is treated as "unavailable" (null), never a fabricated 0.0
        # (CONSTRAINT #4).
        try:
            from research_engine import AdvancedResearchEngine

            _returns = {
                _s: _d["Close"].pct_change(fill_method=None)
                for _s, _d in bars_dict.items()
                if _d is not None and not _d.empty and len(_d) >= 2
            }
            if len(_returns) >= 2:
                _covar = AdvancedResearchEngine().calculate_portfolio_covar_dependency(
                    pd.DataFrame(_returns)
                )
                if _covar and _covar != 0.0:
                    extras["covar_proxy"] = float(_covar)
        except Exception as _cov_exc:
            logger.debug("CoVaR proxy pre-compute skipped: %s", _cov_exc)

        # Per-symbol post-trade excursion (MFE / MAE / Edge Ratio / Realized
        # Slippage) from the latest CLOSED trade in the shared TransactionsStore +
        # the already-fetched bars. Reuses evaluation_engine.EvaluationEngine's
        # calculate_edge_ratio and calculate_realized_slippage — the SAME two
        # methods evaluate_portfolio() calls to populate dashboard_df's
        # 'MFE'/'MAE'/'Edge Ratio'/'Realized Slippage' columns on the rich
        # orchestrator path (pipeline/production_steps.py's evaluate_portfolio()
        # call), so this is a genuine parity fix, not a different metric under the
        # same name. NOTE: this is distinct from
        # research_engine.AdvancedResearchEngine.calculate_realized_slippage(
        # transactions_df) — a portfolio-wide bps scalar over a Trans-Code/Amount/
        # Commission transactions SHEET that neither path actually threads into the
        # dashboard's 'Realized Slippage' column (that column is overwritten by
        # evaluate_portfolio() later in the rich pipeline) — EvaluationEngine's
        # two-argument, per-symbol calculate_realized_slippage(entry_price,
        # arrival_price) is the real source, and needs only entry price (from the
        # trade record) + current price (the latest close, mirroring the rich
        # path's `row['Price']`), both already available here.
        # A symbol with no closed trade is omitted → NaN/null downstream (honest
        # by construction on a fresh install, lighting up as record_trade()/
        # Robinhood reconstruction accrue history).
        try:
            from data.market_data import get_provider
            from engine.advisory import _get_transactions_store
            from evaluation_engine import EvaluationEngine

            _store = _get_transactions_store()
            _ee = EvaluationEngine()
            # Opt-in intraday-hourly excursion (Phase-1 audit item B2,
            # settings.EXCURSION_INTRADAY_ENABLED): passed through on every
            # call below regardless of the flag -- calculate_edge_ratio itself
            # checks the setting and only uses these when it's True, so this
            # is a no-op (identical to the pre-existing daily-only call) when
            # the flag is off (the default).
            try:
                _intraday_provider = get_provider()
            except Exception:
                _intraday_provider = None
            from execution.model_trade_policy import filter_model_trades

            _excursion: Dict[str, Dict[str, float]] = {}
            # One batch read and one model-trade filter per cycle, not one
            # query + filter per symbol (CLAUDE.md "Per-symbol loops do
            # per-symbol work only"; batch review 13, br019). The filter's
            # exclusions and round-trip merges are keyed on the symbol, so
            # filtering the combined frame equals filtering each symbol's.
            # Model outcomes only (same rule as evaluate_portfolio): a manual
            # MCP 'Manual Trade' row must not become the displayed MFE/MAE/
            # Edge Ratio of this symbol. A failed read degrades to "no
            # history" for every symbol, as the per-symbol read did.
            _model_hist_by_symbol: Dict[str, pd.DataFrame] = {}
            try:
                _symbols = [s for s, d in bars_dict.items() if d is not None and not d.empty]
                _batch = _store.get_trade_histories_batch(_symbols) if _symbols else {}
                _frames = [f for f in (_batch or {}).values() if f is not None and not f.empty]
                if _frames:
                    _all_th = filter_model_trades(pd.concat(_frames, ignore_index=True))
                    if not _all_th.empty:
                        _model_hist_by_symbol = {
                            str(k): g for k, g in _all_th.groupby(
                                _all_th["symbol"].astype(str).str.strip().str.upper()
                            )
                        }
            except Exception as _exc:  # noqa: BLE001 -- degrade, never crash the cycle
                logger.debug("excursion: batch trade-history read failed (%s)", _exc)
                _model_hist_by_symbol = {}
            for _s, _d in bars_dict.items():
                if _d is None or _d.empty:
                    continue
                _th = _model_hist_by_symbol.get(str(_s).strip().upper())
                if _th is None or _th.empty:
                    continue
                _th = _th.copy()
                _th["entry_ts"] = pd.to_datetime(_th["entry_ts"])
                _th = _th.sort_values("entry_ts", ascending=False)
                _latest = _th.iloc[0]
                _exit_ts = _latest.get("exit_ts")
                if _exit_ts is None or pd.isna(_exit_ts):
                    continue  # only a CLOSED trade has a defined hold window
                _entry_price = float(_latest["entry_price"])
                _res = _ee.calculate_edge_ratio(
                    _d, _entry_price, _latest["entry_ts"], _exit_ts,
                    symbol=_s, intraday_provider=_intraday_provider,
                    # trades.side is 'long'/'short': a short's favourable
                    # excursion is the drop below entry, not the rise above.
                    side=_latest.get("side"),
                )
                _arrival_price = float(_d["Close"].iloc[-1])
                _slippage = (
                    _ee.calculate_realized_slippage(_entry_price, _arrival_price)
                    if (_entry_price > 0 and _arrival_price > 0)
                    else float("nan")
                )
                _excursion[_s] = {
                    "MFE": _res.get("MFE", float("nan")),
                    "MAE": _res.get("MAE", float("nan")),
                    "Edge Ratio": _res.get("Edge Ratio", float("nan")),
                    "Realized Slippage": _slippage,
                }
            if _excursion:
                extras["excursion"] = _excursion
        except Exception as _exc_exc:
            logger.debug("Excursion pre-compute skipped: %s", _exc_exc)

        # Per-symbol Edge Ratio that SCORES (signals/edge_garch.py, the
        # MetaLabeler): mean MFE / mean MAE of the symbol's past closed trades,
        # through the same wrapper StrategyEvalStep uses, so the live queue and
        # the paper pipeline score the same value. engine.advisory.evaluate
        # reads it; a symbol missing from the map scores with NaN. ("excursion"
        # above is display only: the latest closed trade.)
        try:
            from engine.advisory import _get_transactions_store as _get_store

            _edge_map = build_scoring_edge_ratio_map(bars_dict, _get_store())
            if _edge_map:
                extras["edge_ratio_scoring"] = _edge_map
        except Exception as _edge_exc:  # noqa: BLE001 - unmeasured, never a crash
            logger.debug("Scoring Edge Ratio pre-compute skipped: %s", _edge_exc)

        return extras

    except Exception as exc:
        logger.warning(
            "Context pre-compute failed (%s); cross-sectional signals will score 0.", exc
        )
        return {}

