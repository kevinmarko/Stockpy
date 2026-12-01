"""tests/test_paper_track_record_integrity_e2e.py

End-to-end pin: the paper track record and Kelly's sample are exactly the
trades they are supposed to be (CLAUDE.md, "The paper track record still
counts"; findings in ``.claude/paper_track_record_integrity_2026_11_findings.md``).

One offline scenario, run on the root conftest's isolated paper +
``transactions_store`` DB (one per-test temp file) and its isolated rule-shadow
DB, so every bare ``PaperAccountStore()`` / ``TransactionsStore()`` /
``RuleShadowStore()`` -- including the read-only store
``scripts/feature_freeze_status.py`` opens itself -- sees the same ledger and
never the operator's live one.

Every fill goes through ``PaperAccountStore.apply_fill`` (the one write path
the paper broker uses) with the real strategy-id constructors, under a
controllable clock so the cycles land on real dates:

* pre-cutover (before ``KELLY_SAMPLE_START_DATE`` = 2026-11-17): main_pipeline
  AAA, and main_pipeline SPY = the real ``EXCLUDED_TRADES`` row (trade #2,
  entry 2026-09-30T14:34:25.398092Z);
* cycle A (Tue 2026-11-24 10:00 ET): main_pipeline BBB/CCC/DDD/EEE, a
  forward-test sleeve, a module sleeve (BBB, the same symbol as
  main_pipeline), a rule-arm sleeve, a Manual Trade (BBB again), a Delta
  Hedge and an untagged fill; the S2 shadow ledger opens its legs;
* cycle B (same day): main_pipeline closes BBB, closes 4 of 10 DDD, closes
  EEE; every non-pipeline trade closes; the shadow ledger closes BBB's legs;
  main_pipeline RE-ENTERS BBB the same afternoon and the shadow ledger opens
  new legs for it;
* daemon restart (a brand-new store on the same DB);
* cycle C (Wed 2026-11-25): main_pipeline closes CCC (opened before the
  restart; the close is retried with the same order id and once more with a
  new one), the other 6 DDD and the re-entered BBB; HHH (pipeline), III
  (module) and JJJ (manual) stay open;
* the operator then rules EEE out (a fixture-only ``EXCLUDED_TRADES`` row
  added AFTER its close, the order it happens in reality).
"""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timezone
from types import SimpleNamespace

import pandas as pd
import pytest
from sqlalchemy import text

PIPELINE = "main_pipeline"
START_CASH = 100_000.0

# The real operator exclusion (execution/model_trade_policy.py): paper trade #2.
REAL_EXCLUDED_SPY_ENTRY = datetime(2026, 9, 30, 14, 34, 25, 398092, tzinfo=timezone.utc)

#: Closed main_pipeline rows the scenario produces, in close order.
PIPELINE_CLOSES = ["AAA", "SPY", "BBB", "DDD", "EEE", "CCC", "DDD", "BBB"]
#: Of those, the freeze count keeps all but SPY (real exclusion) and EEE (fixture exclusion),
#: and DDD's two slices (a 4-of-10 partial close, then the rest) are ONE round trip
#: (batch3 review fixes: one position round trip counts once).
EXPECTED_FREEZE_COUNT = 5
#: Kelly: model trades with no date cut (AAA + 4 post-cutover round trips) and the sample
#: (post-cutover only); DDD's two bridged slices are one sample.
EXPECTED_KELLY_ALL = 5
EXPECTED_KELLY_SAMPLE = 4


class _Clock:
    """The scenario's wall clock (aware UTC)."""

    def __init__(self) -> None:
        self.now = datetime(2026, 9, 29, 15, 0, tzinfo=timezone.utc)


def _fake_datetime(clock: _Clock):
    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: D401 - datetime.now signature
            value = clock.now
            return value.astimezone(tz) if tz is not None else value.replace(tzinfo=None)

        @classmethod
        def utcnow(cls):
            return clock.now.replace(tzinfo=None)

    return _FakeDatetime


