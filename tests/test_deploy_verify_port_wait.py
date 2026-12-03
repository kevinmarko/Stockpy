"""deploy_verify.py restart: wait for every API port before reporting."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / ".claude/skills/deploy-and-verify/scripts/deploy_verify.py"


@pytest.fixture(scope="module")
def dv():
    spec = importlib.util.spec_from_file_location("deploy_verify_under_test", _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.slept = 0.0

    def clock(self):
        return self.now

    def sleep(self, s):
        self.slept += s
        self.now += s


def _run(dv, probes, ages, wait_s=60, poll_s=2, max_age=100):
    """probes: list of owner dicts, one per probe call (last one repeats)."""
    clk = FakeClock()
    calls = {"n": 0}

    def probe():
        i = min(calls["n"], len(probes) - 1)
        calls["n"] += 1
        return probes[i]

    rc = dv._check_fresh_listeners(max_age, probe=probe, age_of=lambda p: ages[p], clock=clk.clock,
                                   sleep=clk.sleep, wait_s=wait_s, poll_s=poll_s)
    return rc, clk, calls["n"]


ALL = {"8601": "1", "8602": "2", "8603": "3", "8604": "4"}
AGES = {"1": 20, "2": 18, "3": 15, "4": 15, "9": 99999}


def test_all_present_no_wait(dv, capsys):
    rc, clk, n = _run(dv, [ALL], AGES)
    assert rc == 0 and clk.slept == 0 and n == 1
    assert "no listener" not in capsys.readouterr().out.lower()


def test_port_appears_after_polls(dv, capsys):
    partial = {k: v for k, v in ALL.items() if k != "8602"}
    rc, clk, n = _run(dv, [partial, partial, partial, ALL], AGES)
    out = capsys.readouterr().out
    assert rc == 0 and n == 4 and clk.slept == 6
    assert "port 8602: pid 2" in out
    assert "no listener" not in out.lower()


def test_never_appears_bounded_and_loud(dv, capsys):
    partial = {k: v for k, v in ALL.items() if k not in ("8602", "8604")}
    rc, clk, _ = _run(dv, [partial], AGES, wait_s=60, poll_s=7)
    out = capsys.readouterr().out
    assert clk.slept <= 60 and clk.now <= 60
    assert rc == 0  # exit code unchanged: a missing listener was never a failure
    assert "!!! port 8602: NO LISTENER after 60s" in out
    assert "!!! port 8604: NO LISTENER" in out


def test_old_process_still_flagged_and_not_waited_out(dv, capsys):
    owners = dict(ALL, **{"8603": "9"})
    rc, clk, n = _run(dv, [owners], AGES)
    assert rc == 1 and clk.slept == 0 and n == 1
    assert "STALE listener(s) on 8603" in capsys.readouterr().out


def test_age_limit_grows_with_wait(dv):
    partial = {k: v for k, v in ALL.items() if k != "8602"}
    ages = dict(AGES, **{"2": 115})  # bound to late, still fresh after a 20 s wait
    rc, clk, _ = _run(dv, [partial] * 10 + [ALL], ages, max_age=100)
    assert clk.slept == 20 and rc == 0


def test_restart_budget_fits_mac_cap(dv):
    assert dv.IDLE_WAIT_S + dv.UP_WAIT_S + dv.LISTENER_WAIT_S + 60 <= 600
