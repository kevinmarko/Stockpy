#!/usr/bin/env python3
"""How often does the naive forecast gate publish a model with NO skill?

Simulated data only: reads no ledger, writes nothing, no network. The cases and
the 7.5% bar were fixed before the first run in
``.claude/naive_gate_significance_implementation_plan.md``. Each simulated cell
is one symbol and horizon with ``--models`` unskilled models and 60
non-overlapping outcomes. Columns: the median-margin rule alone (the gate before
2026-12), the significance test alone, and both together (the gate now).

    python scripts/naive_gate_null_check.py [--cells 2000] [--seed 20261224]
Exit 0 when every no-skill case is at or under the bar, else 1.
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np  # noqa: E402

from forecasting.overlap_robust_test import lower_loss_p_value  # noqa: E402

BAR = 0.075
MARGIN = 0.005
ALPHA = 0.05
N_EFF = 60


def _daily(rng: np.random.Generator, n: int, kind: str) -> np.ndarray:
    """``n`` daily log returns with unit unconditional variance."""
    if kind == "normal":
        return rng.standard_normal(n)
    burn = 250
    z = rng.standard_t(5, n + burn) / np.sqrt(5.0 / 3.0)
    a, b = 0.08, 0.90
    out = np.empty(n + burn)
    var = 1.0
    for i in range(n + burn):
        out[i] = np.sqrt(var) * z[i]
        var = (1.0 - a - b) + a * out[i] ** 2 + b * var
    return out[burn:]


def _h_day(daily: np.ndarray, h: int) -> np.ndarray:
    c = np.concatenate(([0.0], np.cumsum(daily)))
    return c[h:] - c[:-h]


def _noise(rng: np.random.Generator, n: int, sd: float, rho: float) -> np.ndarray:
    e = rng.standard_normal(n)
    if rho:
        from scipy.signal import lfilter
        e = lfilter([np.sqrt(1 - rho ** 2)], [1.0, -rho], e)
    return sd * e


def simulate(case: str, h: int, kind: str, cells: int, models: int, seed: int) -> tuple:
    """``(margin_only, test_only, both)``: share of cells admitting any model."""
    rng = np.random.default_rng(seed)
    n = N_EFF * h
    hits = np.zeros(3)
    for _ in range(cells):
        x = _h_day(_daily(rng, n + h - 1, kind), h)
        naive = np.abs(x)
        any_ = np.zeros(3, dtype=bool)
        for _m in range(models):
            if case == "boundary":
                loss = np.abs(_h_day(_daily(rng, n + h - 1, kind), h))
            elif case.startswith("skill"):
                loss = np.abs(x * (1.0 - float(case.split()[1])) + _noise(rng, n, 0.25 * np.sqrt(h), 0.9))
            else:
                _, sd, rho = case.split()
                loss = np.abs(x - _noise(rng, n, float(sd) * np.sqrt(h), float(rho)))
            margin = np.median(loss) <= np.median(naive) * (1.0 - MARGIN)
            p = lower_loss_p_value(loss - naive, h)
            sig = p is not None and p <= ALPHA / models
            any_ |= (margin, sig, margin and sig)
        hits += any_
    return tuple(hits / cells)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cells", type=int, default=2000)
    ap.add_argument("--models", type=int, default=4)
    ap.add_argument("--seed", type=int, default=20261224)
    args = ap.parse_args(argv)
    null = ["boundary"] + [f"noise {sd} {rho}" for sd in (0.25, 0.5, 1.0) for rho in (0, 0.9)]
    power = ["skill 0.1", "skill 0.2", "skill 0.4"]
    worst = 0.0
    print(f"{'case':<16}{'h':>4} {'returns':<8}{'margin only':>13}{'test only':>11}{'both':>8}")
    for case in null + power:
        for h in (10, 30):
            for kind in ("normal", "garch-t"):
                m, t, b = simulate(case, h, kind, args.cells, args.models, args.seed)
                if case in null:
                    worst = max(worst, t, b)
                print(f"{case:<16}{h:>4} {kind:<8}{m:>13.1%}{t:>11.1%}{b:>8.1%}", flush=True)
    ok = worst <= BAR
    print(f"worst no-skill share with the test: {worst:.1%} (bar {BAR:.1%}) -> {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    from scripts._bootstrap import bootstrap

    bootstrap()
    sys.exit(main())