class Scenario:
    """Drives the fills and keeps each strategy's own cash flows (fees included)."""

    def __init__(self, monkeypatch) -> None:
        import data.paper_account_store as pas
        from execution.forward_test_ids import sleeve_id
        from execution.module_sleeve_ids import module_sleeve_id
        from execution.rule_arm_ids import rule_arm_id
        from settings import settings

        self.monkeypatch = monkeypatch
        self.pas = pas
        self.clock = _Clock()
        monkeypatch.setattr(pas, "datetime", _fake_datetime(self.clock))
        monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True, raising=False)
        monkeypatch.setattr(settings, "KELLY_SAMPLE_START_DATE", "2026-11-17", raising=False)
        monkeypatch.setattr(settings, "MODEL_TRADE_STRATEGIES", [PIPELINE], raising=False)
        # DB-only marks: open positions are marked at cost (no network).
        monkeypatch.setattr(
            pas.PaperAccountStore, "_resolve_position_prices",
            lambda self, positions: {str(p.symbol).upper(): float(p.avg_entry_price) for p in positions},
        )

        self.FT = sleeve_id("macd-trend", "MACD_LongOnly")
        self.MOD = module_sleeve_id("momentum")
        self.ARM = rule_arm_id("s3_entry_rules", "B")
        self.MANUAL = "Manual Trade"
        self.HEDGE = "Delta Hedge"
        self.UNTAGGED = "untagged"

        self.store = pas.PaperAccountStore()
        self.store.reset_account(START_CASH)
        self.flows = defaultdict(float)  # strategy_id -> net cash flow of its fills
        self.restarts = 0
        self.shadow_runs = []
        self._n = 0

    # -- driving ------------------------------------------------------------

    def at(self, *args) -> None:
        self.clock.now = datetime(*args, tzinfo=timezone.utc)

    def fill(self, sid, symbol, side, qty, price, fee=0.0, coid=None) -> bool:
        self._n += 1
        coid = coid or f"e2e-{self._n}"
        ok = self.store.apply_fill(
            client_order_id=coid, symbol=symbol, side=side, qty=qty, fill_price=price,
            commission_and_fees=fee, strategy_id=sid,
        )
        return ok

    def booked(self, sid, symbol, side, qty, price, fee=0.0, coid=None) -> None:
        """A fill that must succeed; its cash flow is attributed to ``sid``."""
        assert self.fill(sid, symbol, side, qty, price, fee, coid), (sid, symbol, side)
        sign = -1.0 if side == "buy" else 1.0
        self.flows[sid] += sign * qty * price - fee

    def restart(self) -> None:
        """Daemon restart: the old store goes away; a new one opens the same DB."""
        self.store.engine.dispose()
        self.store = self.pas.PaperAccountStore()
        self.restarts += 1

    def shadow(self, rows):
        from data.rule_shadow_store import RuleShadowStore
        from execution.rule_shadow import run_rule_shadow
        from execution.rule_studies import get_study

        before = self.ledger_sizes()
        df = pd.DataFrame([
            {"Symbol": s, "Action Signal": sig, "Price": px, "ATR": 1.0, "Market Cap": 3e12}
            for s, sig, px in rows
        ])
        summary = run_rule_shadow(
            dashboard_df=df, store=RuleShadowStore(), paper_store=self.store,
            now=self.clock.now, may_persist=lambda: True, market_open=True,
            studies=[get_study("s2_atr_stop")],
            settings_obj=SimpleNamespace(PAPER_PIPELINE_ATR_STOP_MULTIPLE=2.5),
        )
        assert summary.get("error") is None, summary
        # The shadow ledger never touches the paper account or the Kelly ledger.
        assert self.ledger_sizes() == before
        self.shadow_runs.append(summary)
        return summary

    # -- reading ------------------------------------------------------------

    def sql(self, query, **params):
        with self.store.engine.connect() as conn:
            return conn.execute(text(query), params).fetchall()

    def ledger_sizes(self):
        return tuple(
            self.sql(f"SELECT COUNT(*) FROM {t}")[0][0]
            for t in ("paper_closed_trades", "paper_orders", "paper_positions", "trades")
        )

    def closed(self):
        return self.store.get_full_closed_trades(limit=1_000_000)

    def trades_ledger(self) -> pd.DataFrame:
        from transactions_store import TransactionsStore

        return TransactionsStore().closed_trades_df()


