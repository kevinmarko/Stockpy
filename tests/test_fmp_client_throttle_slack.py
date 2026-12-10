"""
tests/test_fmp_client_throttle_slack.py
=======================================
The FMP throttle under late timer wakes
(docs/known_issues/fmp_throttle_late_wake_drift_2026_12.md).

A sleep never wakes on time: macOS coalesces timers, so a 0.25 s sleep woke
5-10 ms late in a shell, ~66-130 ms late in the daemon's launchd tier and
~190 ms late at Background QoS (measured on the operator's Mac, 2026-12-10).
Both throttle layers used to stamp the WAKE time, so every period became
interval + lateness and the daemon's quote pass ran at 0.32-0.38 s per request
against a 0.25 s interval. ``_fmp_throttle`` now sleeps once (in the
cross-process layer) and both layers stamp the scheduled slot, crediting at
most half an interval of lateness.

The harness drives the real ``_fmp_throttle`` (real state file, real flock) on
a fake clock whose every sleep wakes ``slack`` seconds late, then checks the
pace and the hard bounds the credit cap promises:

- every gap >= interval - credit (125 ms at 0.25 s);
- any n+1 consecutive issuances span >= n*interval - credit, hence at most 5
  in any 1 s and 241 in any 60 s (FMP Starter allows 300/min).

``_old_throttle`` is a frozen copy of the pre-fix two-layer stamping, kept so
the tests show the bug the fix removes rather than only asserting the new
numbers.
"""
from __future__ import annotations

import random
from typing import Callable, List

import pytest

import data.cross_process_throttle as cross_process_throttle
import data.fmp_client as fmp_client
from data.fmp_client import _fmp_throttle, reset_fmp_rate_limiter

INTERVAL = 0.25
CREDIT = INTERVAL * fmp_client._FMP_SLOT_CREDIT_FRACTION
WORK = 0.040  # the HTTP round trip measured on the Mac (p50 ~40 ms)


class SlackClock:
    """``time`` stand-in: ``sleep(d)`` records ``d`` and wakes ``slack()`` late."""

    def __init__(self, slack: Callable[[], float]) -> None:
        self.now = 1000.0
        self.sleeps: List[float] = []
        self._slack = slack

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds + self._slack()


@pytest.fixture
def fmp_state(monkeypatch, tmp_path):
    monkeypatch.setattr(fmp_client, "_fmp_throttle_state_path_override", tmp_path / "fmp.state")
    reset_fmp_rate_limiter()
    yield
    reset_fmp_rate_limiter()


def _install(monkeypatch, clock: SlackClock) -> None:
    monkeypatch.setattr("data.fmp_client.time", clock)
    monkeypatch.setattr("data.cross_process_throttle.time", clock)


def _old_throttle(clock: SlackClock, state: dict) -> None:
    """The pre-2026-12-10 ``_fmp_throttle`` + ``wait_turn`` stamping, on the
    same clock: each layer sleeps its remaining gap, then stamps the wake."""
    for key in ("in_process", "file"):
        elapsed = clock.monotonic() - state[key]
        if elapsed < INTERVAL:
            clock.sleep(INTERVAL - elapsed)
        state[key] = clock.monotonic()


def _issue(clock: SlackClock, n: int, throttle: Callable[[], None],
           work: Callable[[], float] = lambda: WORK) -> List[float]:
    issued: List[float] = []
    for _ in range(n):
        throttle()
        issued.append(clock.now)
        clock.now += work()
    return issued


def _gaps(issued: List[float]) -> List[float]:
    return [b - a for a, b in zip(issued, issued[1:])]


def _max_in_window(issued: List[float], window: float) -> int:
    """Most issuances whose first and last lie within ``window`` seconds."""
    best, lo = 0, 0
    for hi, t in enumerate(issued):
        while t - issued[lo] > window + 1e-9:
            lo += 1
        best = max(best, hi - lo + 1)
    return best


def _assert_hard_bounds(issued: List[float]) -> None:
    assert min(_gaps(issued)) >= INTERVAL - CREDIT - 1e-6
    assert _max_in_window(issued, 1.0) <= 5
    assert _max_in_window(issued, 60.0) <= 241


SLACK_MODELS = {
    "shell_0_10ms": (0.000, 0.010),
    "daemon_60_130ms": (0.060, 0.130),
    "background_140_200ms": (0.140, 0.200),
}


@pytest.mark.parametrize("model", list(SLACK_MODELS))
def test_old_stamping_adds_every_wakes_lateness_to_the_pace(model):
    """The bug, reproduced: the mean gap is the interval plus the mean
    lateness, so the lost time is never made up."""
    lo, hi = SLACK_MODELS[model]
    rng = random.Random(7)
    clock = SlackClock(lambda: rng.uniform(lo, hi))
    state = {"in_process": 0.0, "file": 0.0}
    issued = _issue(clock, 3000, lambda: _old_throttle(clock, state))
    mean_gap = sum(_gaps(issued)) / (len(issued) - 1)
    assert mean_gap == pytest.approx(INTERVAL + (lo + hi) / 2, abs=0.003)


