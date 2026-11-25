"""
InvestYo Quant Platform - Signal Registry
=========================================
Manages the registration and execution of pluggable SignalModules.
"""

import copy
import dataclasses
import logging
from typing import Any, Dict, Optional
import pandas as pd

from signals.base import SignalModule, SignalContext, SignalOutput

logger = logging.getLogger(__name__)


def _operator_disabled_modules() -> frozenset:
    """``settings.DISABLED_SIGNAL_MODULES`` as a set -- the same field and
    the same membership test the aggregator uses (``name in
    settings.DISABLED_SIGNAL_MODULES``; pydantic already parsed it into a
    ``list[str]``). Fails open to the empty set (run every module, the old
    behaviour) if settings cannot be read.
    """
    try:
        from settings import settings as _settings

        return frozenset(_settings.DISABLED_SIGNAL_MODULES or ())
    except Exception as exc:
        logger.warning(
            "SignalRegistry.run_pre_compute: could not read "
            "DISABLED_SIGNAL_MODULES (%s); running every module's pre_compute.",
            exc,
        )
        return frozenset()


def _snapshot_context(context: Any) -> Optional[Dict[str, Any]]:
    """Shallow copy of every field of a dataclass ``SignalContext`` (each
    dict field copied, so an in-place write to it is undone by restoring).
    ``None`` for a non-dataclass context (e.g. ``None`` in unit tests): then
    there is nothing to roll back.
    """
    if context is None or not dataclasses.is_dataclass(context):
        return None
    snap = {}
    for f in dataclasses.fields(context):
        value = getattr(context, f.name, None)
        snap[f.name] = copy.copy(value) if isinstance(value, (dict, list, set)) else value
    return snap


def _restore_context(context: Any, snap: Optional[Dict[str, Any]]) -> None:
    """Put ``context`` back to ``snap`` (see ``_snapshot_context``). Never raises."""
    if snap is None:
        return
    for name, value in snap.items():
        try:
            setattr(context, name, value)
        except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
            logger.warning(
                "SignalRegistry.run_pre_compute: could not restore context field %r (%s).",
                name, exc,
            )


