"""
validation/var_es.py
====================
One-period Value-at-Risk and Expected Shortfall from a daily return series.

The single source of this math for the platform's two VaR/ES read surfaces:

* the MCP tool ``investyo_mcp_server.get_var_es_metrics`` (one ticker, 95 %,
  ``historical`` or ``parametric``), and
* the Pilots API's ``GET /risk/var-es`` (``pilots/var_es.py``: per held
  position plus the weighted portfolio, ``historical`` only).

Both call :func:`var_es_from_returns`, so the two can never drift apart.

Conventions
-----------
* ``var`` and ``es`` are RETURNS, signed as the return itself: a loss is a
  negative number (the MCP tool has always reported them this way, e.g.
  ``VaR (95%): -3.1000%``).
* ``historical``: ``var`` is the empirical ``(1 - confidence)`` quantile of
  the returns (``numpy.percentile``, linear interpolation); ``es`` is the
  mean of the returns at or below it.
* ``parametric``: normal VaR/ES from the sample mean and standard deviation.
* A return series with fewer than two finite values, or a standard deviation
  below ``1e-12`` (the repo's degenerate-std guard), gives ``var``/``es`` =
  ``None`` and a ``reason`` -- never a number computed from noise
  (CONSTRAINT #4).

The tail probability is rounded to 12 decimals before use, so
``confidence=0.95`` gives exactly the 5th percentile (``1 - 0.95`` is
``0.050000000000000044`` in floating point).

Dependencies: numpy, pandas and (lazily, for ``parametric``) scipy. No
project imports.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import numpy as np
import pandas as pd

__all__ = ["VarEsResult", "var_es_from_returns", "DEGENERATE_STD", "METHODS"]

#: Degenerate-std guard (CLAUDE.md: ``< 1e-12``, never an exact ``== 0``).
DEGENERATE_STD = 1e-12
METHODS = ("historical", "parametric")


@dataclass(frozen=True)
class VarEsResult:
    """Outcome of one VaR/ES computation.

    ``var``/``es`` are ``None`` exactly when ``reason`` is set.
    ``tail_count`` is the number of observations at or below ``var``
    (historical only; ``None`` for parametric or when unavailable).
    """

    var: Optional[float]
    es: Optional[float]
    sample_size: int
    std: Optional[float]
    confidence: float
    method: str
    tail_count: Optional[int] = None
    reason: Optional[str] = None

    @property
    def available(self) -> bool:
        return self.reason is None


def var_es_from_returns(
    returns: pd.Series,
    confidence: float = 0.95,
    method: str = "historical",
) -> VarEsResult:
    """VaR and ES of *returns* at *confidence* (see the module docstring).

    Raises ``ValueError`` only for a caller bug (``confidence`` outside
    ``(0, 1)`` or an unknown ``method``); a short or degenerate series is
    reported through ``reason``, never raised.
    """
    if method not in METHODS:
        raise ValueError(f"unknown method {method!r}; expected one of {METHODS}")
    conf = float(confidence)
    if not (0.0 < conf < 1.0):
        raise ValueError(f"confidence must be in (0, 1), got {confidence!r}")

    clean = pd.Series(returns, dtype=float)
    clean = clean[np.isfinite(clean.to_numpy())]
    n = int(len(clean))
    if n < 2:
        return VarEsResult(
            var=None, es=None, sample_size=n, std=None, confidence=conf, method=method,
            reason=f"need at least 2 finite returns, got {n}",
        )

    std_ret = clean.std()
    if np.isnan(std_ret) or std_ret < DEGENERATE_STD:
        return VarEsResult(
            var=None, es=None, sample_size=n,
            std=None if np.isnan(std_ret) else float(std_ret),
            confidence=conf, method=method,
            reason=f"degenerate return standard deviation ({std_ret})",
        )

    alpha = round(1.0 - conf, 12)
    if method == "historical":
        var = np.percentile(clean, alpha * 100.0)
        tail = clean[clean <= var]
        es = tail.mean()
        return VarEsResult(
            var=float(var), es=float(es), sample_size=n, std=float(std_ret),
            confidence=conf, method=method, tail_count=int(len(tail)),
        )

    from scipy.stats import norm

    mu = clean.mean()
    var = norm.ppf(alpha, mu, std_ret)
    es = mu - std_ret * norm.pdf(norm.ppf(alpha)) / alpha
    return VarEsResult(
        var=float(var), es=float(es), sample_size=n, std=float(std_ret),
        confidence=conf, method=method,
    )