@pytest.mark.parametrize("model", list(SLACK_MODELS))
def test_slot_stamping_keeps_the_pace_and_every_bound(monkeypatch, fmp_state, model):
    lo, hi = SLACK_MODELS[model]
    rng = random.Random(7)
    clock = SlackClock(lambda: rng.uniform(lo, hi))
    _install(monkeypatch, clock)
    n = 3000
    issued = _issue(clock, n, lambda: _fmp_throttle(INTERVAL))

    # One sleep per request: the first goes out at once, every later one waits
    # once (in the cross-process layer), never twice.
    assert len(clock.sleeps) == n - 1
    # Mean gap: the interval, plus only the lateness beyond the credit.
    excess = _expected_excess_over_credit(lo, hi)
    mean_gap = sum(_gaps(issued)) / (n - 1)
    assert mean_gap == pytest.approx(INTERVAL + excess, abs=0.002)
    _assert_hard_bounds(issued)


def _expected_excess_over_credit(lo: float, hi: float) -> float:
    """E[max(0, slack - CREDIT)] for slack ~ Uniform(lo, hi)."""
    if hi <= CREDIT:
        return 0.0
    a = max(lo, CREDIT)
    return ((hi - CREDIT) ** 2 - (a - CREDIT) ** 2) / (2 * (hi - lo))


def test_the_daemons_lateness_is_almost_all_recovered(monkeypatch, fmp_state):
    """The case the fix is for: at the daemon's measured 66-130 ms lateness
    the pace is within a few ms of the 0.25 s interval (0.344 s before)."""
    rng = random.Random(11)
    clock = SlackClock(lambda: rng.uniform(0.066, 0.130))
    _install(monkeypatch, clock)
    issued = _issue(clock, 2000, lambda: _fmp_throttle(INTERVAL))
    assert sum(_gaps(issued)) / (len(issued) - 1) < INTERVAL + 0.003


def test_bounds_hold_through_random_long_stalls(monkeypatch, fmp_state):
    """A request that takes 2 s (a stalled worker, a slow response) must not
    let the next ones bunch up past the bounds: the credit is capped, and a
    request issued after a stall is stamped at its own wake."""
    rng = random.Random(3)
    clock = SlackClock(lambda: rng.uniform(0.0, 0.2))
    _install(monkeypatch, clock)
    issued = _issue(clock, 3000, lambda: _fmp_throttle(INTERVAL),
                    work=lambda: 2.0 if rng.random() < 0.05 else WORK)
    _assert_hard_bounds(issued)


def test_no_second_sleep_when_the_file_layer_fails_after_sleeping(monkeypatch, fmp_state):
    """``wait_turn`` returning False after it already slept (e.g. the stamp
    write failed) must not make the in-process layer sleep the slot again."""
    clock = SlackClock(lambda: 0.0)
    _install(monkeypatch, clock)

    def slept_then_failed(_path, _interval, *, min_wait=0.0, max_credit=0.0):
        if min_wait > 0:
            clock.sleep(min_wait)
        return False

    monkeypatch.setattr("data.cross_process_throttle.wait_turn", slept_then_failed)
    _issue(clock, 3, lambda: _fmp_throttle(INTERVAL))
    assert clock.sleeps == [pytest.approx(INTERVAL - WORK)] * 2


def test_in_process_spacing_holds_when_the_file_layer_applies_none(monkeypatch, fmp_state):
    clock = SlackClock(lambda: 0.0)
    _install(monkeypatch, clock)
    monkeypatch.setattr("data.cross_process_throttle.wait_turn", lambda *a, **k: False)
    issued = _issue(clock, 3, lambda: _fmp_throttle(INTERVAL))
    assert clock.sleeps == [pytest.approx(INTERVAL - WORK)] * 2
    assert _gaps(issued) == [pytest.approx(INTERVAL)] * 2


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
def test_a_non_finite_interval_spaces_by_the_bounded_fallback_never_sleep_inf(
    monkeypatch, fmp_state, bad
):
    """NaN/inf: no in-process wait (never ``time.sleep(inf)``, which used to be
    reachable for inf) and the cross-process layer's 5 s fallback spacing."""
    clock = SlackClock(lambda: 0.0)
    _install(monkeypatch, clock)
    monkeypatch.setattr("data.cross_process_throttle._nonfinite_warned", True)
    _fmp_throttle(bad)
    _fmp_throttle(bad)
    assert clock.sleeps == [
        pytest.approx(cross_process_throttle._NONFINITE_INTERVAL_FALLBACK_SECONDS)
    ]
