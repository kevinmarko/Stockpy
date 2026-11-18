"""Tests for the 2026-11-18 review fixes to execution/agentic_preflight.py.

Plan: .claude/agentic_agent_review_2026_11_18_fixes_implementation_plan.md.

1. SOFT_HALT vetoes every BUY (``soft_halt_active`` → SOFT_HALT_ACTIVE), never a
   SELL; ``main()`` reads the sentinel and fails closed when it can't.
2. A placed / approvals ledger that exists but can't be read blocks the run
   (``ledger_readable=False`` → LEDGER_UNREADABLE); one bad byte loses one line.
3. ``write_preflight`` writes through a unique temp file.
4. The day P&L runs its per-position pass once; every output is unchanged.

Fully offline.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta, timezone

import pytest

from execution import agentic_preflight as ap
from execution import receipts_store as rs
from tests.test_agentic_preflight import (
    NO_OPEN_ORDERS, _cli_args, _iso, cli_env, intent, only, portfolio, positions, queue, quotes_at, run,
)

_ = cli_env  # re-exported fixture


# ---------------------------------------------------------------------------
# 1. SOFT_HALT
# ---------------------------------------------------------------------------

class TestSoftHaltPure:
    def test_reason_code_is_stable(self):
        assert ap.SOFT_HALT_ACTIVE == "soft_halt_active"

    def test_soft_halt_vetoes_buy(self):
        v = only(run(queue(intent("AAPL")), soft_halt_active=True))
        assert not v.passed and not v.placeable
        assert ap.SOFT_HALT_ACTIVE in v.reasons

    def test_soft_halt_leaves_sell_alone(self):
        acct = ap.AccountState.from_mcp(portfolio(), positions(("AAPL", 2, 2)))
        v = only(run(queue(intent("AAPL", side="sell", qty=2, notional=None)), acct=acct,
                     soft_halt_active=True))
        assert v.passed and ap.SOFT_HALT_ACTIVE not in v.reasons

    def test_soft_halt_is_per_intent_not_a_run_blocker(self):
        acct = ap.AccountState.from_mcp(portfolio(), positions(("MSFT", 1, 1)))
        r = run(queue(intent("AAPL"), intent("MSFT", side="sell", qty=1, notional=None)),
                acct=acct, soft_halt_active=True)
        by = {v.symbol: v for v in r.verdicts}
        assert r.run_blockers == []
        assert by["AAPL"].reasons == [ap.SOFT_HALT_ACTIVE]
        assert by["MSFT"].passed

    def test_default_is_off_and_recorded(self):
        r = run(queue(intent("AAPL")))
        assert only(r).passed and r.limits["soft_halt_active"] is False
        assert run(queue(intent("AAPL")), soft_halt_active=True).limits["soft_halt_active"] is True


class TestSoftHaltCli:
    def _args(self, tmp_path, *intents):
        now = datetime.now(timezone.utc)
        (tmp_path / "execution_queue.json").write_text(json.dumps(queue(
            *intents, generated=now - timedelta(minutes=2),
            sectors={"F": "Consumer Cyclical", "MSFT": "Technology"})))
        files = {"portfolio": portfolio(total="1000", bp="1000"), "positions": positions(("MSFT", 1, 1)),
                 "quotes": quotes_at(_iso(now - timedelta(minutes=1)), F=12.34, MSFT=50.0),
                 "approvals": {"data": {"approvals": []}}, "open-orders": NO_OPEN_ORDERS}
        return _cli_args(tmp_path, files)

    def _intents(self):
        return (intent("F", notional=100, ctx={"decision_price": 12.34}),
                intent("MSFT", side="sell", qty=1, notional=None))

    def test_main_passes_soft_halt_sentinel(self, cli_env, capsys):
        (cli_env / "SOFT_HALT").write_text("operator: risk-off afternoon")
        assert ap.main(self._args(cli_env, *self._intents())) == 0
        out = json.loads(capsys.readouterr().out)
        by = {v["symbol"]: v for v in out["verdicts"]}
        assert ap.SOFT_HALT_ACTIVE in by["F"]["reasons"] and not by["F"]["passed"]
        assert by["MSFT"]["passed"] and ap.SOFT_HALT_ACTIVE not in by["MSFT"]["reasons"]
        assert out["limits"]["soft_halt_active"] is True and out["run_blockers"] == []

    def test_main_without_sentinel_passes_buy(self, cli_env, capsys):
        assert ap.main(self._args(cli_env, *self._intents())) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["n_passed"] == 2 and out["limits"]["soft_halt_active"] is False

    def test_unreadable_sentinel_fails_closed(self, cli_env, capsys, monkeypatch, caplog):
        import execution.kill_switch as ks

        def boom(self):
            raise PermissionError("sentinel stat denied")
        monkeypatch.setattr(ks.GlobalKillSwitch, "is_soft_halt_active", boom)
        assert ap._soft_halt_now() is True
        assert "SOFT_HALT sentinel unreadable" in caplog.text
        assert ap.main(self._args(cli_env, *self._intents())) == 0
        out = json.loads(capsys.readouterr().out)
        by = {v["symbol"]: v for v in out["verdicts"]}
        assert ap.SOFT_HALT_ACTIVE in by["F"]["reasons"] and by["MSFT"]["passed"]


# ---------------------------------------------------------------------------
# 2. Unreadable ledgers block the run
# ---------------------------------------------------------------------------

class TestLedgerUnreadablePure:
    def test_reason_code_is_stable(self):
        assert ap.LEDGER_UNREADABLE == "ledger_unreadable"

    def test_blocks_every_intent(self):
        acct = ap.AccountState.from_mcp(portfolio(), positions(("MSFT", 1, 1)))
        r = run(queue(intent("AAPL"), intent("MSFT", side="sell", qty=1, notional=None)),
                acct=acct, ledger_readable=False)
        assert ap.LEDGER_UNREADABLE in r.run_blockers
        assert r.n_passed == 0 and not any(v.placeable for v in r.verdicts)
        assert r.limits["ledger_readable"] is False

    def test_default_readable(self):
        r = run(queue(intent("AAPL")))
        assert r.run_blockers == [] and r.limits["ledger_readable"] is True


class TestLedgerUnreadableCli:
    def _args(self, tmp_path):
        now = datetime.now(timezone.utc)
        (tmp_path / "execution_queue.json").write_text(json.dumps(queue(
            intent("F", notional=100, ctx={"decision_price": 12.34}),
            generated=now - timedelta(minutes=2), sectors={"F": "Consumer Cyclical"})))
        files = {"portfolio": portfolio(total="1000", bp="1000"), "positions": positions(),
                 "quotes": quotes_at(_iso(now - timedelta(minutes=1)), F=12.34),
                 "approvals": {"data": {"approvals": []}}, "open-orders": NO_OPEN_ORDERS}
        return _cli_args(tmp_path, files)

    @pytest.mark.parametrize("ledger", [rs.PLACED_FILENAME, rs.APPROVALS_FILENAME])
    def test_unreadable_ledger_blocks_run(self, cli_env, capsys, caplog, ledger):
        (cli_env / ledger).mkdir()      # exists, can't be read as a file (works as root too)
        assert ap.main(self._args(cli_env)) == 0
        out = json.loads(capsys.readouterr().out)
        assert ap.LEDGER_UNREADABLE in out["run_blockers"]
        assert out["n_passed"] == 0 and out["limits"]["ledger_readable"] is False
        assert "ledger unreadable" in caplog.text

    def test_absent_ledgers_do_not_block(self, cli_env, capsys):
        assert ap.main(self._args(cli_env)) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["run_blockers"] == [] and out["n_passed"] == 1
        assert out["limits"]["ledger_readable"] is True

    def test_one_bad_byte_keeps_the_same_day_dedup(self, cli_env, capsys):
        """The verified bug: one non-UTF-8 byte made the whole placed ledger read
        as empty, so a BUY already submitted today passed again."""
        assert rs.append_placed({"symbol": "F", "side": "buy", "qty": 8, "target_notional": 100.0,
                                 "client_order_id": "c-f", "ts": datetime.now(timezone.utc).isoformat()},
                                output_dir=cli_env)
        with open(cli_env / rs.PLACED_FILENAME, "ab") as fh:
            fh.write(b'{"symbol": "ZZ\xff\xfe"}\n')
        assert ap.main(self._args(cli_env)) == 0
        out = json.loads(capsys.readouterr().out)
        (v,) = out["verdicts"]
        assert out["run_blockers"] == []
        assert ap.ALREADY_SUBMITTED_TODAY in v["reasons"] and not v["passed"]


# ---------------------------------------------------------------------------
# 3. write_preflight: unique temp file
# ---------------------------------------------------------------------------

class TestWritePreflight:
    def _report(self):
        return run(queue(intent("AAPL")))

    def _strays(self, folder):
        return [p.name for p in folder.iterdir() if p.name != ap.PREFLIGHT_FILENAME]

    def test_output_bytes_and_no_stray_tmp(self, tmp_path):
        report = self._report()
        path = ap.write_preflight(report, output_dir=tmp_path)
        assert path == tmp_path / "agentic" / ap.run_id_for(report) / ap.PREFLIGHT_FILENAME
        assert path.read_text(encoding="utf-8") == json.dumps(report.to_dict(), indent=2, sort_keys=True)
        assert self._strays(path.parent) == []
        assert (os.stat(path).st_mode & 0o777) == 0o644

    def test_concurrent_writers_do_not_collide(self, tmp_path):
        report = self._report()
        errors = []

        def write():
            try:
                for _ in range(25):
                    ap.write_preflight(report, run_id="same-run", output_dir=tmp_path)
            except BaseException as exc:  # noqa: BLE001 -- collected for the assertion
                errors.append(exc)

        threads = [threading.Thread(target=write) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == []
        folder = tmp_path / "agentic" / "same-run"
        assert json.loads((folder / ap.PREFLIGHT_FILENAME).read_text())["mode"] == "live"
        assert self._strays(folder) == []

    def test_failed_replace_removes_temp_and_raises(self, tmp_path, monkeypatch):
        def fail(src, dst):
            raise OSError("disk full")
        monkeypatch.setattr(ap.os, "replace", fail)
        with pytest.raises(OSError, match="disk full"):
            ap.write_preflight(self._report(), run_id="r", output_dir=tmp_path)
        assert list((tmp_path / "agentic" / "r").iterdir()) == []


# ---------------------------------------------------------------------------
# 4. Day P&L: one pass, identical outputs
# ---------------------------------------------------------------------------

def _old_daily_pnl(account, quotes):
    """The pre-refactor ``daily_pnl`` + ``intraday_known`` logic, verbatim."""
    prev, total = account.previous_close_value, account.total_value
    if prev is not None and total is not None and prev >= ap._DEGENERATE:
        pct, src = (total - prev) / prev * 100.0, ap.DAILY_PNL_FROM_PORTFOLIO
    else:
        est = ap._positions_day_pnl(account, quotes)[0]
        pct, src = (est, ap.DAILY_PNL_FROM_POSITIONS) if est is not None else (None, None)
    known = ap._positions_day_pnl(account, quotes)[1] if src == ap.DAILY_PNL_FROM_POSITIONS else None
    return pct, src, known


Q = ap.Quote
H = ap.Holding
_QUOTES = {"AAPL": Q(99.0, 101.0, 100.0, "2026-11-03T14:59:00Z", previous_close=95.0),
           "MSFT": Q(49.0, 51.0, 50.0, "2026-11-03T14:59:00Z", previous_close=52.0),
           "NOCLOSE": Q(9.0, 11.0, 10.0, "2026-11-03T14:59:00Z", previous_close=None)}

ACCOUNTS = {
    "portfolio_basis": ap.AccountState(1010.0, 500.0, 500.0, {"AAPL": H(5, 5, 90.0)},
                                       previous_close_value=1000.0,
                                       previous_close_field="equity_previous_close"),
    "degenerate_prev_close": ap.AccountState(1000.0, 500.0, 500.0, {"AAPL": H(5, 5, 90.0)},
                                             previous_close_value=0.0),
    "positions_intraday_known": ap.AccountState(
        1000.0, 400.0, 600.0, {"AAPL": H(4, 4, 90.0, intraday_qty=1, intraday_avg_cost=98.0),
                               "MSFT": H(2, 2, 60.0, intraday_qty=0)}),
    "positions_intraday_unknown": ap.AccountState(
        1000.0, 400.0, 600.0, {"AAPL": H(4, 4, 90.0), "MSFT": H(2, 2, 60.0, intraday_qty=0)}),
    "nothing_held": ap.AccountState(1000.0, 0.0, 1000.0, {}),
    "positions_unreadable": ap.AccountState(1000.0, None, 1000.0, None),
    "missing_quote": ap.AccountState(1000.0, 100.0, 900.0, {"TSLA": H(1, 1, 100.0)}),
    "missing_prev_close": ap.AccountState(1000.0, 100.0, 900.0, {"NOCLOSE": H(3, 3, 8.0)}),
    "impossible_intraday": ap.AccountState(1000.0, 100.0, 900.0, {"AAPL": H(1, 1, 90.0, intraday_qty=5)}),
    "no_total": ap.AccountState(None, 100.0, 900.0, {"AAPL": H(1, 1, 90.0)}),
}


class TestDailyPnlSinglePass:
    @pytest.mark.parametrize("name", sorted(ACCOUNTS))
    def test_public_outputs_unchanged(self, name):
        acct = ACCOUNTS[name]
        pct, src, known = _old_daily_pnl(acct, _QUOTES)
        assert ap.daily_pnl(acct, _QUOTES) == (pct, src)
        assert ap.daily_pnl_pct(acct, _QUOTES) == pct
        assert ap.daily_pnl_pct_from_positions(acct, _QUOTES) == ap._positions_day_pnl(acct, _QUOTES)[0]
        assert ap._daily_pnl_detail(acct, _QUOTES) == (pct, src, known)

    @pytest.mark.parametrize("name", sorted(ACCOUNTS))
    def test_preflight_limits_unchanged_and_one_pass(self, name, monkeypatch):
        acct = ACCOUNTS[name]
        pct, src, known = _old_daily_pnl(acct, _QUOTES)
        calls = []
        real = ap._positions_day_pnl
        monkeypatch.setattr(ap, "_positions_day_pnl", lambda a, q: (calls.append(1), real(a, q))[1])
        r = run(queue(intent("AAPL")), acct=acct, qts=_QUOTES, max_daily_loss_pct=2.0)
        assert r.limits["daily_pnl_pct"] == (round(pct, 4) if pct is not None else None)
        assert r.limits["daily_pnl_source"] == src
        assert r.limits["daily_pnl_intraday_known"] == known
        assert len(calls) <= 1     # was 2 on the positions path
        if src == ap.DAILY_PNL_FROM_POSITIONS:
            assert known is not None
