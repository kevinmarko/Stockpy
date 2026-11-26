import pytest
import os
import tempfile
import pandas as pd
from datetime import datetime, timedelta
from transactions_store import TransactionsStore, Trade, _OfflineTransactionsStore

def test_transactions_store_crud():
    # Use an in-memory SQLite database for testing CRUD
    store = TransactionsStore(db_url="sqlite:///:memory:")
    
    # 1. Insert a new open trade
    entry_ts = datetime(2026, 6, 20, 10, 0, 0)
    trade_id = store.record_trade(
        symbol="AAPL",
        side="long",
        entry_ts=entry_ts,
        entry_price=180.5,
        shares=100.0,
        strategy="Momentum",
        notes="Test trade entry"
    )
    assert isinstance(trade_id, int)
    
    # Verify it is in open trades
    open_df = store.open_trades_df()
    assert len(open_df) == 1
    assert open_df.iloc[0]["symbol"] == "AAPL"
    assert open_df.iloc[0]["side"] == "long"
    assert open_df.iloc[0]["entry_price"] == 180.5
    assert open_df.iloc[0]["shares"] == 100.0
    assert open_df.iloc[0]["strategy"] == "Momentum"
    assert open_df.iloc[0]["exit_ts"] is None
    
    # Verify trade history is returned correctly
    hist_df = store.get_trade_history("AAPL")
    assert len(hist_df) == 1
    assert hist_df.iloc[0]["trade_id"] == trade_id
    
    # 2. Close the trade
    exit_ts = datetime(2026, 6, 22, 16, 0, 0)
    store.close_trade(trade_id, exit_ts=exit_ts, exit_price=190.2)
    
    # Verify open trades is now empty
    open_df = store.open_trades_df()
    assert len(open_df) == 0
    
    # Verify closed trades has the closed trade
    closed_df = store.closed_trades_df()
    assert len(closed_df) == 1
    assert closed_df.iloc[0]["symbol"] == "AAPL"
    assert closed_df.iloc[0]["exit_price"] == 190.2
    assert closed_df.iloc[0]["exit_ts"] is not None


# ---------------------------------------------------------------------------
# readonly=True -- a DATABASE-LEVEL read-only TransactionsStore (distinct from
# _OfflineTransactionsStore below, which is a construction-failure fallback).
# ---------------------------------------------------------------------------

def test_readonly_store_reads_data_written_by_a_write_mode_store(tmp_path):
    db_url = f"sqlite:///{tmp_path / 't.db'}"
    writer = TransactionsStore(db_url=db_url)
    writer.record_trade(
        symbol="AAPL", side="long", entry_ts=datetime(2026, 6, 20), entry_price=180.5, shares=100.0,
    )

    reader = TransactionsStore(db_url=db_url, readonly=True)
    assert len(reader.open_trades_df()) == 1
    assert reader.open_trades_df().iloc[0]["symbol"] == "AAPL"


def test_readonly_store_write_methods_raise_rather_than_fabricate_success(tmp_path):
    """CONSTRAINT #4: mirrors _OfflineTransactionsStore's contract -- a
    readonly instance must not silently no-op a write."""
    db_url = f"sqlite:///{tmp_path / 't.db'}"
    TransactionsStore(db_url=db_url)  # write-mode: creates the schema first
    reader = TransactionsStore(db_url=db_url, readonly=True)
    with pytest.raises(Exception):
        reader.record_trade(symbol="AAPL", side="long", entry_ts=datetime.now(), entry_price=1.0, shares=1.0)


def test_readonly_store_does_not_write_on_a_blocked_write_attempt(tmp_path):
    """The blocked write must not have partially landed."""
    db_url = f"sqlite:///{tmp_path / 't.db'}"
    TransactionsStore(db_url=db_url)
    reader = TransactionsStore(db_url=db_url, readonly=True)
    try:
        reader.record_trade(symbol="MSFT", side="long", entry_ts=datetime.now(), entry_price=1.0, shares=1.0)
    except Exception:
        pass
    writer = TransactionsStore(db_url=db_url)
    assert writer.get_trade_history("MSFT").empty


def test_readonly_store_degrades_to_empty_df_on_missing_table(tmp_path):
    """No prior write-mode store has ever run -> the `trades` table doesn't
    exist. A readonly instance must degrade to an empty DataFrame, never crash
    (CONSTRAINT #6) -- unlike write mode, which always creates the table first."""
    db_path = tmp_path / "never_written.db"
    db_path.touch()
    reader = TransactionsStore(db_url=f"sqlite:///{db_path}", readonly=True)
    for df in (reader.open_trades_df(), reader.closed_trades_df(), reader.get_trade_history("AAPL")):
        assert isinstance(df, pd.DataFrame)
        assert df.empty


