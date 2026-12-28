"""Audit f0323: pairs entry honours the ADF-break and stop-loss conditions that
force an exit, so the position cannot enter and exit on alternate bars."""
import numpy as np

from signals.pairs_trading import _pairs_positions

ENTRY, EXIT, STOP, ADF = 2.0, 0.0, 4.0, 0.10


def _run(z, p):
    z = np.asarray(z, dtype=float)
    p = np.full(len(z), float(p)) if np.isscalar(p) else np.asarray(p, dtype=float)
    return _pairs_positions(z, p, ENTRY, EXIT, STOP, ADF).tolist()


def test_no_entry_while_cointegration_is_broken():
    # z beyond the entry band but the rolling ADF p-value says the pair broke.
    assert _run([0.0, -2.5, -2.6, -2.7], 0.5) == [0.0, 0.0, 0.0, 0.0]


def test_no_entry_beyond_the_stop():
    # |z| > stop on the entry bar would exit on the next bar: never enter.
    assert _run([0.0, -4.5, -4.6, -4.7], 0.01) == [0.0, 0.0, 0.0, 0.0]


def test_stop_out_does_not_reenter_until_z_is_back_inside_the_entry_band():
    z = [0.0, -2.5, -3.0, -4.5,   # long, long, STOP (flat)
         -3.5, -3.0, -2.5,        # inside the stop but still in the entry band: stay flat
         -1.0,                    # back inside the entry band: re-armed
         -2.5]                    # a fresh entry is allowed again
    pos = _run(z, 0.01)
    assert pos == [0.0, 1.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0]


def test_short_side_mirror():
    z = [0.0, 2.5, 3.0, 4.5, 3.5, 2.5, 1.0, 2.5]
    assert _run(z, 0.01) == [0.0, -1.0, -1.0, 0.0, 0.0, 0.0, 0.0, -1.0]


def test_normal_round_trip_is_unchanged():
    z = [0.0, 1.0, 2.5, 2.2, 1.0, -0.1, 0.0]
    assert _run(z, 0.01) == [0.0, 0.0, -1.0, -1.0, -1.0, 0.0, 0.0]


def test_adf_break_exit_then_no_flip_flop():
    # Hold, the pair breaks (p > thr) -> exit; the next bars keep |z| > entry
    # with p still broken: stay flat (previously entered again every other bar).
    z = [0.0, -2.5, -2.5, -2.5, -2.5]
    p = [0.01, 0.01, 0.5, 0.5, 0.5]
    assert _run(z, p) == [0.0, 1.0, 0.0, 0.0, 0.0]


def test_nan_bar_closes_the_position():
    # -1.0 would have been "still holding"; after the gap it must re-enter past 2.0.
    z = [0.0, -2.5, np.nan, -1.0, -2.5]
    assert _run(z, 0.01) == [0.0, 1.0, 0.0, 0.0, 1.0]