def _run_scenario(monkeypatch) -> Scenario:
    sc = Scenario(monkeypatch)
    mp = PIPELINE

    # -- pre-cutover ----------------------------------------------------------
    sc.at(2026, 9, 29, 15, 0)
    sc.booked(mp, "AAA", "buy", 10, 20.0, 0.5)
    sc.clock.now = REAL_EXCLUDED_SPY_ENTRY
    sc.booked(mp, "SPY", "buy", 2, 570.0, 0.5)
    sc.at(2026, 9, 30, 15, 0)
    sc.booked(mp, "AAA", "sell", 10, 21.0, 0.5)            # closed trade #1
    sc.at(2026, 10, 1, 15, 0)
    sc.booked(mp, "SPY", "sell", 2, 572.0, 0.5)            # closed trade #2 (EXCLUDED_TRADES)

    # -- cycle A: Tue 2026-11-24 10:00 ET -------------------------------------
    sc.at(2026, 11, 24, 15, 0)
    sc.booked(mp, "BBB", "buy", 10, 50.0, 1.0)
    sc.booked(mp, "CCC", "buy", 20, 25.0, 1.0)
    sc.booked(mp, "DDD", "buy", 10, 100.0, 1.0)
    sc.booked(mp, "EEE", "buy", 5, 40.0, 1.0)
    sc.booked(sc.FT, "SPY", "buy", 3, 600.0, 0.3)
    sc.booked(sc.MOD, "BBB", "buy", 4, 50.0, 0.2)
    sc.booked(sc.ARM, "FFF", "buy", 6, 30.0, 0.2)
    sc.booked(sc.MANUAL, "BBB", "buy", 2, 50.0)
    sc.booked(sc.HEDGE, "SPY", "buy", 1, 600.0)
    sc.booked(sc.UNTAGGED, "GGG", "buy", 1, 10.0)
    sc.at(2026, 11, 24, 15, 5)
    sc.shadow([("BBB", "HOLD", 50.0), ("CCC", "HOLD", 25.0), ("DDD", "HOLD", 100.0), ("EEE", "HOLD", 40.0)])

    # -- cycle B: same day, 13:00 ET ------------------------------------------
    sc.at(2026, 11, 24, 18, 0)
    sc.booked(mp, "BBB", "sell", 10, 52.0, 1.0)            # full close
    sc.booked(mp, "DDD", "sell", 4, 104.0, 1.0)            # partial close (4 of 10)
    sc.booked(mp, "EEE", "sell", 5, 38.0, 1.0)             # later ruled out by the operator
    sc.booked(sc.FT, "SPY", "sell", 3, 610.0, 0.3)
    sc.booked(sc.MOD, "BBB", "sell", 4, 51.0, 0.2)
    sc.booked(sc.ARM, "FFF", "sell", 6, 29.0, 0.2)
    sc.booked(sc.MANUAL, "BBB", "sell", 2, 53.0)
    sc.booked(sc.HEDGE, "SPY", "sell", 1, 605.0)
    sc.booked(sc.UNTAGGED, "GGG", "sell", 1, 11.0)
    sc.at(2026, 11, 24, 18, 5)
    sc.shadow([("BBB", "SELL", 52.0), ("CCC", "HOLD", 25.5), ("DDD", "HOLD", 104.0)])
    # Same-day re-entry on BBB (14:00 ET), and its own shadow legs.
    sc.at(2026, 11, 24, 19, 0)
    sc.booked(mp, "BBB", "buy", 8, 52.5, 1.0)
    sc.at(2026, 11, 24, 19, 30)
    sc.shadow([("BBB", "HOLD", 52.5), ("CCC", "HOLD", 25.5), ("DDD", "HOLD", 104.0)])

    # -- daemon restart ---------------------------------------------------------
    sc.restart()

    # -- cycle C: Wed 2026-11-25 10:00 ET --------------------------------------
    sc.at(2026, 11, 25, 15, 0)
    sc.booked(mp, "CCC", "sell", 20, 26.0, 1.0, coid="e2e-ccc-close")
    # A retried cycle re-sends the same order id: a no-op, nothing booked twice.
    assert sc.fill(mp, "CCC", "sell", 20, 26.0, 1.0, coid="e2e-ccc-close") is True
    # A fresh order id for a position that is already flat is refused.
    assert sc.fill(mp, "CCC", "sell", 20, 26.0, 1.0, coid="e2e-ccc-close-again") is False
    sc.booked(mp, "DDD", "sell", 6, 103.0, 1.0)            # rest of DDD
    sc.booked(mp, "BBB", "sell", 8, 55.0, 1.0)             # the re-entered BBB
    sc.booked(mp, "HHH", "buy", 5, 10.0, 1.0)              # stays open
    sc.booked(sc.MOD, "III", "buy", 3, 20.0, 0.1)          # stays open
    sc.booked(sc.MANUAL, "JJJ", "buy", 1, 5.0)             # stays open

    # -- the operator rules EEE out after its close -----------------------------
    from execution import model_trade_policy as mtp

    eee = [t for t in sc.closed() if t["symbol"] == "EEE"]
    assert len(eee) == 1
    monkeypatch.setitem(
        mtp.EXCLUDED_TRADES, (eee[0]["trade_id"], "EEE", eee[0]["entry_ts"]),
        "2026-11-25 e2e fixture: operator ruled this trade out after it closed",
    )
    return sc