def test_readonly_store_construction_skips_ddl(tmp_path, monkeypatch):
    """readonly=True must not call Base.metadata.create_all / ALTER TABLE --
    both are writes a read-only engine would reject anyway."""
    import transactions_store as ts_module

    calls = []
    monkeypatch.setattr(
        ts_module.Base.metadata, "create_all",
        lambda *a, **k: calls.append("create_all"),
    )
    TransactionsStore(db_url=f"sqlite:///{tmp_path / 't.db'}", readonly=True)
    assert calls == []


# ---------------------------------------------------------------------------
# _OfflineTransactionsStore -- the read-only stub used when the configured
# DB backend (e.g. a Postgres DATABASE_URL) is unreachable.
# ---------------------------------------------------------------------------

def test_offline_store_read_methods_return_empty_frames():
    store = _OfflineTransactionsStore()
    for df in (store.open_trades_df(), store.closed_trades_df(), store.get_trade_history("AAPL")):
        assert isinstance(df, pd.DataFrame)
        assert df.empty


def test_offline_store_closed_trades_df_is_compatible_with_kelly_sizing():
    """The empty frame must satisfy sizing.kelly's "no history" contract,
    not raise, so a DB outage degrades to the vol-target fallback rather
    than propagating out of evaluate_security()."""
    from sizing.kelly import estimate_win_rate_and_payoff

    store = _OfflineTransactionsStore()
    p, b, n_trades = estimate_win_rate_and_payoff(store.closed_trades_df())
    assert n_trades == 0
    assert p != p and b != b  # NaN != NaN


def test_offline_store_write_methods_raise_rather_than_fabricate_success():
    """CONSTRAINT #4: a trade that was never actually persisted must not be
    silently reported as recorded/closed."""
    store = _OfflineTransactionsStore()
    with pytest.raises(RuntimeError):
        store.record_trade(symbol="AAPL", side="long", entry_ts=datetime.now(), entry_price=1.0, shares=1.0)
    with pytest.raises(RuntimeError):
        store.close_trade(1, exit_ts=datetime.now(), exit_price=1.0)


def test_get_transactions_store_degrades_on_construction_failure(monkeypatch):
    """engine.advisory._get_transactions_store() must not propagate a DB
    connectivity failure -- it should log once and cache an offline stub so
    every symbol in the universe doesn't retry-storm the failing host."""
    import engine.advisory as advisory

    monkeypatch.setattr(advisory, "_TRANSACTIONS_STORE", None)

    def _boom(*args, **kwargs):
        raise ConnectionError("could not translate host name to address")

    monkeypatch.setattr(advisory, "TransactionsStore", _boom)
    monkeypatch.setattr(advisory, "_TransactionsStore_orig", _boom)

    store = advisory._get_transactions_store()
    assert isinstance(store, _OfflineTransactionsStore)
    # Second call must reuse the cached stub, not call the broken constructor again.
    assert advisory._get_transactions_store() is store


def test_strategy_engine_transactions_store_property_degrades_on_construction_failure(monkeypatch):
    """StrategyEngine.transactions_store must not propagate a DB connectivity
    failure out of the lazy-construction property."""
    import strategy_engine as se_module
    from strategy_engine import StrategyEngine

    def _boom(*args, **kwargs):
        raise ConnectionError("could not translate host name to address")

    monkeypatch.setattr("transactions_store.TransactionsStore", _boom)

    engine = StrategyEngine()
    store = engine.transactions_store
    assert isinstance(store, _OfflineTransactionsStore)
    assert engine.transactions_store is store  # cached, not reconstructed


# ---------------------------------------------------------------------------
# get_trade_histories_batch -- regression pins for two code-review findings:
# (1) a non-string/NaN symbol in the input list must never raise, including
#     from the except-fallback branch itself; (2) get_trade_history() and
#     get_trade_histories_batch() must never be able to drift, since the
#     former is now a thin wrapper over the latter.
# ---------------------------------------------------------------------------

def test_batch_skips_non_string_symbols_without_raising(tmp_path):
    db_url = f"sqlite:///{tmp_path / 't.db'}"
    store = TransactionsStore(db_url=db_url)
    store.record_trade(
        symbol="AAPL", side="long", entry_ts=datetime(2026, 6, 20), entry_price=180.5, shares=100.0,
    )

    result = store.get_trade_histories_batch(["AAPL", float("nan"), None, "", "  "])
    assert len(result["AAPL"]) == 1
    assert "nan" not in result  # never crashed building the normalized key set


