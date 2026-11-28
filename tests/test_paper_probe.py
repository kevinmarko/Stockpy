"""``execution/paper_probe.py::probe_weight_for_row`` (moved out of
``main_orchestrator._probe_weight_for_row`` for rule study S6's arm B, study
automation D2 S6 PR 1): the move is behaviour-neutral.

``_reference`` is a verbatim copy of the function as it stood in
``main_orchestrator.py`` before the move (origin/main 109c0043). Every row in
the grid must give byte-identical ``(weight, reason)`` from the reference, the
new function and the orchestrator's alias.
"""
from __future__ import annotations

import itertools
import math
from types import SimpleNamespace

import pytest

import main_orchestrator
from execution.paper_probe import probe_weight_for_row


def _reference(row, base_weight, settings):
    """main_orchestrator._probe_weight_for_row before the move (verbatim body)."""
    def _num(key: str) -> float:
        try:
            v = float(row.get(key))
        except (TypeError, ValueError):
            return float("nan")
        return v

    dm_signal = str(row.get("DualMomentum_Signal", "") or "")
    safe_asset = str(getattr(settings, "DUAL_MOMENTUM_SAFE_ASSET", "") or "")
    risky = {str(s).upper() for s in (getattr(settings, "DUAL_MOMENTUM_RISKY_ASSETS", None) or [])}
    if safe_asset and dm_signal == safe_asset and str(row.get("Symbol", "")).upper() in risky:
        return 0.0, "dual_momentum_safe_asset"
    regime = _num("Regime_Multiplier")
    if not (regime > 0):  # False for NaN too
        return 0.0, "regime_multiplier_not_positive"
    meta = _num("Meta_Label_Composite")
    if not (meta > 0):
        return 0.0, "meta_label_not_positive"
    vol = _num("GARCH_Vol")
    if not (math.isfinite(vol) and vol > 0):
        return 0.0, "vol_unmeasured"
    return base_weight * min(regime, 1.0), None


_VALUES = (None, "x", float("nan"), -0.5, 0.0, 0.3, 1.0, 1.7, float("inf"), "0.8")
_DM = ("", "BIL", "unavailable", None)
_SYMS = ("SPY", "spy", "AAPL")


def _grid():
    for regime, meta, vol in itertools.product(_VALUES, (None, 0.0, 0.5, 1.0, float("nan")),
                                               (None, float("nan"), 0.0, -1.0, 0.2, "0.1")):
        yield {"Symbol": "AAPL", "Regime_Multiplier": regime, "Meta_Label_Composite": meta, "GARCH_Vol": vol}
    for sym, dm in itertools.product(_SYMS, _DM):
        yield {"Symbol": sym, "DualMomentum_Signal": dm, "Regime_Multiplier": 0.9, "Meta_Label_Composite": 1.0,
               "GARCH_Vol": 0.2}
    yield {}


def _same(a, b):
    return (float(a[0]).hex(), a[1]) == (float(b[0]).hex(), b[1])


@pytest.mark.parametrize("base", [0.01, 0.02, 0.0, 0.05])
def test_moved_function_and_alias_match_the_pre_move_code(monkeypatch, base):
    from settings import settings

    monkeypatch.setattr(settings, "DUAL_MOMENTUM_SAFE_ASSET", "BIL", raising=False)
    monkeypatch.setattr(settings, "DUAL_MOMENTUM_RISKY_ASSETS", ["SPY", "VEU"], raising=False)
    n = 0
    for row in _grid():
        want = _reference(row, base, settings)
        assert _same(probe_weight_for_row(row, base, settings), want), row
        assert _same(probe_weight_for_row(row, base), want), row  # default: the live singleton
        assert _same(main_orchestrator._probe_weight_for_row(row, base), want), row
        n += 1
    assert n > 300


def test_alias_reads_the_orchestrators_settings(monkeypatch):
    """The alias passes main_orchestrator's own ``settings``, as the inline
    function read it: swapping that module global still steers it."""
    fake = SimpleNamespace(DUAL_MOMENTUM_SAFE_ASSET="SHY", DUAL_MOMENTUM_RISKY_ASSETS=["QQQ"])
    monkeypatch.setattr(main_orchestrator, "settings", fake)
    r = {"Symbol": "QQQ", "DualMomentum_Signal": "SHY", "Regime_Multiplier": 1.0, "Meta_Label_Composite": 1.0,
         "GARCH_Vol": 0.2}
    assert main_orchestrator._probe_weight_for_row(r, 0.01) == (0.0, "dual_momentum_safe_asset")
    assert _reference(r, 0.01, fake) == (0.0, "dual_momentum_safe_asset")


def test_paper_probe_is_dependency_light():
    import ast
    import inspect

    import execution.paper_probe as pp

    tree = ast.parse(inspect.getsource(pp))
    top = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]
    mods = {(n.module if isinstance(n, ast.ImportFrom) else n.names[0].name) for n in top}
    assert mods <= {"__future__", "math", "typing"}, mods