@pytest.fixture
def scenario(monkeypatch) -> Scenario:
    return _run_scenario(monkeypatch)


def _pipeline_closed(sc):
    return sorted((t for t in sc.closed() if t["strategy_id"] == PIPELINE), key=lambda t: t["trade_id"])


# ---------------------------------------------------------------------------
# Sanity: the scenario produced the ledger the properties below reason about
# ---------------------------------------------------------------------------

def test_scenario_ledger_shape(scenario):
    sc = scenario
    rows = _pipeline_closed(sc)
    assert [t["symbol"] for t in rows] == PIPELINE_CLOSES
    spy = rows[1]
    assert spy["trade_id"] == 2 and spy["entry_ts"] == REAL_EXCLUDED_SPY_ENTRY.isoformat()
    others = {t["strategy_id"] for t in sc.closed()} - {PIPELINE}
    assert others == {sc.FT, sc.MOD, sc.ARM, sc.MANUAL, sc.HEDGE, sc.UNTAGGED}
    assert sc.restarts == 1 and len(sc.shadow_runs) == 3


# ---------------------------------------------------------------------------
# 1. The paper track record (feature_freeze_status)
# ---------------------------------------------------------------------------

def test_freeze_count_is_only_closed_main_pipeline_trades(scenario):
    from scripts.feature_freeze_status import collect_status

    s = collect_status()  # its own read-only store on the isolated DB
    assert s["closed_pipeline_trades"] == EXPECTED_FREEZE_COUNT
    excluded = {(e["trade_id"], e["symbol"]) for e in s["excluded_pipeline_trades"]}
    eee_id = next(t["trade_id"] for t in scenario.closed() if t["symbol"] == "EEE")
    assert excluded == {(2, "SPY"), (eee_id, "EEE")}
    counted = [t for t in _pipeline_closed(scenario) if t["symbol"] not in ("SPY", "EEE")]
    assert s["total_realized_pnl"] == pytest.approx(sum(t["realized_pnl"] for t in counted))
    assert s["open_pipeline_positions"] == ["HHH"]


def test_freeze_status_cli_json_reports_the_same_count(scenario, capsys):
    from scripts import feature_freeze_status as ffs

    code = ffs.main(["--json"])
    out = json.loads(capsys.readouterr().out)
    assert out["closed_pipeline_trades"] == EXPECTED_FREEZE_COUNT
    assert code == 2  # below the --min 30 informational threshold


def test_orchestrator_model_count_agrees_with_the_freeze_count(scenario):
    import main_orchestrator

    assert main_orchestrator._model_paper_closed_count() == EXPECTED_FREEZE_COUNT


# ---------------------------------------------------------------------------
# 2-3. Kelly's sample (aggregate and per-strategy)
# ---------------------------------------------------------------------------

def test_trades_ledger_holds_only_bridged_main_pipeline_trades(scenario):
    df = scenario.trades_ledger()
    assert set(df["strategy"]) == {PIPELINE}
    # SPY was excluded at bridge time (its key existed then); EEE was bridged
    # before the operator ruled it out, so it is in the ledger and Kelly must
    # drop it on read.
    assert sorted(df["symbol"]) == sorted(["AAA", "BBB", "DDD", "EEE", "CCC", "DDD", "BBB"])
    statuses = {(t["strategy_id"], t["bridge_status"]) for t in scenario.closed()}
    for sid in (scenario.FT, scenario.MOD, scenario.ARM, scenario.MANUAL, scenario.HEDGE, scenario.UNTAGGED):
        assert (sid, "excluded") in statuses and (sid, "bridged") not in statuses