def test_batch_except_fallback_also_skips_non_string_symbols(tmp_path, monkeypatch):
    """Forces the except branch (a broken query) and confirms the fallback
    dict comprehension -- which used to repeat the same unguarded .upper()
    call -- degrades instead of raising a second AttributeError."""
    db_url = f"sqlite:///{tmp_path / 't.db'}"
    store = TransactionsStore(db_url=db_url)

    monkeypatch.setattr(store, "engine", None)  # pd.read_sql will raise on a None engine
    result = store.get_trade_histories_batch(["AAPL", float("nan"), None])
    assert set(result.keys()) == {"AAPL"}
    assert result["AAPL"].empty


def test_get_trade_history_delegates_to_batch_and_stays_consistent(tmp_path):
    """get_trade_history(s) and get_trade_histories_batch([s])[s] must always
    agree -- true by construction now that the former delegates to the
    latter, closing the "two independently-maintained queries" drift risk."""
    db_url = f"sqlite:///{tmp_path / 't.db'}"
    store = TransactionsStore(db_url=db_url)
    store.record_trade(
        symbol="msft", side="long", entry_ts=datetime(2026, 6, 20), entry_price=300.0, shares=10.0,
    )

    single = store.get_trade_history("MSFT")
    batch = store.get_trade_histories_batch(["MSFT"])["MSFT"]
    assert len(single) == len(batch) == 1
    assert single.iloc[0]["trade_id"] == batch.iloc[0]["trade_id"]


def test_offline_store_batch_skips_non_string_symbols():
    store = _OfflineTransactionsStore()
    result = store.get_trade_histories_batch(["AAPL", float("nan"), None, ""])
    assert set(result.keys()) == {"AAPL"}
    assert result["AAPL"].empty


@pytest.mark.parametrize("bad", [0.0, -1.0, float("nan"), float("inf"), None, "abc"])
def test_record_trade_refuses_unusable_entry_price(bad):
    # The trades ledger feeds production Kelly sizing: one entry_price of 0
    # turned a return into +inf and sized every buy at the Kelly cap.
    store = TransactionsStore(db_url="sqlite:///:memory:")
    with pytest.raises(ValueError, match="entry_price"):
        store.record_trade(symbol="AAPL", side="long", entry_ts=datetime(2026, 6, 20),
                           entry_price=bad, shares=1.0)
    assert store.open_trades_df().empty and store.closed_trades_df().empty


@pytest.mark.parametrize("bad", [0.0, -1.0, float("nan"), float("inf")])
def test_close_trade_refuses_unusable_exit_price(bad):
    store = TransactionsStore(db_url="sqlite:///:memory:")
    tid = store.record_trade(symbol="AAPL", side="long", entry_ts=datetime(2026, 6, 20),
                             entry_price=100.0, shares=1.0)
    with pytest.raises(ValueError, match="exit_price"):
        store.close_trade(tid, exit_ts=datetime(2026, 6, 21), exit_price=bad)
    assert len(store.open_trades_df()) == 1  # still open, nothing written