class SignalRegistry:
    """Registry that maintains and executes pluggable signal modules."""

    def __init__(self):
        self._modules: Dict[str, SignalModule] = {}
        # Names whose pre_compute the last run_pre_compute() skipped (operator
        # disabled). Their vectorized "introspection" outputs are neutral
        # placeholders, so the signal score panel must not record them.
        # It also holds every name in last_pre_compute_failed below.
        self.last_pre_compute_skipped: frozenset = frozenset()
        # Names whose pre_compute RAISED in the last run_pre_compute(). Their
        # context fields were rolled back to empty and compute_all /
        # compute_all_vectorized leave them out until the next
        # run_pre_compute() (an honest gap, never a placeholder 0.0).
        self.last_pre_compute_failed: frozenset = frozenset()

    def register(self, module: SignalModule) -> None:
        """Registers a signal module instance.

        Finding 13 fix: previously this silently overwrote any existing
        entry under ``module.name`` with no signal to the caller -- a
        double-registration (e.g. two modules accidentally sharing a name,
        or the same module registered twice) would silently drop the first
        registration rather than being caught, violating this codebase's
        "never silently drop, skip, or double-register a module" convention
        (see the Branch Workflow / registry conventions notes). Raises
        ``ValueError`` naming the exact colliding name instead.
        """
        if not module.name:
            raise ValueError("Signal module must have a non-empty 'name' attribute.")
        if module.name in self._modules:
            existing = self._modules[module.name]
            if existing is module:
                # Re-registering the exact same instance is a harmless no-op
                # (e.g. a module re-imported under two different import
                # paths that both resolve to the same object) -- not a real
                # collision, so this does not raise.
                logger.warning(
                    "SignalRegistry.register: module '%s' was already registered "
                    "(same instance) -- ignoring duplicate registration.",
                    module.name,
                )
                return
            raise ValueError(
                f"Signal module name collision: '{module.name}' is already registered "
                f"(existing={existing!r}, new={module!r}). Every SignalModule must have "
                "a unique 'name' -- rename one of the two modules."
            )
        self._modules[module.name] = module

    def get(self, name: str) -> SignalModule:
        """Retrieves a registered signal module by name."""
        if name not in self._modules:
            raise KeyError(f"Signal module '{name}' not found in registry.")
        return self._modules[name]

    def get_all(self) -> Dict[str, SignalModule]:
        """Returns a copy of all registered signal modules."""
        return self._modules.copy()

    def unregister(self, name: str) -> None:
        """Removes a registered signal module by name, if present."""
        self._modules.pop(name, None)

    def run_pre_compute(
        self,
        universe_df: pd.DataFrame,
        context: SignalContext,
    ) -> None:
        """Call each module's pre_compute hook once per orchestrator cycle.

        Iterates the registry and invokes ``pre_compute(universe_df, context)``
        on every module.  Modules that have not overridden the hook (i.e. all
        per-ticker signal modules) execute the inherited no-op and return
        immediately.  Only cross-sectional modules (e.g.
        ``CrossSectionalMomentumSignal``) perform real work here.

        Parameters
        ----------
        universe_df : pd.DataFrame
            Current-cycle dashboard DataFrame with one row per ticker.
            Must contain at least a ``Symbol`` column and any features
            needed by cross-sectional modules.
        context : SignalContext
            Shared context whose ``xsec_percentile_ranks`` dict is populated
            in-place by any cross-sectional module's ``pre_compute``.

        Per-module isolation (CONSTRAINT #6, backlog B1): a module whose
        ``pre_compute`` raises is logged at WARNING with its name and the
        exception, the context is rolled back to its state before that module
        ran (so a half-written field stays absent, never partial or 0.0 --
        CONSTRAINT #4), the name goes into ``last_pre_compute_failed`` (and
        ``last_pre_compute_skipped``), and the next module runs. Before this,
        one raise aborted every later module and the StrategyEval step.
        """
        disabled = _operator_disabled_modules()
        skipped = []
        failed = []
        for name, module in self._modules.items():
            if name in disabled:
                # The aggregator drops a disabled module's output anyway
                # (SignalAggregator.aggregate: ``name in
                # settings.DISABLED_SIGNAL_MODULES``), so its universe-wide
                # pre-compute work -- network fetches, model inference -- is
                # skipped too. Any context fields it would fill stay at their
                # empty defaults, and the dashboard columns read from them go
                # NaN/"" (honest: the module did not run).
                skipped.append(name)
                continue
            snap = _snapshot_context(context)
            try:
                module.pre_compute(universe_df, context)
            except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
                _restore_context(context, snap)
                failed.append(name)
                logger.warning(
                    "SignalRegistry.run_pre_compute: module '%s' pre_compute raised "
                    "%s: %s -- its context fields are left empty and it is left out "
                    "of this cycle's scores; the other modules continue.",
                    name, type(exc).__name__, exc,
                )
        self.last_pre_compute_failed = frozenset(failed)
        self.last_pre_compute_skipped = frozenset(skipped) | self.last_pre_compute_failed
        if skipped:
            logger.debug(
                "SignalRegistry.run_pre_compute: skipped disabled module(s) %s "
                "(settings.DISABLED_SIGNAL_MODULES).",
                sorted(skipped),
            )

    def compute_all(self, row: pd.Series, context: SignalContext) -> Dict[str, SignalOutput]:
        """Executes compute() on all registered signal modules for a given row.

        Per-cycle feature-availability skip (graduated-degrade convention): a
        module whose required_features aren't present in THIS row this cycle is
        logged at WARNING and left absent from the returned dict, rather than
        raising and aborting every OTHER module's computation too. Mirrors the
        is_active_in_regime / DISABLED_SIGNAL_MODULES skip one layer up in
        SignalAggregator.aggregate(), which already tolerates absent keys
        silently. The module STAYS registered and contributes again the moment
        its feature reappears -- this is NOT the "silently drop/double-register
        a module" anti-pattern register()'s collision guard exists to prevent.

        Args:
            row: pandas Series representing indicator features.
            context: SignalContext containing MarketBar, Fundamentals, and Macro DTOs.

        Returns:
            Dict mapping signal names to SignalOutputs.
        """
        outputs = {}
        failed_pre = self.last_pre_compute_failed
        for name, module in self._modules.items():
            if name in failed_pre:
                # pre_compute raised this cycle (logged once there): its
                # context fields are empty, so any output would be a placeholder.
                continue
            missing = [f for f in module.required_features if f not in row]
            if missing:
                logger.warning(
                    "Signal '%s' skipped this cycle: required feature(s) %s missing from row.",
                    name, missing,
                )
                continue
            try:
                outputs[name] = module.compute(row, context)
            except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
                # Same graduated degrade as the missing-feature skip above:
                # absent from the dict (never a 0.0), the others still run.
                logger.warning(
                    "Signal '%s' left out: compute raised %s: %s.",
                    name, type(exc).__name__, exc,
                )
        return outputs

    def compute_all_vectorized(self, df: pd.DataFrame, context: SignalContext) -> Dict[str, pd.DataFrame]:
        """Same per-cycle skip and per-module isolation as compute_all() above, keyed on DataFrame columns.

        Args:
            df: pandas DataFrame representing indicator features for all tickers.
            context: SignalContext containing global context data.

        Returns:
            Dict mapping signal names to output DataFrames (with columns score, confidence, explanation, meta_label_proba).
        """
        outputs = {}
        failed_pre = self.last_pre_compute_failed
        for name, module in self._modules.items():
            if name in failed_pre:
                continue  # pre_compute raised this cycle (see compute_all)
            missing = [f for f in module.required_features if f not in df.columns]
            if missing:
                logger.warning(
                    "Signal '%s' skipped this cycle: required feature(s) %s missing from DataFrame columns.",
                    name, missing,
                )
                continue
            try:
                outputs[name] = module.compute_vectorized(df, context)
            except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
                # Before: one module raising failed the whole batch and the
                # caller fell back to the per-ticker path for every module.
                logger.warning(
                    "Signal '%s' left out of the vectorized batch: compute_vectorized "
                    "raised %s: %s.",
                    name, type(exc).__name__, exc,
                )
        return outputs


# Default global registry singleton
global_registry = SignalRegistry()