def test_aggregate_kelly_reads_only_model_trades_since_the_cutover(scenario):
    from sizing.kelly import aggregate_kelly_lower_bound

    _w, n_sample, n_all, tag = aggregate_kelly_lower_bound(scenario.trades_ledger(), fraction=0.5, cap=0.2)
    assert (n_sample, n_all) == (EXPECTED_KELLY_SAMPLE, EXPECTED_KELLY_ALL), tag


def test_model_trade_policy_sample_is_exactly_the_post_cutover_pipeline_trades(scenario):
    from execution.model_trade_policy import filter_model_trades

    sample = filter_model_trades(scenario.trades_ledger(), strategy_col="strategy", since="2026-11-17")
    assert sorted(sample["symbol"]) == sorted(["BBB", "DDD", "CCC", "DDD", "BBB"])


def test_per_strategy_kelly_reads_only_model_trades_since_the_cutover(scenario):
    from sizing.kelly import estimate_win_rate_and_payoff_per_strategy, kelly_sizing_for_strategy
    from transactions_store import TransactionsStore

    ts = TransactionsStore()
    _p, _b, n = estimate_win_rate_and_payoff_per_strategy(ts, PIPELINE, min_trades=1)
    assert n == EXPECTED_KELLY_SAMPLE
    weight, tag = kelly_sizing_for_strategy(ts, PIPELINE, realized_vol=0.2)
    # Cold start (5 < 30): the vol-target ramp scales by the SAMPLE size, 5/30.
    assert f"scalein={EXPECTED_KELLY_SAMPLE / 30:.2f}" in tag, tag
    # A sleeve id is never evidence, even when asked for by name.
    for sid in (scenario.FT, scenario.MOD, scenario.ARM, scenario.MANUAL):
        assert estimate_win_rate_and_payoff_per_strategy(ts, sid, min_trades=1)[2] == 0


# ---------------------------------------------------------------------------
# 4. Isolation of sleeves, rule arms, shadow legs, manual and hedge trades
# ---------------------------------------------------------------------------

def test_shadow_legs_exist_only_in_their_own_ledger(scenario):
    from data.rule_shadow_store import RuleShadowStore

    legs = RuleShadowStore().read_frame()
    assert len(legs) > 0
    assert sum(r["opened"] for r in scenario.shadow_runs) == len(legs)
    # Shadow runs left the paper and Kelly ledgers untouched (asserted per run
    # in Scenario.shadow); no paper row carries a shadow arm.
    assert all(t["experiment_arm"] is None for t in _pipeline_closed(scenario))


def test_main_pipeline_risk_context_excludes_every_sleeve(scenario):
    from execution.module_sleeve_ids import main_pipeline_risk_positions

    open_pos = scenario.store.get_open_positions()
    by_sid = {(p.strategy_id, p.symbol) for p in open_pos}
    assert by_sid == {(PIPELINE, "HHH"), (scenario.MOD, "III"), (scenario.MANUAL, "JJJ")}
    risk = {(p.strategy_id, p.symbol) for p in main_pipeline_risk_positions(open_pos)}
    # Manual positions stay in main_pipeline's risk view (by design); sleeves never.
    assert risk == {(PIPELINE, "HHH"), (scenario.MANUAL, "JJJ")}


def test_orchestrator_builds_its_risk_context_with_the_shared_filter():
    """main_orchestrator must use the named filter, not an inline copy."""
    import inspect

    import main_orchestrator

    src = inspect.getsource(main_orchestrator)
    assert "open_positions=main_pipeline_risk_positions(open_pos)" in src


# ---------------------------------------------------------------------------
# 5. P&L attribution
# ---------------------------------------------------------------------------

