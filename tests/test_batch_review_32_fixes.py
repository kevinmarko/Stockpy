"""Batch review 32 fixes (docs/known_issues/batch_review_32_fixes_2026_12.md).

Each test fails on the code before the fix, except where noted.
"""
from __future__ import annotations

import json
import logging
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

import data.robinhood_portfolio as rp
import watch_engine as we
from data.robinhood_portfolio import AccountSnapshot, _write_cache, fetch_account_snapshot

REPO = Path(__file__).resolve().parents[1]


def _snap(age_hours: float) -> AccountSnapshot:
    return AccountSnapshot(positions={}, buying_power=1.0, total_equity=1.0, total_dividends=0.0,
                           fetched_at=datetime.now(timezone.utc) - timedelta(hours=age_hours))


# ---------------------------------------------------------------------------
# #1742: unattended Robinhood logins
# ---------------------------------------------------------------------------

class TestScheduledLoginCountsAsTheDaysAttempt:
    MON_0914 = datetime(2026, 12, 21, 14, 14, tzinfo=timezone.utc)  # 09:14 ET, trading day
    TUE_0914 = datetime(2026, 12, 22, 14, 14, tzinfo=timezone.utc)

    @pytest.fixture(autouse=True)
    def _env(self, monkeypatch, tmp_path):
        from unittest.mock import MagicMock

        store = MagicMock()
        store.latest_account_snapshot.return_value = None
        monkeypatch.setattr("data.historical_store.HistoricalStore", lambda **kw: store)
        monkeypatch.setattr("settings.settings.ROBINHOOD_AUTO_REFRESH_ENABLED", True)
        monkeypatch.setattr("settings.settings.ROBINHOOD_SCHEDULED_LOGIN_ENABLED", True)
        monkeypatch.setattr("settings.settings.ROBINHOOD_SCHEDULED_LOGIN_TIME_ET", "08:40")
        monkeypatch.setattr(rp, "_auto_refresh_state_path", lambda: tmp_path / "auto.json")
        self.sched = tmp_path / "sched.json"
        monkeypatch.setattr(rp, "_scheduled_login_state_path", lambda: self.sched)
        monkeypatch.setattr(rp, "_CACHE_PATH", tmp_path / "account_snapshot.json")
        _write_cache(_snap(67.0))
        self.live = []
        self.exc = RuntimeError("Robinhood login did not receive approval within 180s.")

        def fake_live():
            self.live.append(1)
            raise self.exc

        monkeypatch.setattr(rp, "_fetch_live_snapshot", fake_live)
        self.mp = monkeypatch

    def _at(self, when):
        self.mp.setattr(rp, "_now_utc", lambda: when)
        return fetch_account_snapshot(max_age_hours=20.0)

    @pytest.mark.parametrize("outcome", ["timeout", "failed", "cancelled"])
    def test_an_unanswered_scheduled_login_holds_the_rest_of_the_day(self, outcome):
        # br001: before, the 09:14 cycle sent a second prompt and blocked 180 s.
        self.sched.write_text(json.dumps({"last_attempted_et_date": "2026-12-21", "last_outcome": outcome}))
        self._at(self.MON_0914)
        assert self.live == []
        ok, why = rp._auto_refresh_login_allowed(self.MON_0914)
        assert not ok and "scheduled login prompt" in why

    @pytest.mark.parametrize("outcome", ["succeeded", "skipped_fresh", "started", "claimed"])
    def test_other_outcomes_do_not_hold(self, outcome):
        self.sched.write_text(json.dumps({"last_attempted_et_date": "2026-12-21", "last_outcome": outcome}))
        self._at(self.MON_0914)
        assert self.live == [1]

    def test_yesterdays_unanswered_prompt_does_not_hold_today(self):
        self.sched.write_text(json.dumps({"last_attempted_et_date": "2026-12-21", "last_outcome": "timeout"}))
        self._at(self.TUE_0914)
        assert self.live == [1]

    def test_unreadable_scheduled_state_reads_as_nothing_recorded(self):
        self.sched.write_text("{not json")
        self._at(self.MON_0914)
        assert self.live == [1]

    def test_a_login_already_in_progress_does_not_use_up_the_day(self):
        # br004: RobinhoodLoginInProgress sent no prompt of ours.
        from data.robinhood_login import RobinhoodLoginInProgress

        try:
            self.exc = RobinhoodLoginInProgress("a connect-mode login is running")
        except TypeError:  # constructor signature differs: build without __init__
            self.exc = RobinhoodLoginInProgress.__new__(RobinhoodLoginInProgress)
        self._at(self.MON_0914)
        assert self.live == [1]
        ok, _ = rp._auto_refresh_login_allowed(self.MON_0914)
        assert ok  # nothing recorded, the next cycle may try

    def test_a_real_unanswered_attempt_still_uses_up_the_day(self):
        self._at(self.MON_0914)
        ok, _ = rp._auto_refresh_login_allowed(self.MON_0914)
        assert self.live == [1] and not ok


