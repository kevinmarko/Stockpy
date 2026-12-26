"""Reuse identical GJR-GARCH fits between tests that run a whole lab pipeline.

The lab replay and shadow tests run the full pipeline over the same seeded bars again and again, so
most fits repeat an input that was already fitted. A fit is a function of its input array alone, so
an answer stored under the exact input bytes is the answer a second fit would give. Every distinct
input is still fitted by the real function.

Opt in only from a fixture of a test that is about the pipeline around the model. A test that
compares two computations must keep fitting for real: with reuse, both sides would read one answer.
"""
from __future__ import annotations

import numpy as np

from validation import lab_forecast as lf

_REAL_FIT = lf.fit_gjr
_FITS: dict = {}


def _fit_once(returns):
    key = np.asarray(returns, dtype=np.float64).tobytes()
    if key not in _FITS:
        _FITS[key] = _REAL_FIT(returns)
    params = _FITS[key]
    return None if params is None else dict(params)


def reuse_identical_fits(monkeypatch) -> None:
    """Route ``lf.fit_gjr`` through the store for one test. A later ``setattr`` in the test wins."""
    monkeypatch.setattr(lf, "fit_gjr", _fit_once)