def test_pnl_per_strategy_adds_up_to_account_pnl(scenario):
    sc = scenario
    realized = defaultdict(float)
    for t in sc.closed():
        realized[t["strategy_id"]] += t["realized_pnl"]
    open_basis = defaultdict(float)
    for sid, qty, avg, fees in sc.sql(
        "SELECT strategy_id, qty, avg_entry_price, entry_fees FROM paper_positions WHERE qty != 0"
    ):
        open_basis[sid] += qty * avg + (fees or 0.0)
    # Per strategy: realized P&L == its own cash flows + what is still tied up
    # in its open positions (cost basis and not-yet-realized entry fees).
    for sid in set(sc.flows) | set(realized):
        assert realized[sid] == pytest.approx(sc.flows[sid] + open_basis[sid], abs=1e-9), sid
    # Account: the strategies' realized P&L sums to the account's.
    cash = sc.sql("SELECT cash_balance FROM paper_account WHERE id = 1")[0][0]
    account_realized = cash - START_CASH + sum(open_basis.values())
    assert sum(realized.values()) == pytest.approx(account_realized, abs=1e-9)
    # And the Kelly ledger's net-of-cost prices reproduce each bridged row's P&L.
    df = sc.trades_ledger()
    bridged = {t["bridged_trade_id"]: t for t in sc.closed() if t["bridge_status"] == "bridged"}
    assert set(df["trade_id"]) == set(bridged)
    for _, r in df.iterrows():
        assert (r["exit_price"] - r["entry_price"]) * r["shares"] == pytest.approx(
            bridged[r["trade_id"]]["realized_pnl"], abs=1e-9)


# ---------------------------------------------------------------------------
# 6-8. Restart, partial close, same-day re-entry
# ---------------------------------------------------------------------------

def test_close_across_a_restart_is_counted_once(scenario):
    ccc = [t for t in scenario.closed() if t["symbol"] == "CCC"]
    assert len(ccc) == 1 and ccc[0]["qty"] == 20
    assert ccc[0]["entry_ts"].startswith("2026-11-24T15:00") and ccc[0]["exit_ts"].startswith("2026-11-25T15:00")
    assert ccc[0]["bridge_status"] == "bridged"
    assert (scenario.trades_ledger()["symbol"] == "CCC").sum() == 1
    orders = scenario.sql("SELECT COUNT(*) FROM paper_orders WHERE client_order_id = 'e2e-ccc-close'")
    assert orders[0][0] == 1


def test_partial_close_counts_each_slice_once_with_the_full_round_trip_pnl(scenario):
    ddd = [t for t in _pipeline_closed(scenario) if t["symbol"] == "DDD"]
    assert [t["qty"] for t in ddd] == [4, 6]
    assert {t["entry_ts"] for t in ddd} == {"2026-11-24T15:00:00+00:00"}
    # Entry fee (1.0) split 40/60; each slice's own exit fee (1.0).
    assert ddd[0]["realized_pnl"] == pytest.approx((104 - 100) * 4 - 1.0 - 0.4)
    assert ddd[1]["realized_pnl"] == pytest.approx((103 - 100) * 6 - 1.0 - 0.6)
    # The whole round trip, no more and no less: 16 + 18 - 2 exit fees - 1 entry fee.
    assert sum(t["realized_pnl"] for t in ddd) == pytest.approx(31.0)
    assert (scenario.trades_ledger()["symbol"] == "DDD").sum() == 2


def test_same_day_reentry_is_a_separate_trade(scenario):
    bbb = [t for t in _pipeline_closed(scenario) if t["symbol"] == "BBB"]
    assert len(bbb) == 2
    first, second = bbb
    assert first["entry_ts"] == "2026-11-24T15:00:00+00:00" and first["qty"] == 10
    assert second["entry_ts"] == "2026-11-24T19:00:00+00:00" and second["qty"] == 8
    assert first["entry_price"] == 50.0 and second["entry_price"] == 52.5
    assert first["realized_pnl"] == pytest.approx((52 - 50) * 10 - 1.0 - 1.0)
    assert second["realized_pnl"] == pytest.approx((55 - 52.5) * 8 - 1.0 - 1.0)
    # Same-symbol sleeve and manual trades never merged into main_pipeline's.
    same_symbol = {t["strategy_id"] for t in scenario.closed() if t["symbol"] == "BBB"}
    assert same_symbol == {PIPELINE, scenario.MOD, scenario.MANUAL}
    # Two separate rows in the Kelly ledger, each with its own entry.
    led = scenario.trades_ledger()
    entries = sorted(pd.to_datetime(led.loc[led["symbol"] == "BBB", "entry_ts"]).dt.strftime("%H:%M"))
    assert entries == ["15:00", "19:00"]
    # The shadow ledger opened separate legs for each entry (one set per arm).
    from data.rule_shadow_store import RuleShadowStore

    legs = RuleShadowStore().read_frame()
    bbb_legs = legs[legs["symbol"] == "BBB"]
    assert bbb_legs.groupby("arm").size().to_dict() == {"A": 2, "B": 2, "C": 2}