class TestCorrectSplitRebookedEntry:
    """The one sanctioned rewrite of a trades row (late stock split re-booking,
    operator decision 2026-11-26): entry_price only, audited, refused unless
    the row is exactly the expected one."""

    def _store(self):
        url = "sqlite:///" + os.path.join(tempfile.mkdtemp(prefix="tx_corr_"), "t.db")
        store = TransactionsStore(db_url=url)
        tid = store.record_trade("X", "long", datetime(2026, 1, 5), 100.0, 40.0, strategy="main_pipeline")
        store.close_trade(tid, datetime(2026, 3, 2), 25.0)
        other = store.record_trade("Y", "long", datetime(2026, 1, 5), 50.0, 10.0, strategy="main_pipeline")
        store.close_trade(other, datetime(2026, 2, 2), 55.0)
        return store, tid

    def _audit(self, store):
        from sqlalchemy import text
        with store.engine.connect() as c:
            return [dict(r._mapping) for r in c.execute(text("SELECT * FROM trade_corrections"))]

    def test_rewrites_entry_price_only_and_audits(self):
        store, tid = self._store()
        before = store.closed_trades_df().set_index("trade_id")
        store.correct_split_rebooked_entry(tid, symbol="x", shares=40.0, expected_old_entry=100.0,
                                           new_entry=25.0, reason="late split X")
        after = store.closed_trades_df().set_index("trade_id")
        assert after.loc[tid, "entry_price"] == 25.0
        pd.testing.assert_frame_equal(after.drop(columns="entry_price"), before.drop(columns="entry_price"))
        assert after.drop(index=tid).equals(before.drop(index=tid))
        audit = self._audit(store)
        assert [(a["trade_id"], a["field"], a["old_value"], a["new_value"], a["reason"]) for a in audit] == \
            [(tid, "entry_price", 100.0, 25.0, "late split X")]

    @pytest.mark.parametrize("kw, msg", [
        (dict(symbol="Z"), "is X, not Z"),
        (dict(shares=41.0), "shares"),
        (dict(expected_old_entry=99.0), "already corrected"),
        (dict(new_entry=0.0), "finite number > 0"),
        (dict(new_entry=float("nan")), "finite number > 0"),
        (dict(reason=" "), "reason"),
    ])
    def test_refuses_a_row_that_is_not_the_expected_one(self, kw, msg):
        store, tid = self._store()
        args = dict(symbol="X", shares=40.0, expected_old_entry=100.0, new_entry=25.0, reason="r")
        args.update(kw)
        before = store.closed_trades_df()
        with pytest.raises(ValueError, match=msg):
            store.correct_split_rebooked_entry(tid, **args)
        pd.testing.assert_frame_equal(store.closed_trades_df(), before)
        assert self._audit(store) == []

    def test_refuses_open_unknown_and_a_second_correction(self):
        store, tid = self._store()
        open_id = store.record_trade("X", "long", datetime(2026, 1, 5), 100.0, 40.0)
        with pytest.raises(ValueError, match="still open"):
            store.correct_split_rebooked_entry(open_id, symbol="X", shares=40.0, expected_old_entry=100.0,
                                               new_entry=25.0, reason="r")
        with pytest.raises(ValueError, match="not found"):
            store.correct_split_rebooked_entry(9999, symbol="X", shares=40.0, expected_old_entry=100.0,
                                               new_entry=25.0, reason="r")
        store.correct_split_rebooked_entry(tid, symbol="X", shares=40.0, expected_old_entry=100.0,
                                           new_entry=25.0, reason="r")
        with pytest.raises(ValueError, match="already corrected"):
            store.correct_split_rebooked_entry(tid, symbol="X", shares=40.0, expected_old_entry=100.0,
                                               new_entry=6.25, reason="r")
        assert len(self._audit(store)) == 1

    def test_readonly_and_offline_refuse(self):
        store, tid = self._store()
        ro = TransactionsStore(db_url=str(store.engine.url), readonly=True)
        with pytest.raises(RuntimeError):
            ro.correct_split_rebooked_entry(tid, symbol="X", shares=40.0, expected_old_entry=100.0,
                                            new_entry=25.0, reason="r")
        with pytest.raises(RuntimeError):
            _OfflineTransactionsStore().correct_split_rebooked_entry(tid)

    def test_oversell_rebooking_rewrites_shares_and_exit_and_audits_each(self):
        store, tid = self._store()
        store.correct_split_rebooked_entry(tid, symbol="X", shares=40.0, expected_old_entry=100.0,
                                           new_entry=25.0, new_shares=4.0, new_exit=30.0, reason="r")
        row = store.closed_trades_df().set_index("trade_id").loc[tid]
        assert (row["entry_price"], row["shares"], row["exit_price"]) == (25.0, 4.0, 30.0)
        assert sorted(a["field"] for a in self._audit(store)) == ["entry_price", "exit_price", "shares"]

    def test_entry_ts_and_partial_marker_are_audited(self):
        from execution.model_trade_policy import PARTIAL_CLOSE_NOTE, is_partial_close
        from sqlalchemy import text

        store, tid = self._store()
        with store.engine.begin() as c:
            c.execute(text("UPDATE trades SET notes = 'Paper bridge, reason: stop' WHERE trade_id = :t"),
                      {"t": tid})
        store.correct_split_rebooked_entry(tid, symbol="X", shares=40.0, expected_old_entry=100.0,
                                           new_entry=25.0, new_entry_ts=datetime(2026, 1, 1, 15),
                                           partial=True, reason="r")
        row = store.closed_trades_df().set_index("trade_id").loc[tid]
        assert row["notes"] == f"{PARTIAL_CLOSE_NOTE}, reason: stop" and is_partial_close(dict(row))
        assert pd.Timestamp(row["entry_ts"]) == pd.Timestamp("2026-01-01 15:00")
        fields = sorted(a["field"] for a in self._audit(store))
        assert fields == ["entry_price", "entry_ts", "notes"]
        assert "added" in next(a["reason"] for a in self._audit(store) if a["field"] == "notes")
