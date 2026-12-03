"""validation/pbo_basis.py — what a recorded PBO number is based on.

Most ``STRATEGY_REGISTRY`` adapters put ONE fixed specification (one trial)
through CPCV. ``validation.metrics.probability_of_backtest_overfitting`` then
has no peer set to rank the in-sample winner against, and records PBO = 0.0 by
a documented single-specification convention, which passes the ``PBO < PBO_MAX``
gate. The gate keeps that behavior exactly (operator decision 2026-11-30).
This module only labels the number, so no report, payload, MCP tool or screen
presents that 0.0 as a measurement:

* ``"single_trial"`` -- n_trials <= 1: PBO is unmeasured (convention 0.0).
* ``"cpcv"``         -- n_trials >= 2: PBO is a real CPCV rank statistic.
* ``None``           -- the trial count is unknown (a record written before
  ``n_trials`` was persisted, or a malformed value), or the recorded PBO is
  missing/non-finite. Never guessed either way (CONSTRAINT #4).

A PBO that is null/NaN (CPCV produced no measurable path, or the strategy
returned no trials) is never "single_trial": ``deployable`` failed closed on
it, and calling it the passing 0.0 convention would tell the operator the
gate passed when it failed on missing data (batch review 13, br012). The
finiteness check therefore runs first everywhere a basis is derived or used.

Stdlib only: ``pilots/*`` read helpers import it, and they must stay
dependency-light (``tests/test_pilots_strategy_matrix.py``).
"""

from __future__ import annotations

import math
from typing import Any, Mapping, Optional

__all__ = [
    "PBO_BASIS_CPCV",
    "PBO_BASIS_SINGLE_TRIAL",
    "PBO_SINGLE_TRIAL_LABEL",
    "format_pbo",
    "is_finite_pbo",
    "pbo_basis",
    "pbo_basis_of",
]

_UNSET: Any = object()

PBO_BASIS_SINGLE_TRIAL = "single_trial"
PBO_BASIS_CPCV = "cpcv"
_VALID_BASES = (PBO_BASIS_SINGLE_TRIAL, PBO_BASIS_CPCV)

#: Text shown wherever a single-trial PBO would otherwise print as 0.00.
PBO_SINGLE_TRIAL_LABEL = "unmeasured (single trial)"


def is_finite_pbo(pbo: Any) -> bool:
    """True when ``pbo`` is a real, finite number (not None/bool/NaN/inf)."""
    if pbo is None or isinstance(pbo, bool):
        return False
    try:
        return math.isfinite(float(pbo))
    except (TypeError, ValueError):
        return False


def pbo_basis(n_trials: Any, pbo: Any = _UNSET) -> Optional[str]:
    """``"single_trial"`` / ``"cpcv"`` from a trial count, ``None`` if unknown.

    A bool, a non-numeric value, a non-finite or non-integral number, or a
    count below 1 is unknown (``None``), never a guessed basis. When ``pbo``
    is passed and is not a finite number the PBO is unmeasured, so there is
    nothing to label: ``None``.
    """
    if pbo is not _UNSET and not is_finite_pbo(pbo):
        return None
    if n_trials is None or isinstance(n_trials, bool):
        return None
    try:
        n = float(n_trials)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(n) or n < 1 or n != int(n):
        return None
    return PBO_BASIS_SINGLE_TRIAL if n <= 1 else PBO_BASIS_CPCV


def pbo_basis_of(record: Optional[Mapping[str, Any]]) -> Optional[str]:
    """The PBO basis of a validation record (summary JSON, history row, DB row).

    An explicit valid ``pbo_basis`` wins; otherwise it is derived from
    ``n_trials``, then from ``dsr_inputs["n_trials"]`` (the same CPCV run).
    ``None`` when none of them is usable, and whenever the record carries a
    ``pbo`` that is null/non-finite (an unmeasured PBO is never labelled).
    """
    if not isinstance(record, Mapping):
        return None
    if "pbo" in record and not is_finite_pbo(record.get("pbo")):
        return None
    explicit = record.get("pbo_basis")
    if explicit in _VALID_BASES:
        return explicit
    basis = pbo_basis(record.get("n_trials"))
    if basis is not None:
        return basis
    dsr_inputs = record.get("dsr_inputs")
    if isinstance(dsr_inputs, Mapping):
        return pbo_basis(dsr_inputs.get("n_trials"))
    return None


def format_pbo(pbo: Any, basis: Optional[str], digits: int = 2) -> str:
    """Plain-text PBO for reports and MCP tools.

    A missing or non-finite value is ``"unavailable"`` whatever the basis
    (checked first: an unmeasured PBO is never the single-trial convention);
    a single-trial PBO is ``PBO_SINGLE_TRIAL_LABEL`` whatever finite number
    was recorded; otherwise the number to ``digits`` places.
    """
    if not is_finite_pbo(pbo):
        return "unavailable"
    if basis == PBO_BASIS_SINGLE_TRIAL:
        return PBO_SINGLE_TRIAL_LABEL
    return f"{float(pbo):.{digits}f}"