# ---------------------------------------------------------------------------
# Follow-up (2026-11-26): an option contract under main_pipeline never counts
# ---------------------------------------------------------------------------

def test_main_pipeline_option_contract_counts_nowhere(scenario):
    """The track record, the orchestrator's model count and Kelly agree: a
    paper option contract tagged main_pipeline is not a model trade. Before
    the follow-up the freeze count and ``_model_paper_closed_count`` counted
    it (Kelly's ``filter_model_trades`` already dropped it)."""
    import main_orchestrator
    from scripts.feature_freeze_status import collect_status
    from sizing.kelly import aggregate_kelly_lower_bound

    sc = scenario
    option = "HHH 2026-12-18 $10 C"
    sc.at(2026, 11, 25, 16, 0)
    sc.booked(PIPELINE, option, "buy", 1, 50.0, 0.65)
    sc.at(2026, 11, 25, 17, 0)
    sc.booked(PIPELINE, option, "sell", 1, 60.0, 0.65)
    closed = [t for t in _pipeline_closed(sc) if t["symbol"] == option]
    assert len(closed) == 1 and closed[0]["bridge_status"] == "excluded"

    assert collect_status()["closed_pipeline_trades"] == EXPECTED_FREEZE_COUNT
    assert main_orchestrator._model_paper_closed_count() == EXPECTED_FREEZE_COUNT
    _w, n_sample, n_all, _tag = aggregate_kelly_lower_bound(sc.trades_ledger(), fraction=0.5, cap=0.2)
    assert (n_sample, n_all) == (EXPECTED_KELLY_SAMPLE, EXPECTED_KELLY_ALL)


# ---------------------------------------------------------------------------
# Paper-sleeves ledger (2026-12, PR 2): sleeve trades on their own ledger
# ---------------------------------------------------------------------------

def test_sleeve_trades_on_the_sleeves_ledger_count_nowhere(scenario, monkeypatch):
    """After the switch the forward-test, module and rule-arm sleeves trade the
    separate paper-sleeves ledger. Their round trips there never reach the
    track record, the orchestrator's model count, the trades ledger or Kelly,
    and the main ledger still refuses a sleeve ENTRY (the switch guard)."""
    import main_orchestrator
    from execution import paper_sleeves_ledger as psl
    from scripts.feature_freeze_status import collect_status
    from settings import settings
    from sizing.kelly import aggregate_kelly_lower_bound

    sc = scenario
    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_ENABLED", True)
    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_SWITCH_DATE", "2026-11-26")
    sleeves = psl.open_sleeves_store()
    assert sleeves is not None
    trades_before = len(sc.trades_ledger())
    sc.at(2026, 11, 26, 15, 0)
    for i, sid in enumerate((sc.FT, sc.MOD, sc.ARM)):
        sym = "SPY" if sid == sc.FT else "KKK"
        assert sleeves.apply_fill(f"slv-{i}-b", sym, "buy", 2, 30.0, 0.1, strategy_id=sid)
        assert sleeves.apply_fill(f"slv-{i}-s", sym, "sell", 2, 33.0, 0.1, strategy_id=sid)
        # The switch guard: main refuses the same entry.
        assert not sc.store.apply_fill(f"main-{i}-b", sym, "buy", 2, 30.0, 0.1, strategy_id=sid)
    assert {t["bridge_status"] for t in sleeves.get_full_closed_trades()} == {"excluded"}

    assert collect_status()["closed_pipeline_trades"] == EXPECTED_FREEZE_COUNT
    assert main_orchestrator._model_paper_closed_count() == EXPECTED_FREEZE_COUNT
    assert len(sc.trades_ledger()) == trades_before
    _w, n_sample, n_all, _tag = aggregate_kelly_lower_bound(sc.trades_ledger(), fraction=0.5, cap=0.2)
    assert (n_sample, n_all) == (EXPECTED_KELLY_SAMPLE, EXPECTED_KELLY_ALL)
