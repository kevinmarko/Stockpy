"""scripts/lab_paper_read.py: when a fidelity read is due, frozen, waiting, failed and restarted. Real lab ledger code on the
root conftest's per-test database, made-up prices, no network. Nothing here places an order through a broker."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from execution import lab_eligibility as le
from execution import lab_files, lab_sleeve_store, paper_lab_ledger
from execution import lab_sleeves as lsl
from execution.cost_model import TieredCostModel
from scripts import lab_paper_read as pr
from scripts import lab_scheduler as ls
from scripts import lab_sleeve_build as sb

GROUP = "l5_short_term_reversal"
LOSERS, EW = f"lab/{GROUP}/losers", "lab/control/equal_weight"
START, DUE, END = date(2027, 1, 4), date(2027, 4, 1), date(2027, 4, 1)
PRICE = {"AAA": 100.0, "BBB": 50.0, "DDD": 10.0}
MODEL = TieredCostModel()


def weekday(d):
    return d.weekday() < 5


def weekdays(a, b):
    return [a + timedelta(days=i) for i in range((b - a).days + 1) if weekday(a + timedelta(days=i))]


def at(d, hour=15):
    return datetime(d.year, d.month, d.day, hour, tzinfo=timezone.utc)


class World:
    def __init__(self, out):
        self.out, self.n = out, 0
        paper_lab_ledger.ensure_lab_ledger()
        self.write(le.group_path(out, GROUP), {"group": GROUP, "trades": True, "start": START.isoformat(),
                                               "sleeves": {"losers": LOSERS}, "fidelity_read": DUE.isoformat()})
        self.write(le.eligibility_dir(out) / le.EQUAL_WEIGHT_FILE, {"sleeve_id": EW, "gate_passes": True})

    @staticmethod
    def write(path, rec):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rec))

    def sql(self, q, **kw):
        store = paper_lab_ledger.open_lab_store()
        try:
            with store.engine.begin() as conn:
                conn.execute(text(q), kw)
        finally:
            store.release()

    def fill(self, sid, sym, side, qty, d, fee_mult=1.0):
        self.n += 1
        oid = f"t{self.n}"
        fee = MODEL.calculate_cost(side, qty, PRICE[sym])["total_dollars"] * fee_mult
        store = paper_lab_ledger.open_lab_store()
        try:
            assert store.apply_fill(oid, sym, side, qty, PRICE[sym], fee, strategy_id=sid)
        finally:
            store.release()
        self.sql("UPDATE paper_orders SET timestamp = :t WHERE client_order_id = :o",
                 t=at(d, 16).replace(tzinfo=None).isoformat(sep=" "), o=oid)

    def target(self, sid, d, weights=None, **kw):
        self.write(sb.target_path(self.out, sid, weekdays(d - timedelta(days=5), d)[-2]),
                   {"fill_day": d.isoformat(), "weights": weights or {"AAA": 0.5, "BBB": 0.5}, **kw})

    def plan(self, sid, d, *, done=True, cash=(), planned=None):
        self.write(lsl.plan_path(self.out, sid, d), {"planned_at": at(planned or d).isoformat(), "nav": 5000.0, "prices": PRICE,
                                                     "target_qty": {"AAA": 25.0, "BBB": 50.0}})
        self.write(lsl.status_path(self.out, sid, d), {
            "done": done, **({"done_at": at(planned or d).isoformat()} if done else {}),
            "cash_skips": [{"symbol": s, "bought_qty": 0.0} for s in cash]})

    def rebalance(self, sid, d, qty=(25.0, 50.0), fee_mult=1.0, **kw):
        self.target(sid, d)
        self.plan(sid, d, **kw)
        for sym, q in zip(PRICE, qty):
            self.fill(sid, sym, "buy", q, d, fee_mult)

    def schedule(self, sid, end=END):
        """A no-change record for every other session, so no scheduled rebalance is missing its file."""
        for a, b in zip(weekdays(START - timedelta(days=5), end), weekdays(START - timedelta(days=5), end)[1:]):
            if b > START and not sb.target_path(self.out, sid, a).exists():
                self.target(sid, b, no_change=True)

    def series(self, sid, end=END, wobble=0.0, skip=()):
        self.schedule(sid, end)
        days, nav, marks = weekdays(START, end), 5000.0, []
        for i, d in enumerate(days):
            nav *= 1 + (wobble if i % 2 else -wobble)
            if d not in skip:
                marks.append({"sleeve_id": sid, "session_date": d.isoformat(), "nav": nav, "market_value": nav, "cash": 0.0,
                              "realized_pnl": 0.0, "income_pnl": 0.0, "n_positions": 2, "source": "test"})
        lab_sleeve_store.insert_marks(marks)
        lab_sleeve_store.insert_replay_days([{"sleeve_id": sid, "session_date": d.isoformat(), "net_return": 0.0} for d in days])

    def run(self, end=END):
        r = pr.FidelityReader(self.out, end=end, now_utc=at(end + timedelta(days=1), 7), is_trading_day=weekday, cost_model=MODEL)
        return r.run()

    def frozen(self, attempt=1):
        p = pr.read_file(self.out, GROUP, attempt)
        return json.loads(p.read_text()) if p.exists() else None

    def progress(self):
        return json.loads(pr.progress_file(self.out).read_text())["groups"][GROUP]


@pytest.fixture()
def world(tmp_path):
    return World(tmp_path / "out")


@pytest.fixture()
def clean(world):
    for sid in (LOSERS, EW):
        world.rebalance(sid, START)
        world.series(sid)
    return world


def kinds(events):
    return [(e.kind, e.push) for e in events]


def test_a_clean_group_is_frozen_once_on_its_date(clean):
    ev = clean.run()
    assert kinds(ev) == [("fidelity_frozen", True)] and "passed" in ev[0].detail
    rec = clean.frozen()
    assert rec["passes"] is True and rec["window_start"] == "2027-01-04" and rec["window_end"] == END.isoformat()
    assert set(rec["sleeves"]) == {LOSERS, EW} and set(rec["inputs_sha256"]) == {LOSERS, EW}
    assert all(t["passes"] is True for s in rec["sleeves"].values() for t in s.values())
    assert rec["sleeves"][LOSERS]["cost"]["value"] == pytest.approx(1.0)
    before = pr.read_file(clean.out, GROUP).read_bytes()
    clean.sql("UPDATE lab_sleeve_marks SET nav = nav * 3 WHERE session_date > '2027-02-01'")
    assert clean.run(END + timedelta(days=1)) == []  # frozen: never computed again
    assert pr.read_file(clean.out, GROUP).read_bytes() == before and clean.progress()["state"] == "passed"


def test_the_day_before_its_date_only_progress_is_written(clean):
    clean.sql("DELETE FROM lab_sleeve_marks WHERE session_date = '2027-04-01'")
    assert clean.run(END - timedelta(days=1)) == [] and clean.frozen() is None
    p = clean.progress()
    assert p["state"] == "before_read" and p["read_date"] == "2027-04-01"


def test_no_output_ever_compares_two_arms(world, caplog):
    """The control loses 40% and the arm nothing: no file, event or log may carry that."""
    for sid in (LOSERS, EW):
        world.rebalance(sid, START)
    world.series(LOSERS)
    world.schedule(EW)
    days = weekdays(START, END)
    lab_sleeve_store.insert_marks([{"sleeve_id": EW, "session_date": d.isoformat(), "nav": 5000.0 - 2000.0 * i / (len(days) - 1),
                                    "market_value": 1.0, "cash": 0.0, "realized_pnl": 0.0, "income_pnl": 0.0, "n_positions": 2,
                                    "source": "test"} for i, d in enumerate(days)])
    navs = {d: 5000.0 - 2000.0 * i / (len(days) - 1) for i, d in enumerate(days)}
    lab_sleeve_store.insert_replay_days([{"sleeve_id": EW, "session_date": b.isoformat(), "net_return": navs[b] / navs[a] - 1}
                                         for a, b in zip([days[0], *days], days)])
    with caplog.at_level("DEBUG"):
        ev = world.run()
    assert world.frozen()["passes"] is True  # each tracks its own replay
    blob = json.dumps(world.frozen()) + json.dumps(world.progress()) + "".join(e.detail for e in ev) + caplog.text
    for leaked in ("3000", "0.4", "-0.4", "40.0", "nav\"", "d_t", "p_better"):
        assert leaked not in blob


def test_one_failing_control_fails_the_group(world):
    world.rebalance(LOSERS, START)
    world.rebalance(EW, START, qty=(25.0, 40.0))  # 10% short of its target
    for sid in (LOSERS, EW):
        world.series(sid)
    ev = world.run()
    rec = world.frozen()
    assert rec["passes"] is False and len(rec["failed"]) == 1 and rec["failed"][0].startswith(f"{EW} overlap")
    assert kinds(ev) == [("fidelity_failed", True)] and "FAILED" in ev[0].detail and world.progress()["state"] == "failed"
    assert kinds(world.run(END + timedelta(days=1))) == []


def test_a_mark_gap_is_reported_and_does_not_block(world):
    for sid in (LOSERS, EW):
        world.rebalance(sid, START)
        world.series(sid, skip=(date(2027, 2, 3), date(2027, 2, 4)))
    world.run()
    te = world.frozen()["sleeves"][LOSERS]["tracking_error"]
    assert te["missing_marks"] == ["2027-02-03", "2027-02-04"] and te["passes"] is True


def test_the_ledgers_own_charges_are_what_is_tested(world):
    world.rebalance(LOSERS, START, fee_mult=2.0)
    world.fill(LOSERS, "AAA", "sell", 5.0, date(2027, 1, 5), fee_mult=2.0)
    world.fill(LOSERS, "AAA", "buy", 5.0, date(2027, 1, 5), fee_mult=2.0)
    world.rebalance(EW, START)
    for sid in (LOSERS, EW):
        world.series(sid)
    world.run()
    cost = world.frozen()["sleeves"][LOSERS]["cost"]
    assert cost["value"] == pytest.approx(2.0) and cost["passes"] is False


def test_small_cash_leftovers_pass_and_large_ones_fail(world):
    world.rebalance(LOSERS, START, qty=(25.0, 49.6), cash=("BBB",))   # $20 of $5,000
    world.rebalance(EW, START, qty=(25.0, 49.0), cash=("BBB",))       # $50
    for sid in (LOSERS, EW):
        world.series(sid)
    world.run()
    s = world.frozen()["sleeves"]
    assert s[LOSERS]["cash"]["passes"] is True and s[EW]["cash"]["passes"] is False
    assert s[EW]["overlap"]["passes"] is True


# -- waiting ----------------------------------------------------------------

def assert_waits(world, words, end=END):
    ev = world.run(end)
    assert world.frozen() is None and kinds(ev) == [("fidelity_waiting", True)] and words in ev[0].detail
    assert kinds(world.run(end)) == [("fidelity_waiting", False)]  # pushed once, logged every night
    assert world.progress()["state"] == "waiting"


def test_an_unavailable_ledger_waits(clean, monkeypatch):
    monkeypatch.setattr(paper_lab_ledger, "open_lab_store", lambda **k: None)
    assert_waits(clean, "ledger is unavailable")


def test_a_ledger_that_does_not_add_up_waits(clean):
    clean.sql("UPDATE paper_positions SET qty = 24 WHERE symbol = 'AAA' AND strategy_id = :s", s=LOSERS)
    assert_waits(clean, "do not add up")


def test_a_sleeve_that_already_traded_the_next_session_waits(clean):
    clean.fill(LOSERS, "AAA", "buy", 1.0, END + timedelta(days=1))
    assert_waits(clean, "already traded after")


def test_a_missing_replay_day_waits(clean):
    clean.sql("DELETE FROM lab_replay_days WHERE session_date = '2027-02-10' AND sleeve_id = :s", s=EW)
    assert_waits(clean, "2027-02-10")


def test_a_broken_target_or_plan_file_waits(clean):
    p = lsl.plan_path(clean.out, LOSERS, START)
    keep = p.read_text()
    p.write_text("{")
    assert_waits(clean, "cannot be read")
    p.write_text(keep)
    assert kinds(clean.run()) == [("fidelity_frozen", True)]


def test_an_unknown_calendar_waits(clean):
    r = pr.FidelityReader(clean.out, end=END, now_utc=at(END), is_trading_day=lambda d: None, cost_model=MODEL)
    assert "calendar" in r.run()[0].detail and clean.frozen() is None


def test_a_split_is_followed(clean):
    clean.sql("UPDATE paper_positions SET qty = 50 WHERE symbol = 'AAA' AND strategy_id = :s", s=LOSERS)
    clean.sql("INSERT INTO paper_corporate_action_effects (symbol, ex_date, action_type, strategy_id, status, qty_before, qty_after, "
              "created_at) VALUES ('AAA', '2027-02-01', 'split', :s, 'applied', 25, 50, '2027-02-01 09:00:00')", s=LOSERS)
    assert kinds(clean.run()) == [("fidelity_frozen", True)] and clean.frozen()["passes"] is True


# -- plans that never finish ------------------------------------------------

def test_an_open_plan_gets_five_sessions_then_is_read_as_it_stands(clean):
    late = date(2027, 3, 29)
    clean.target(LOSERS, late, {"AAA": 1.0})
    clean.plan(LOSERS, late, done=False)
    clean.run(END - timedelta(days=1))
    ov = clean.progress()["sleeves"][LOSERS]["overlap"]
    assert ov["not_yet_ended"] == ["2027-03-29"] and ov["passes"] is True and ov["n"] == 1
    clean.write(le.group_path(clean.out, GROUP), {"group": GROUP, "trades": True, "start": START.isoformat(),
                                                  "sleeves": {"losers": LOSERS}, "fidelity_read": "2027-04-05"})
    for sid in (LOSERS, EW):
        clean.schedule(sid, date(2027, 4, 5))
        lab_sleeve_store.insert_replay_days([{"sleeve_id": sid, "session_date": d.isoformat(), "net_return": 0.0}
                                             for d in weekdays(END, date(2027, 4, 5))[1:]])
    clean.run(date(2027, 4, 5))
    ov = clean.frozen()["sleeves"][LOSERS]["overlap"]
    assert ov["below"] == ["2027-03-29"] and ov["value"] == pytest.approx(0.5)


def test_a_replaced_plan_is_read_just_before_its_successor(clean):
    a, b = date(2027, 2, 1), date(2027, 2, 2)
    clean.target(LOSERS, a, {"AAA": 1.0})
    clean.plan(LOSERS, a, done=False)
    clean.target(LOSERS, b)
    clean.plan(LOSERS, b)
    clean.run()
    by_day = clean.frozen()["sleeves"][LOSERS]["overlap"]["by_day"]
    assert by_day["2027-02-01"] == pytest.approx(0.5) and by_day["2027-02-02"] == pytest.approx(1.0)


def test_a_rebalance_without_a_plan_fails_and_a_no_change_record_is_not_one(clean):
    clean.target(LOSERS, date(2027, 2, 1))
    clean.target(EW, date(2027, 2, 1), no_change=True)
    clean.run()
    s = clean.frozen()["sleeves"]
    assert s[LOSERS]["overlap"]["missed"] == ["2027-02-01"] and s[LOSERS]["overlap"]["passes"] is False
    assert s[EW]["overlap"]["n"] == 1 and s[EW]["overlap"]["passes"] is True


# -- early warning, failure and restart -------------------------------------

def test_a_problem_before_the_date_is_pushed_once(world):
    world.rebalance(LOSERS, START, qty=(25.0, 40.0))
    world.rebalance(EW, START)
    early = date(2027, 1, 15)
    for sid in (LOSERS, EW):
        world.schedule(sid, early)
    ev = world.run(early)
    assert kinds(ev) == [("fidelity_early_warning", True)] and LOSERS in ev[0].detail
    assert kinds(world.run(early)) == [("fidelity_early_warning", False)] and world.frozen() is None


def fail_then_restart(world, fee_mult=1.0, qty=(25.0, 40.0)):
    world.rebalance(LOSERS, START, qty=qty, fee_mult=fee_mult)
    world.rebalance(EW, START)
    for sid in (LOSERS, EW):
        world.series(sid, end=date(2027, 7, 9))
    world.run()
    assert world.frozen()["passes"] is False
    return again(world, datetime(2027, 4, 9, 22, tzinfo=timezone.utc))  # Friday evening: the clock starts on Monday


def again(world, now, actor="op", reason="fixed it"):
    return pr.restart(world.out, GROUP, actor, reason, now_utc=now, is_trading_day=weekday, cost_model=MODEL)


NEW = date(2027, 4, 12)


def second_window(world, qty, fee_mult=1.0):
    for sid in (LOSERS, EW):
        world.target(sid, NEW)
        world.plan(sid, NEW)
    for sym, side, q in qty:
        world.fill(LOSERS, sym, side, q, NEW, fee_mult)
    world.fill(EW, "AAA", "buy", 0.1, NEW)


def test_restart_needs_a_failed_read_a_closed_market_and_works_once(world):
    evening = datetime(2027, 4, 9, 22, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match="no failed"):
        again(world, evening)
    rec = fail_then_restart(world)
    assert rec["from"] == NEW.isoformat() and date.fromisoformat(rec["read_date"]) - NEW == DUE - START
    with pytest.raises(ValueError, match="already"):
        again(world, evening)
    pr.restart_file(world.out, GROUP).unlink()
    with pytest.raises(ValueError, match="needed"):
        again(world, evening, actor=" ")
    with pytest.raises(ValueError, match="market is open"):
        again(world, datetime(2027, 4, 9, 15, tzinfo=timezone.utc))
    assert again(world, datetime(2027, 4, 9, 12, tzinfo=timezone.utc))["from"] == "2027-04-09"  # before the open


def test_the_second_read_sees_only_its_own_window(world):
    fail_then_restart(world)
    second_window(world, [("BBB", "buy", 10.0)])
    # A bad first-window tracking error must not reach the second read.
    world.sql("UPDATE lab_sleeve_marks SET nav = nav * 1.2 WHERE session_date = '2027-02-10'")
    assert world.run(date(2027, 7, 7)) == []
    assert kinds(world.run(date(2027, 7, 8))) == [("fidelity_frozen", True)]
    second = world.frozen(2)
    assert second["attempt"] == 2 and second["passes"] is True and second["window_start"] == NEW.isoformat()
    assert second["sleeves"][LOSERS]["overlap"]["n"] == 1
    assert world.progress()["state"] == "passed" and world.frozen()["passes"] is False


def test_a_fixed_wrong_charge_does_not_fail_the_second_read(world):
    fail_then_restart(world, fee_mult=3.0, qty=(25.0, 50.0))
    assert world.frozen()["sleeves"][LOSERS]["cost"]["value"] == pytest.approx(3.0)
    second_window(world, [("AAA", "sell", 5.0), ("AAA", "buy", 5.0)])  # sells shares that carry the old wrong fee
    world.run(date(2027, 7, 8))
    assert world.frozen(2)["sleeves"][LOSERS]["cost"]["value"] == pytest.approx(1.0) and world.frozen(2)["passes"] is True


def test_a_second_failure_is_final(world):
    fail_then_restart(world)
    second_window(world, [("BBB", "buy", 1.0)])
    ev = world.run(date(2027, 7, 8))
    assert kinds(ev) == [("fidelity_failed", True)] and "Second failure" in ev[0].detail
    assert world.progress()["state"] == "failed_twice"
    assert world.run(date(2027, 7, 9)) == [] and not pr.read_file(world.out, GROUP, 3).exists()


# -- found in review --------------------------------------------------------

def test_a_stuck_weekly_sleeve_fails_instead_of_waiting_forever(clean):
    for d in weekdays(date(2027, 1, 11), END):
        if d.weekday() == 0:
            clean.target(LOSERS, d)
    ev = clean.run()
    ov = clean.frozen()["sleeves"][LOSERS]["overlap"]
    assert kinds(ev) == [("fidelity_failed", True)] and len(ov["missed"]) == 11 and ov["not_yet_ended"] == ["2027-03-29"]


def test_a_missing_target_file_waits_and_is_named(clean):
    sb.target_path(clean.out, LOSERS, date(2027, 2, 5)).unlink()
    assert_waits(clean, "no target file for the signal of 2027-02-05")


def split(world, sid, before, after, when, sym="AAA"):
    world.sql("INSERT INTO paper_corporate_action_effects (symbol, ex_date, action_type, strategy_id, status, qty_before, qty_after, "
              "created_at) VALUES (:y, '2027-02-01', 'split', :s, 'applied', :b, :a, :w)", y=sym, s=sid, b=before, a=after, w=when)


def test_shares_given_back_or_removed_by_a_late_split_add_up(clean):
    clean.sql("INSERT INTO paper_positions (symbol, strategy_id, qty, avg_entry_price, entry_fees) VALUES ('CCC', :s, 30, 1, 0)", s=LOSERS)
    split(clean, LOSERS, 0, 30, "2027-02-01 09:00:00", "CCC")
    clean.fill(EW, "DDD", "buy", 10.0, date(2027, 1, 20))
    clean.sql("DELETE FROM paper_positions WHERE symbol = 'DDD'")
    split(clean, EW, 10, None, "2027-02-02 09:00:00", "DDD")
    ev = clean.run()
    assert not [e for e in ev if e.kind == "fidelity_waiting"] and clean.frozen() is not None


def test_a_split_while_a_plan_is_open_is_read_on_the_old_basis(clean):
    b = date(2027, 2, 1)
    clean.plan(LOSERS, START, done=False)
    clean.target(LOSERS, b)
    clean.plan(LOSERS, b)
    path = lsl.plan_path(clean.out, LOSERS, b)
    path.write_text(json.dumps({**json.loads(path.read_text()), "prices": {"AAA": 50.0, "BBB": 50.0}, "target_qty": {"AAA": 50, "BBB": 50}}))
    pr_grace = datetime(2027, 1, 6, 9)
    split(clean, LOSERS, 25, 50, pr_grace.isoformat(sep=" "))
    clean.sql("UPDATE paper_positions SET qty = 50 WHERE symbol = 'AAA' AND strategy_id = :s", s=LOSERS)
    clean.run()
    assert clean.frozen()["sleeves"][LOSERS]["overlap"]["by_day"] == pytest.approx({"2027-01-04": 1.0, "2027-02-01": 1.0})


def test_a_plan_is_read_on_the_day_it_was_done_not_later(clean):
    clean.fill(LOSERS, "AAA", "sell", 20.0, date(2027, 1, 6))
    clean.run()
    assert clean.frozen()["sleeves"][LOSERS]["overlap"]["passes"] is True


def test_a_broken_target_pushes_and_does_not_unfreeze_a_passed_group(clean):
    bad = sb.target_path(clean.out, LOSERS, date(2027, 1, 1))
    keep = bad.read_text()
    bad.write_text("{")
    assert_waits(clean, "cannot be read")
    bad.write_text(keep)
    clean.run()
    bad.write_text("{")
    assert clean.run() == [] and clean.progress()["state"] == "passed"


def test_a_second_kind_of_wait_is_pushed_again(clean):
    p = sb.target_path(clean.out, LOSERS, date(2027, 2, 5))
    keep = p.read_text()
    p.unlink()
    assert_waits(clean, "no target file")
    p.write_text(keep)
    clean.sql("DELETE FROM lab_replay_days WHERE session_date = '2027-02-10' AND sleeve_id = :s", s=EW)
    assert kinds(clean.run()) == [("fidelity_waiting", True)]


def test_a_lost_announcement_goes_out_on_the_next_pass(clean, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("crash")

    with monkeypatch.context() as m:
        m.setattr(pr.FidelityReader, "_announce", boom)
        assert "error" in [e.kind for e in clean.run()] and clean.frozen()["passes"] is True
    assert kinds(clean.run()) == [("fidelity_frozen", True)] and clean.run() == []


def test_an_unwritable_progress_file_loses_no_event(clean, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(lab_files, "replace_atomic", boom)
    assert kinds(clean.run()) == [("fidelity_frozen", True), ("error", True)]


def test_one_groups_bad_file_does_not_stop_another(clean):
    clean.write(le.group_path(clean.out, "l1_momentum"), {"group": "l1_momentum", "trades": True, "start": "2027-01-04",
                                                         "sleeves": {"raw": "lab/l1_momentum/raw"}})
    clean.write(pr.read_file(clean.out, "l1_momentum"), {"passes": False, "failed": ["x"]})
    clean.write(pr.restart_file(clean.out, "l1_momentum"), {"from": None})
    by = {e.subject: e.kind for e in clean.run()}
    assert by == {"l1_momentum": "fidelity_waiting", GROUP: "fidelity_frozen"}


def test_the_window_starts_with_the_earliest_arm(world):
    study = le.study_by_group("l1_momentum")
    world.target("lab/l1_momentum/raw", date(2027, 1, 5))
    world.target("lab/l1_momentum/managed", START)
    r = pr.FidelityReader(world.out, end=END, now_utc=at(END), is_trading_day=weekday, cost_model=MODEL)
    assert r._stage("l1_momentum", study, {})["start"] == START


def test_spread_paid_is_read_from_the_fill_context():
    assert pr._spread_paid('{"quote_source": "bid_ask_fallback"}') is True
    assert not any(pr._spread_paid(x) for x in ('{"quote_source": "fmp_quote"}', None, "{", "[]"))


def test_groups_that_do_not_trade_are_left_out(tmp_path):
    w = World(tmp_path / "o")
    w.write(le.group_path(w.out, GROUP), {"group": GROUP, "trades": False})
    assert w.run() == [] and not pr.progress_file(w.out).exists()


def test_the_registered_date_is_used_when_the_record_has_none():
    study = le.study_by_group(GROUP)
    assert pr.registered_read_date(study, {"fidelity_read": None}) == date(2027, 2, 26)
    assert pr.registered_read_date(study, {"fidelity_read": "2027-05-03"}) == date(2027, 5, 3)
    assert pr.registered_read_date(study, {"fidelity_read": "soon"}) is None


# -- the nightly pass and the command ---------------------------------------

def scheduler(world, tmp_path, dry_run=False):
    return ls.Scheduler(output_dir=world.out, cache_dir=tmp_path / "c", now_utc=at(date(2027, 4, 2), 7), dry_run=dry_run)


def test_the_nightly_stage_freezes_and_a_dry_run_writes_nothing(clean, tmp_path):
    for sid in (LOSERS, EW):  # the scheduler reads the real calendar, where 1 January is no session
        sb.target_path(clean.out, sid, date(2027, 1, 1)).rename(sb.target_path(clean.out, sid, date(2026, 12, 31)))
    dry = scheduler(clean, tmp_path, dry_run=True)
    dry.run_shadow_stages(ls.PAPER_READS)
    assert dry.events == [] and clean.frozen() is None and not pr.progress_file(clean.out).exists()
    pushed = []
    real = scheduler(clean, tmp_path)
    real.notifier = lambda *a: pushed.append(a)
    clean.sql("UPDATE lab_replay_days SET net_return = 0.05 WHERE session_date IN ('2027-02-10', '2027-03-10') AND sleeve_id = :s", s=EW)
    real.run_shadow_stages(ls.PAPER_READS)
    assert [(e.study, e.kind) for e in real.events] == [(GROUP, "fidelity_failed")]
    assert len(pushed) == 1 and pushed[0][2] == "high" and clean.frozen()["passes"] is False


def test_the_pass_reads_right_after_the_sleeve_stage(world, tmp_path, monkeypatch):
    order = []
    sched = scheduler(world, tmp_path)
    monkeypatch.setattr(ls, "GROUP_ORDER", ())
    monkeypatch.setattr(sched, "run_sleeve_stage", lambda **k: order.append("sleeves"))
    monkeypatch.setattr(sched, "run_shadow_stages", lambda stages: order.append(stages))
    monkeypatch.setattr(sched, "lottery_start", lambda: (None, "x"))
    monkeypatch.setattr(sched, "maybe_freeze_lottery", lambda: None)
    monkeypatch.setattr(sched, "maybe_family_final", lambda f: None)
    monkeypatch.setattr(sched, "prune_group_caches", lambda: None)
    sched.run_pass()
    assert order == [ls.SHADOWS_EARLY, "sleeves", ls.PAPER_READS, ls.SHADOWS_LATE]


def test_status_and_restart_commands(clean, capsys):
    clean.run()
    out = ["--output-dir", str(clean.out)]
    assert pr.main(out) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["frozen"][f"{GROUP}_fidelity"]["passes"] is True and shown["progress"]["groups"][GROUP]["state"] == "passed"
    assert pr.main([*out, "--restart", GROUP, "--actor", "a", "--reason", "b"]) == 1
    assert "no failed" in capsys.readouterr().err


def test_a_read_never_replaces_a_file_already_there(clean):
    lab_files.write_once_json(pr.read_file(clean.out, GROUP), {"passes": None, "kept": True})
    clean.run()
    assert clean.frozen()["kept"] is True
