"""Batch review #4 (2026-11-26): every reader counts a position round trip once.

Findings fixed (.claude/round_trip_count_readers_walkthrough.md):
1. ``pilots/paper_outcomes.py`` (GET /pilots/paper-outcomes, the Experiments
   leaderboard's rate metrics) and ``observability/trade_postmortem.py``
   counted ``paper_closed_trades`` per ROW: a position exited over three
   participation-capped fills was three trades there and one in the freeze
   count, the probe gate and Kelly. They now merge round trips, apply an
   operator exclusion to the whole round trip and drop main_pipeline option
   contracts, as the freeze count does. The Experiments detail's exclusion is
   per round trip too.
2. ``main_orchestrator._model_paper_closed_count`` subtracted an excluded
   option contract twice.
3. The count runs off the event loop (``test_execute_broker_orders.py``).
"""
import random

import pytest
from sqlalchemy import inspect, text

from execution import model_trade_policy as mtp

PIPE = "main_pipeline"
SLEEVE = "module/momentum"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    # Every fill passes: no quote-age or volume gate (the store is driven directly).
    monkeypatch.setattr("settings.settings.PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 0.0, raising=False)
    monkeypatch.setattr("settings.settings.KELLY_SAMPLE_START_DATE", "", raising=False)


def _three_slice_exit(store, sym="THIN", sid=PIPE):
    """90 sh bought at 10, sold 30 at a time (two partial closes, then the final)."""
    assert store.apply_fill(f"{sid}-b-{sym}", sym, "buy", 90.0, 10.0, strategy_id=sid)
    assert store.apply_fill(f"{sid}-s1-{sym}", sym, "sell", 30.0, 11.0, strategy_id=sid,
                            status="partially_filled", ordered_qty=90.0)
    assert store.apply_fill(f"{sid}-s2-{sym}", sym, "sell", 30.0, 11.0, strategy_id=sid,
                            status="partially_filled", ordered_qty=60.0)
    assert store.apply_fill(f"{sid}-s3-{sym}", sym, "sell", 30.0, 11.0, strategy_id=sid)
    rows = sorted((t for t in store.get_full_closed_trades(limit=1000)
                   if t["symbol"] == sym and t["strategy_id"] == sid), key=lambda t: t["trade_id"])
    assert len(rows) == 3 and [bool(t["partial_close"]) for t in rows] == [True, True, False]
    return rows


def _one_close(store, sym, sid=PIPE, px=11.0):
    assert store.apply_fill(f"{sid}-b-{sym}", sym, "buy", 10.0, 10.0, strategy_id=sid)
    assert store.apply_fill(f"{sid}-s-{sym}", sym, "sell", 10.0, px, strategy_id=sid)


def _clone_as_option(store, trade_id, option_symbol):
    """A copy of a closed row under an option-contract symbol (main_pipeline
    books equities only, so a test writes one directly). Returns its trade_id."""
    cols = [c["name"] for c in inspect(store.engine).get_columns("paper_closed_trades")]
    copy = [c for c in cols if c not in ("trade_id", "symbol")]
    with store.engine.begin() as conn:
        conn.execute(text(
            f"INSERT INTO paper_closed_trades (symbol, {', '.join(copy)}) "  # nosec B608 -- test
            f"SELECT :sym, {', '.join(copy)} FROM paper_closed_trades WHERE trade_id = :tid"),
            {"sym": option_symbol, "tid": trade_id})
        return conn.execute(text("SELECT MAX(trade_id) FROM paper_closed_trades")).scalar()


def _outcomes_row(sid, store):
    from pilots.paper_outcomes import compute_paper_outcomes

    out = compute_paper_outcomes(db_url=store.engine.url.render_as_string(hide_password=False),
                                 include_kelly_pace=False)
    assert out.get("error") is None, out.get("error")
    return next((r for r in out["strategies"] if r["strategy_id"] == sid), None)


# ---------------------------------------------------------------------------
# 1. paper_outcomes
# ---------------------------------------------------------------------------

def test_paper_outcomes_counts_a_three_slice_exit_once_for_pipeline_and_sleeves():
    from data.paper_account_store import PaperAccountStore

    store = PaperAccountStore()  # conftest: temp DB
    _three_slice_exit(store, "THIN", PIPE)
    _three_slice_exit(store, "THIN", SLEEVE)
    for sid in (PIPE, SLEEVE):
        row = _outcomes_row(sid, store)
        assert row["n_closed"] == 1, (sid, row)  # was 3: one trade per close row
        assert row["total_realized_pnl"] == pytest.approx(
            sum(t["realized_pnl"] for t in store.get_full_closed_trades(limit=100)
                if t["strategy_id"] == sid))


def test_paper_outcomes_win_rate_weights_a_round_trip_once():
    from data.paper_account_store import PaperAccountStore

    store = PaperAccountStore()
    _three_slice_exit(store, "WIN", PIPE)         # one winning round trip, three closes
    for i in range(4):                            # four losing single-close trades
        _one_close(store, f"L{i}", PIPE, px=9.0)
    row = _outcomes_row(PIPE, store)
    assert row["n_closed"] == 5
    assert row["win_rate"] == pytest.approx(1 / 5)   # per row it was 3/7


def test_paper_outcomes_exclusion_covers_the_whole_round_trip(monkeypatch):
    from data.paper_account_store import PaperAccountStore

    store = PaperAccountStore()
    thin = _three_slice_exit(store, "THIN", PIPE)
    _one_close(store, "FULL", PIPE)
    partial = thin[0]
    monkeypatch.setitem(mtp.EXCLUDED_TRADES,
                        (partial["trade_id"], "THIN", str(partial["entry_ts"])), "test exclusion")
    row = _outcomes_row(PIPE, store)
    assert row["n_closed"] == 1                   # FULL only; was 3 (THIN's other closes kept)
    assert row["excluded"] == 1                   # one round trip, not one row
    assert row["total_realized_pnl"] == pytest.approx(10.0)


def test_paper_outcomes_drops_pipeline_option_contracts():
    from data.paper_account_store import PaperAccountStore

    store = PaperAccountStore()
    _one_close(store, "FULL", PIPE)
    tid = next(t["trade_id"] for t in store.get_full_closed_trades(limit=10))
    _clone_as_option(store, tid, "FULL 2026-12-18 $200 C")
    row = _outcomes_row(PIPE, store)
    assert row["n_closed"] == 1
    assert row["option_contracts_dropped"] == 1


# ---------------------------------------------------------------------------
# 2. freeze == probe gate == paper_outcomes, randomized (incl. excluded options)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("seed", range(12))
def test_freeze_probe_and_outcomes_counts_agree(monkeypatch, seed):
    import main_orchestrator as mo
    import scripts.feature_freeze_status as ffs
    from data.paper_account_store import PaperAccountStore

    rng = random.Random(seed)
    store = PaperAccountStore()
    for i in range(rng.randint(2, 6)):
        if rng.random() < 0.5:
            _three_slice_exit(store, f"P{i}", PIPE)
        else:
            _one_close(store, f"P{i}", PIPE, px=rng.choice([9.0, 11.0]))
    closed = store.get_full_closed_trades(limit=1000)
    for t in rng.sample(closed, k=rng.randint(0, 2)):
        oid = _clone_as_option(store, t["trade_id"], f"{t['symbol']} 2026-12-18 $200 C")
        if rng.random() < 0.7:  # the finding-2 case: an EXCLUDED option contract
            monkeypatch.setitem(mtp.EXCLUDED_TRADES,
                                (oid, f"{t['symbol']} 2026-12-18 $200 C", str(t["entry_ts"])), "opt")
    for t in rng.sample(closed, k=rng.randint(0, 2)):
        monkeypatch.setitem(mtp.EXCLUDED_TRADES, (t["trade_id"], t["symbol"], str(t["entry_ts"])), "x")

    closed = store.get_full_closed_trades(limit=1000)
    freeze = ffs.summarize(closed, [])["closed_pipeline_trades"]
    row = _outcomes_row(PIPE, store)
    assert mo._model_paper_closed_count() == freeze
    assert (row["n_closed"] if row else 0) == freeze


def _mark_unverified(store, trade, resolved=False):
    """An unverified-close marker (paper_trade_exclusions), as the late-split
    replay writes one for a close it cannot match; ``resolved`` = the operator
    resolved it (it counts again)."""
    with store.engine.begin() as c:
        c.execute(text(
            "INSERT INTO paper_trade_exclusions (trade_id, symbol, strategy_id, side, entry_ts, reason, "
            "source, created_at, resolved_at, resolution) VALUES (:t, :sym, :sid, 'buy', NULL, "
            ":reason, 'test', '2026-11-26 12:00:00', :res, :resn)"),
            {"t": trade["trade_id"], "sym": trade["symbol"], "sid": trade["strategy_id"],
             "reason": f"unverified close {trade['trade_id']}",
             "res": "2026-11-26 13:00:00" if resolved else None, "resn": "ok" if resolved else None})


@pytest.mark.parametrize("seed", range(12))
def test_freeze_probe_outcomes_and_kelly_agree_with_unverified_closes(monkeypatch, seed):
    """2026-11-26 (.claude/paper_split_fee_refund_oversell_exclusion_*): an
    unresolved unverified-close marker excludes its round trip from the freeze
    count, the probe gate, paper_outcomes AND Kelly alike; a resolved one
    excludes nothing. Randomized with operator exclusions on top."""
    import main_orchestrator as mo
    import scripts.feature_freeze_status as ffs
    from data.paper_account_store import PaperAccountStore
    from sizing.kelly import _per_strategy_model_sample

    monkeypatch.setattr("settings.settings.PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True, raising=False)
    rng = random.Random(1000 + seed)
    store = PaperAccountStore()
    for i in range(rng.randint(2, 6)):
        if rng.random() < 0.5:
            _three_slice_exit(store, f"P{i}", PIPE)
        else:
            _one_close(store, f"P{i}", PIPE, px=rng.choice([9.0, 11.0]))
    _one_close(store, "SLV", SLEEVE)   # a sleeve close: never counted, marked or not
    closed = store.get_full_closed_trades(limit=1000)
    for t in rng.sample(closed, k=rng.randint(1, 3)):
        _mark_unverified(store, t, resolved=rng.random() < 0.3)
    pipe = [t for t in closed if t["strategy_id"] == PIPE]
    for t in rng.sample(pipe, k=rng.randint(0, 1)):
        monkeypatch.setitem(mtp.EXCLUDED_TRADES, (t["trade_id"], t["symbol"], str(t["entry_ts"])), "x")

    closed = store.get_full_closed_trades(limit=1000)
    freeze = ffs.summarize(closed, [])["closed_pipeline_trades"]
    row = _outcomes_row(PIPE, store)
    kelly = _per_strategy_model_sample(store._transactions_store.closed_trades_df(), PIPE)
    assert mo._model_paper_closed_count() == freeze
    assert (row["n_closed"] if row else 0) == freeze
    assert len(kelly) == freeze
    # The expected count from first principles: round trips with no excluded close.
    excluded_ids = {t["trade_id"] for t in closed if mtp.row_exclusion_reason(t) is not None}
    trips: dict = {}
    for t in (t for t in closed if t["strategy_id"] == PIPE):
        trips.setdefault((t["symbol"], t["entry_ts"]), set()).add(t["trade_id"])
    assert freeze == sum(1 for ids in trips.values() if not ids & excluded_ids)


def test_probe_count_subtracts_an_excluded_option_contract_once(monkeypatch):
    import main_orchestrator as mo
    from data.paper_account_store import PaperAccountStore

    store = PaperAccountStore()
    _one_close(store, "A", PIPE)
    _one_close(store, "B", PIPE)
    t = next(t for t in store.get_full_closed_trades(limit=10) if t["symbol"] == "A")
    oid = _clone_as_option(store, t["trade_id"], "A 2026-12-18 $200 C")
    monkeypatch.setitem(mtp.EXCLUDED_TRADES, (oid, "A 2026-12-18 $200 C", str(t["entry_ts"])), "opt")
    assert mo._model_paper_closed_count() == 2  # was 1: the option close subtracted twice


# ---------------------------------------------------------------------------
# 3. trade post-mortem
# ---------------------------------------------------------------------------

def _postmortem(tmp_path, store):
    from observability.trade_postmortem import collect

    return collect(store=store, output_dir=tmp_path, log_dir=tmp_path)


def test_postmortem_aggregates_one_trade_per_round_trip(tmp_path):
    from data.paper_account_store import PaperAccountStore

    store = PaperAccountStore()
    thin = _three_slice_exit(store, "THIN", PIPE)
    _one_close(store, "FULL", PIPE)
    rep = _postmortem(tmp_path, store)
    assert len(rep["trades"]) == 4                 # each close still listed
    assert rep["n_closed_trades_in_scope"] == 4
    assert rep["n_round_trips_in_scope"] == 2
    overall = rep["aggregate"]["overall"]
    assert overall["n"] == 2                       # was 4
    assert overall["total_pnl"] == pytest.approx(sum(t["realized_pnl"] for t in thin) + 10.0)
    # The round trip's own % is on its whole entry notional (90 sh x 10).
    pct = {round(p, 9) for p in [r["pnl_pct_on_entry_notional"] for r in rep["trades"]]}
    assert overall["mean_pnl_pct_on_entry_notional"] == pytest.approx(
        (sum(t["realized_pnl"] for t in thin) / 900.0 + 10.0 / 100.0) / 2)
    assert pct  # per-close rows keep their own %
    # One entry, one clump count (it was 3 for the THIN entry day).
    day = rep["trades"][0]["entry_day_et"]
    assert rep["trades"][0]["entries_same_day"] == 2 and day


def test_postmortem_exclusion_covers_the_round_trip_and_options(tmp_path, monkeypatch):
    from data.paper_account_store import PaperAccountStore
    from observability.trade_postmortem import OPTION_EXCLUSION

    store = PaperAccountStore()
    thin = _three_slice_exit(store, "THIN", PIPE)
    _one_close(store, "FULL", PIPE)
    full = next(t for t in store.get_full_closed_trades(limit=10) if t["symbol"] == "FULL")
    _clone_as_option(store, full["trade_id"], "FULL 2026-12-18 $200 C")
    monkeypatch.setitem(mtp.EXCLUDED_TRADES,
                        (thin[0]["trade_id"], "THIN", str(thin[0]["entry_ts"])), "test exclusion")
    rep = _postmortem(tmp_path, store)
    by_id = {t["trade_id"]: t for t in rep["trades"]}
    assert all(by_id[t["trade_id"]]["excluded"] for t in thin)
    assert by_id[thin[1]["trade_id"]]["exclusion_reason"] == "test exclusion (same position round trip)"
    opt = next(t for t in rep["trades"] if " " in t["symbol"])
    assert opt["excluded"] and opt["exclusion_reason"] == OPTION_EXCLUSION
    assert rep["aggregate"]["overall"]["n"] == 1   # FULL only
    assert rep["aggregate"]["overall"]["total_pnl"] == pytest.approx(10.0)


# ---------------------------------------------------------------------------
# 4. Experiments detail
# ---------------------------------------------------------------------------

def test_experiments_detail_excludes_the_whole_round_trip(monkeypatch):
    import pilots.experiments as ex
    from data.paper_account_store import PaperAccountStore

    store = PaperAccountStore()
    thin = _three_slice_exit(store, "THIN", PIPE)
    _one_close(store, "FULL", PIPE)
    monkeypatch.setitem(mtp.EXCLUDED_TRADES,
                        (thin[0]["trade_id"], "THIN", str(thin[0]["entry_ts"])), "test exclusion")
    monkeypatch.setattr(ex, "_load_readiness", lambda: {})
    d = ex.compute_experiment_detail(PIPE)
    assert [t["symbol"] for t in d["trades"]] == ["FULL"]  # was FULL + THIN's two later closes
    assert "3 operator-excluded close(s)" in d["reason"]


# ---------------------------------------------------------------------------
# 5. Batch review #5 follow-ups
# ---------------------------------------------------------------------------

def _spread_exits(store, rows, days):
    with store.engine.begin() as c:
        for t, d in zip(rows, days):
            c.execute(text("UPDATE paper_closed_trades SET exit_ts = :d WHERE trade_id = :i"),
                      {"d": d, "i": t["trade_id"]})


def test_since_window_never_splits_an_excluded_round_trip(monkeypatch):
    # The SQL ``exit_ts >= since`` cut ran before the merge: with the partial
    # closes before the window, the excluded round trip's final close was
    # counted (n_closed 2, P&L 40 instead of 1 and 10).
    from data.paper_account_store import PaperAccountStore
    from pilots.paper_outcomes import compute_paper_outcomes

    store = PaperAccountStore()
    thin = _three_slice_exit(store, "THIN", PIPE)
    _one_close(store, "FULL", PIPE)
    _spread_exits(store, thin, ("2026-11-20 15:00:00", "2026-11-21 15:00:00", "2026-11-25 15:00:00"))
    with store.engine.begin() as c:
        c.execute(text("UPDATE paper_closed_trades SET exit_ts = '2026-11-25 16:00:00' WHERE symbol = 'FULL'"))
    monkeypatch.setitem(mtp.EXCLUDED_TRADES,
                        (thin[0]["trade_id"], "THIN", str(thin[0]["entry_ts"])), "test exclusion")
    url = store.engine.url.render_as_string(hide_password=False)
    out = compute_paper_outcomes(since="2026-11-24", db_url=url, include_kelly_pace=False)
    row = next(r for r in out["strategies"] if r["strategy_id"] == PIPE)
    assert row["n_closed"] == 1 and row["excluded"] == 1
    assert row["total_realized_pnl"] == pytest.approx(10.0)


def test_since_window_keeps_a_round_trip_whole_by_its_final_close():
    from data.paper_account_store import PaperAccountStore
    from pilots.paper_outcomes import compute_paper_outcomes

    store = PaperAccountStore()
    thin = _three_slice_exit(store, "THIN", PIPE)
    _spread_exits(store, thin, ("2026-11-20 15:00:00", "2026-11-21 15:00:00", "2026-11-25 15:00:00"))
    url = store.engine.url.render_as_string(hide_password=False)
    row = next(r for r in compute_paper_outcomes(since="2026-11-24", db_url=url,
                                                 include_kelly_pace=False)["strategies"]
               if r["strategy_id"] == PIPE)
    assert row["n_closed"] == 1
    assert row["total_realized_pnl"] == pytest.approx(sum(t["realized_pnl"] for t in thin))
    # A window after the final close holds nothing of it.
    later = compute_paper_outcomes(since="2026-11-26", db_url=url, include_kelly_pace=False)
    assert not [r for r in later["strategies"] if r["strategy_id"] == PIPE]


def test_store_round_trip_stats_count_a_trimmed_position_once():
    from data.paper_account_store import PaperAccountStore

    store = PaperAccountStore()
    _three_slice_exit(store, "THIN", SLEEVE)
    _one_close(store, "LOSS", SLEEVE, px=9.0)
    rows = store.closed_trade_stats_by_strategy([SLEEVE])[SLEEVE]
    rt = store.closed_round_trip_stats_by_strategy([SLEEVE])[SLEEVE]
    assert rows["n"] == 4 and rt == {"n": 2, "wins": 1}


def test_forward_tests_screen_counts_round_trips(tmp_path):
    from data.paper_account_store import PaperAccountStore
    from execution.forward_test_ids import all_sleeves
    from pilots.forward_tests import forward_test_rows

    sid = all_sleeves()[0][0]
    store = PaperAccountStore()
    _three_slice_exit(store, "SPY", sid)  # a sleeve's trims, then the final exit
    out = forward_test_rows(output_dir=tmp_path, store=store)
    row = next(r for r in out["sleeves"] if r["strategy_id"] == sid)
    assert row["closed_trades"] == 1 and row["wins"] == 1  # was 3 and 3
    assert row["realized_pnl"] == pytest.approx(90.0)


def test_experiments_lab_rows_read_round_trip_counts(monkeypatch):
    import pilots.experiments as ex

    calls = []

    class _LabStore:
        engine = None

        def closed_round_trip_stats_by_strategy(self, ids):
            calls.append(list(ids))
            return {"lab/g/a": {"n": 1, "wins": 1}}

        def closed_trade_stats_by_strategy(self, ids):  # pragma: no cover - must not be used
            raise AssertionError("lab rows must count round trips, not close rows")

        def open_positions_by_strategy(self, ids):
            return {}

        def release(self):
            pass

    import execution.paper_lab_ledger as pll
    monkeypatch.setattr(pll, "lab_status", lambda now=None: {"available": True})
    monkeypatch.setattr(pll, "open_lab_store", lambda **_kw: _LabStore())
    monkeypatch.setattr(ex, "_distinct_strategy_ids", lambda engine: ["lab/g/a"])
    lab = ex._load_lab()
    assert calls == [["lab/g/a"]]
    assert ex._lab_rows(lab, 5)[0]["n_closed"] == 1