def test_the_served_snapshot_age_is_logged(monkeypatch, tmp_path, caplog):
    # br003: the held path served a 67 h snapshot and said nothing about its age.
    from unittest.mock import MagicMock

    store = MagicMock()
    store.latest_account_snapshot.return_value = _snap(67.0)
    monkeypatch.setattr("data.historical_store.HistoricalStore", lambda **kw: store)
    monkeypatch.setattr("settings.settings.ROBINHOOD_AUTO_REFRESH_ENABLED", False)
    monkeypatch.setattr(rp, "_CACHE_PATH", tmp_path / "none.json")
    with caplog.at_level(logging.INFO, logger=rp.logger.name):
        fetch_account_snapshot(max_age_hours=20.0)
    warned = [r for r in caplog.records if r.levelno == logging.WARNING and "h old" in r.getMessage()]
    assert warned and "67." in warned[0].getMessage()


# ---------------------------------------------------------------------------
# #1738: nightly wrapper and the Testing health strip
# ---------------------------------------------------------------------------

def test_an_unfinished_night_reads_as_failed_in_the_health_strip(tmp_path):
    # br007: the next run records the dead run as exit=unfinished; before, the
    # strip kept showing the previous night's result.
    from pilots import testing_health as th

    log_dir = tmp_path / "logs" / "nightly_ci"
    log_dir.mkdir(parents=True)
    log = log_dir / "nightly_ci_20261221_203000.log"
    log.write_text("nightly local CI: start\nnightly local CI: end (found ...) exit=unfinished (...)\n")
    (log_dir / "last_status").write_text(f"20261221_203000 exit=unfinished log={log}\n")
    block, source = th.nightly_ci(tmp_path)
    assert source["available"] if isinstance(source, dict) and "available" in source else True
    assert block["state"] == "bad" and block["result"] == "failed"
    assert "unfinished" in (block["reason"] or "")


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="needs /bin/bash")
def test_the_wrapper_records_the_dead_run_as_unfinished(tmp_path):
    import shutil

    checkout = tmp_path / "checkout"
    (checkout / "scripts").mkdir(parents=True)
    shutil.copy2(REPO / "scripts" / "nightly_local_ci.sh", checkout / "scripts" / "nightly_local_ci.sh")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "make").write_text("#!/bin/bash\nsleep 0\nexit 0\n")
    (bin_dir / "make").chmod(0o755)
    log_dir = tmp_path / "data_root" / "logs" / "nightly_ci"
    log_dir.mkdir(parents=True)
    old_log = log_dir / "nightly_ci_20261219_203000.log"
    old_log.write_text("nightly local CI: start\n")
    (log_dir / "running").write_text(f"20261219_203000 pid=999999 log={old_log}\n")
    # Stop the run right after the stale-marker check: make "fails" to start so we
    # can read last_status before this run's own result replaces it.
    script = (checkout / "scripts" / "nightly_local_ci.sh").read_text()
    marker_write = 'echo "$STAMP pid=$$ log=$LOG" >"$RUNNING"'
    assert marker_write in script
    (checkout / "scripts" / "nightly_local_ci.sh").write_text(
        script.replace(marker_write, 'cp "$LOG_DIR/last_status" "$LOG_DIR/after_check"; ' + marker_write))
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path / "home"),
           "LOCAL_DATA_ROOT": str(tmp_path / "data_root"), "NIGHTLY_REGEN_SETTINGS_ARTIFACTS": "0",
           "NIGHTLY_CI_NOTIFY": "0"}
    proc = subprocess.run(["/bin/bash", str(checkout / "scripts" / "nightly_local_ci.sh")],
                          env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert (log_dir / "after_check").read_text().strip() == \
        f"20261219_203000 exit=unfinished log={old_log}"
    assert "exit=0" in (log_dir / "last_status").read_text()  # this run's own result replaced it


def test_the_wrapper_ignores_stop_signals_while_recording_its_result():
    # br009: a signal between "write last_status" and "remove the marker" used to
    # rewrite a finished run as killed. The ignore must come before the result.
    script = (REPO / "scripts" / "nightly_local_ci.sh").read_text()
    ignore = script.index("trap '' TERM INT HUP")
    first_result_write = script.index('exit=deferred log=$LOG" >"$LOG_DIR/last_status"')
    restore = script.rindex("trap - TERM INT HUP")
    marker_rm = script.rindex('rm -f "$RUNNING"; fi')
    assert ignore < first_result_write < marker_rm < restore


# ---------------------------------------------------------------------------
# #1741: one window rule
# ---------------------------------------------------------------------------

def test_no_served_window_is_hard_coded_any_more():
    # br014 / br016: the advisory HMM's SPY read and the parity script.
    adv = (REPO / "pipeline" / "advisory_inputs.py").read_text()
    assert 'get_bars("SPY", lookback_days=504' not in adv
    assert "max(450, int(settings.BARS_BACKFILL_DAYS))" not in (REPO / "scripts" / "scoring_parity_diff.py").read_text()


# ---------------------------------------------------------------------------
# #1743: the alert digest
# ---------------------------------------------------------------------------

def _alert(sym, prev="HOLD", curr="BUY", priority="default"):
    return we.WatchAlert(sym, "action_change", priority, sym, sym, f"{prev} → {curr}")


def test_a_high_priority_group_comes_first_and_survives_truncation():
    # br017: groups were ordered by size only, so a lone high-priority alert
    # could sit last and be cut by the 3,000-character cap.
    # 400 groups of 3 symbols each (bigger than the lone urgent one), enough to
    # pass the 3,000-character cap.
    alerts = [_alert(f"S{i:04d}{k}", f"P{i}", f"Q{i}") for i in range(400) for k in range(3)]
    alerts.append(_alert("HELD", "HOLD", "SELL", priority="urgent"))
    d = we.digest_watch_alerts(alerts, threshold=5)[0]
    assert d.message.endswith("(truncated: see the dashboard)")
    assert d.message.splitlines()[1].startswith("HOLD → SELL (1): HELD")
    assert d.priority == "urgent"


def test_group_counts_are_distinct_symbols():
    # br018: a symbol firing through two rules was counted twice.
    alerts = [_alert(s) for s in "ABCDEF"] + [_alert("A")]
    d = we.digest_watch_alerts(alerts, threshold=5)[0]
    assert "HOLD → BUY (6): A, B, C, D, E, F" in d.message


# ---------------------------------------------------------------------------
# #1715 / #1749: the wave-2 lottery block
# ---------------------------------------------------------------------------

def _book(name, returns):
    from validation import lab_books as lb

    z = returns * 0
    return lb.BookResult(name, returns, returns, z, z + 1.0, z)


def _wave2_books(start_late=0):
    from validation import lab_lottery as ll

    idx = pd.bdate_range("2020-01-01", periods=400)
    rng = np.random.default_rng(0)
    control = _book("ew", pd.Series(rng.normal(0, 0.01, len(idx)), index=idx))
    books = {}
    for k, s in enumerate(ll.draw_wave2_strategies()):
        r = pd.Series(rng.normal(0, 0.01, len(idx)), index=idx)
        if k < start_late:
            r.iloc[:100] = np.nan  # still warming up when the window opens
        books[s.id] = _book(s.id, r)
    return books, control, idx


def test_the_block_records_draws_that_start_after_the_window():
    # br020: a measurement only; the verdict is unchanged.
    import scripts.lab_backtest as lbt

    books, control, idx = _wave2_books(start_late=7)
    block = lbt.wave2_lottery_block(0.05, books, control, idx[10])
    dw = block["draw_window"]
    assert dw["n_draws_start_late"] == 7
    assert dw["window_first_day"] == str(idx[10].date())
    assert dw["latest_draw_start"] == str(idx[100].date())
    assert block["status"] == "measured"


def test_no_comparison_start_makes_the_guard_unavailable():
    # br021: with t0 None the draws and the group were measured over whole histories.
    import scripts.lab_backtest as lbt

    books, control, _ = _wave2_books()
    block = lbt.wave2_lottery_block(0.05, books, control, None)
    assert block["status"] == "unavailable" and block["measurable"] is False and block["passes"] is False
    assert "no comparison start" in block["reason"]
