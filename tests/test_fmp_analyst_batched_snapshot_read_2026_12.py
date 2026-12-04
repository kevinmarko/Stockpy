"""The final analyst snapshot read is one batched query, not one per symbol.

Batch review 22 finding br006 (``docs/known_issues/batch_review_22_fixes_2026_12.md``):
``_apply_fmp_analyst`` ended with ``store.get_analyst_snapshot(sym)`` for every
symbol (~260 locked SQLite queries) on every cycle, even when nothing was
fetched. The read is now ``HistoricalStore.analyst_latest_snapshots`` (one query
per 500 symbols), taken after the cycle's upserts, with a per-symbol fallback
when the batch is unusable (CONSTRAINT #6).

Store tests use a real temp-file ``HistoricalStore`` (never the live DB); step
tests use either that store or a counting in-memory fake. No network.
"""
from __future__ import annotations

import copy
import sqlite3
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pandas as pd
import pytest

from data.historical_store import HistoricalStore
from pipeline import production_steps
from pipeline.production_steps import _apply_fmp_analyst, _read_final_analyst_snapshots
from settings import settings


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_ago(**kw) -> str:
    return (_now() - timedelta(**kw)).isoformat()


def _day(days_ago: int) -> str:
    return (_now() - timedelta(days=days_ago)).date().isoformat()


@pytest.fixture(autouse=True)
def _analyst_settings(monkeypatch):
    monkeypatch.setattr(settings, "FMP_ANALYST_ENABLED", True)
    monkeypatch.setattr(settings, "FMP_ANALYST_REFRESH_HOURS", 24)
    monkeypatch.setattr(settings, "FMP_MAX_SECONDS_PER_CYCLE", 120.0)
    production_steps._ANALYST_EMPTY_RETRY_AT.clear()
    yield
    production_steps._ANALYST_EMPTY_RETRY_AT.clear()


# ── real store ────────────────────────────────────────────────────────────────


class _Real:
    """A real temp-file ``HistoricalStore`` plus a seeding helper."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self.store = HistoricalStore(db_path=db_path)

    def seed(self, sym, as_of, fetched_at, tc=100.0, gs=0.5, source="fmp", median=None):
        con = sqlite3.connect(self.db_path)
        try:
            con.execute(
                "INSERT OR REPLACE INTO analyst_history "
                "(symbol, as_of, target_consensus, target_median, grade_score, source, fetched_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (sym, as_of, tc, median, gs, source, fetched_at),
            )
            con.commit()
        finally:
            con.close()


@pytest.fixture
def make_real(tmp_path):
    """Factory: each call is an independent store on its own DB file."""
    count = [0]

    def make() -> _Real:
        count[0] += 1
        return _Real(str(tmp_path / f"analyst_batch_{count[0]}.db"))

    return make


@pytest.fixture
def real(make_real):
    return make_real()


class TestStoreBatchParity:
    def test_each_value_equals_the_per_symbol_read(self, real):
        real.seed("AAA", _day(5), _iso_ago(days=5), tc=10.0, gs=0.1, median=9.0)
        real.seed("AAA", _day(1), _iso_ago(days=1), tc=12.0, gs=0.2, median=11.0)  # newest
        real.seed("BBB", _day(3), _iso_ago(days=3), tc=20.0, gs=0.3)
        real.seed("BBB", _day(0), _iso_ago(hours=1), tc=None, gs=None, source="fmp-no-data")
        real.seed("CCC", _day(2), _iso_ago(days=2), tc=None, gs=0.9)  # NULL target
        syms = ["AAA", "BBB", "CCC", "NOPE"]
        got = real.store.analyst_latest_snapshots(syms)
        for s in syms:
            assert got.get(s, {}) == real.store.get_analyst_snapshot(s), s
        assert "NOPE" not in got
        assert got["AAA"]["target_consensus"] == pytest.approx(12.0)
        assert got["BBB"]["source"] == "fmp-no-data"  # the newest row wins, sentinel or not
        assert got["BBB"]["target_consensus"] is None  # NULL stays None, never 0.0
        assert got["CCC"]["target_consensus"] is None

    def test_input_is_normalised_like_the_per_symbol_read(self, real):
        real.seed("AAPL", _day(1), _iso_ago(days=1), tc=190.0)
        got = real.store.analyst_latest_snapshots([" aapl ", "AAPL", "", "  ", None])  # type: ignore[list-item]
        assert list(got) == ["AAPL"]
        assert got["AAPL"] == real.store.get_analyst_snapshot("aapl")

    def test_crosses_the_500_symbol_chunk_boundary(self, real):
        syms = [f"S{i:04d}" for i in range(1203)]
        for i, s in enumerate(syms):
            real.seed(s, _day(4), _iso_ago(days=4), tc=float(i), gs=0.1)
            real.seed(s, _day(1), _iso_ago(days=1), tc=float(i) + 0.5, gs=0.2)
        got = real.store.analyst_latest_snapshots(syms)
        assert len(got) == len(syms)
        for s in (syms[0], syms[499], syms[500], syms[999], syms[1000], syms[-1]):
            assert got[s] == real.store.get_analyst_snapshot(s), s

    def test_empty_input_is_empty_and_runs_no_query(self, real):
        assert real.store.analyst_latest_snapshots([]) == {}
        assert real.store.analyst_latest_snapshots(["", "  "]) == {}

    def test_read_failure_returns_empty_not_a_partial_result(self, real, monkeypatch, caplog):
        real.seed("AAA", _day(1), _iso_ago(days=1))

        def boom(*a, **kw):
            raise RuntimeError("db is locked")

        monkeypatch.setattr("db_config.session_scope", boom)
        with caplog.at_level("WARNING"):
            assert real.store.analyst_latest_snapshots(["AAA"]) == {}
        assert "analyst_latest_snapshots failed" in " ".join(r.getMessage() for r in caplog.records)


# ── step, against a counting in-memory fake ───────────────────────────────────


class _FakeStore:
    """In-memory ``analyst_history`` with the real store's newest-row
    semantics, counting every read."""

    def __init__(self, rows):
        self.rows = copy.deepcopy(rows)  # {(symbol, as_of): dict incl. fetched_at}
        self.snapshot_calls: list[str] = []
        self.batch_calls: list[list[str]] = []
        self.status_calls = 0

    def _newest(self, sym):
        dates = [d for (s, d) in self.rows if s == sym]
        return self.rows[(sym, max(dates))] if dates else None

    def analyst_latest_status(self, symbols):
        self.status_calls += 1
        out = {}
        for s in symbols:
            row = self._newest(s)
            if row:
                out[s] = {"as_of": row["as_of"], "fetched_at": row["fetched_at"],
                          "source": row["source"]}
        return out

    def upsert_analyst_snapshot(self, symbol, as_of, **f):
        self.rows[(symbol.upper(), as_of)] = {
            "symbol": symbol.upper(), "as_of": as_of,
            "target_consensus": f.get("target_consensus"),
            "target_median": f.get("target_median"),
            "target_high": f.get("target_high"),
            "target_low": f.get("target_low"),
            "grade_score": f.get("grade_score"),
            "source": f.get("source"),
            "fetched_at": _now().isoformat(),
        }
        return 1

    def get_analyst_snapshot(self, symbol, *, as_of=None):
        self.snapshot_calls.append(symbol)
        row = self._newest(symbol.upper())
        return dict(row) if row else {}


class _BatchStore(_FakeStore):
    """The same fake plus the batch method; ``mode`` forces its failure shapes."""

    mode = "ok"

    def analyst_latest_snapshots(self, symbols):
        self.batch_calls.append(list(symbols))
        if self.mode == "raise":
            raise RuntimeError("batch read failed")
        if self.mode == "empty":
            return {}
        if self.mode == "not_a_dict":
            return [("AAA", {})]
        out = {}
        for s in symbols:
            row = self._newest(s)
            if row:
                out[s] = dict(row)
        return out


def _row(sym, as_of, fetched_at, tc, gs=0.5, source="fmp"):
    return {
        "symbol": sym, "as_of": as_of, "target_consensus": tc, "target_median": None,
        "target_high": None, "target_low": None, "grade_score": gs, "source": source,
        "fetched_at": fetched_at,
    }


def _scenario_rows():
    return {
        ("FRESH", _day(0)): _row("FRESH", _day(0), _iso_ago(hours=1), 111.0, 0.7),
        ("STALE", _day(2)): _row("STALE", _day(2), _iso_ago(hours=30), 50.0, 0.1),
        ("KEEP", _day(2)): _row("KEEP", _day(2), _iso_ago(hours=30), 77.0, 0.4),
        ("NOPX", _day(0)): _row("NOPX", _day(0), _iso_ago(hours=2), 10.0, 0.2),
        ("NULLTC", _day(0)): _row("NULLTC", _day(0), _iso_ago(hours=2), None, 0.4),
        ("UNREP", _day(0)): _row("UNREP", _day(0), _iso_ago(hours=2), None, None, "fmp-no-data"),
    }


_SCENARIO_FETCH = {
    "STALE": {"target_consensus": 200.0, "grade_score": 0.9, "source": "fmp"},
    "KEEP": {},   # outage / lost coverage: archive kept
    "NEW": {},    # never covered: sentinel written
}
_SCENARIO_SYMBOLS = ["FRESH", "STALE", "KEEP", "NEW", "NOPX", "NULLTC", "UNREP"]
_SCENARIO_PRICES = [100.0, 100.0, 100.0, 100.0, float("nan"), 100.0, 100.0]


def _run_step(store, symbols=None, prices=None, fetch=None):
    # The empty-fetch back-off is process-global state: without this reset a
    # second run in the same test would skip a symbol the first run backed off.
    production_steps._ANALYST_EMPTY_RETRY_AT.clear()
    symbols = symbols if symbols is not None else _SCENARIO_SYMBOLS
    prices = prices if prices is not None else _SCENARIO_PRICES
    fetch = _SCENARIO_FETCH if fetch is None else fetch
    df = pd.DataFrame({"Symbol": symbols, "Price": prices})
    fetched: list[str] = []

    def fake_fetch(sym):
        fetched.append(sym)
        return fetch.get(sym, {})

    with patch("data.historical_store.HistoricalStore", lambda *a, **kw: store), \
            patch("data.fmp_feeds_company.fetch_analyst_snapshot", fake_fetch):
        _apply_fmp_analyst(df)
    return df, fetched


class TestStepParity:
    def test_output_is_identical_with_and_without_the_batch(self):
        old = _FakeStore(_scenario_rows())
        new = _BatchStore(_scenario_rows())
        df_old, fetched_old = _run_step(old)
        df_new, fetched_new = _run_step(new)

        pd.testing.assert_frame_equal(df_old, df_new)  # NaN positions included
        assert fetched_old == fetched_new  # same symbols, same stalest-first order
        assert set(fetched_new) == {"STALE", "KEEP", "NEW"}
        # ... and the scenario really exercised every branch:
        by = df_new.set_index("Symbol")
        assert by.loc["FRESH", "Analyst_Target_Consensus"] == pytest.approx(111.0)
        assert by.loc["STALE", "Analyst_Target_Consensus"] == pytest.approx(200.0)  # refetched
        assert by.loc["KEEP", "Analyst_Target_Consensus"] == pytest.approx(77.0)    # archive kept
        assert pd.isna(by.loc["NEW", "Analyst_Target_Consensus"])                   # sentinel
        assert pd.isna(by.loc["NOPX", "Analyst_Target_Upside"])                      # NaN price
        assert pd.isna(by.loc["NULLTC", "Analyst_Target_Consensus"])
        assert by.loc["NULLTC", "Analyst_Grade_Score"] == pytest.approx(0.4)
        assert pd.isna(by.loc["UNREP", "Analyst_Target_Consensus"])
        # the archive each store ends with is identical too
        assert {k: v["source"] for k, v in old.rows.items() if k[0] == "NEW"} == \
               {k: v["source"] for k, v in new.rows.items() if k[0] == "NEW"} != {}

    def test_real_store_output_is_identical_with_and_without_the_batch(self, make_real, monkeypatch):
        batch, plain = make_real(), make_real()  # two DBs seeded with the same archive
        for r in (batch, plain):
            for (sym, as_of), row in _scenario_rows().items():
                r.seed(sym, as_of, row["fetched_at"], tc=row["target_consensus"],
                       gs=row["grade_score"], source=row["source"])
        # Disable the batch on the second store: the helper then takes the
        # per-symbol path (``None`` is not callable).
        monkeypatch.setattr(plain.store, "analyst_latest_snapshots", None)
        calls = {"batch": 0}
        orig = batch.store.analyst_latest_snapshots

        def counted(*a, **kw):
            calls["batch"] += 1
            return orig(*a, **kw)

        monkeypatch.setattr(batch.store, "analyst_latest_snapshots", counted)

        with_batch, fetched_a = _run_step(batch.store)
        without_batch, fetched_b = _run_step(plain.store)

        assert calls["batch"] == 1  # the batch path really ran on the first store
        assert fetched_a == fetched_b
        pd.testing.assert_frame_equal(with_batch, without_batch)


class TestFallback:
    @pytest.mark.parametrize("mode", ["raise", "empty", "not_a_dict"])
    def test_an_unusable_batch_falls_back_to_the_per_symbol_read(self, mode):
        baseline_store = _FakeStore(_scenario_rows())
        df_base, _ = _run_step(baseline_store)

        store = _BatchStore(_scenario_rows())
        store.mode = mode
        df, _ = _run_step(store)

        pd.testing.assert_frame_equal(df_base, df)  # no consensus dropped or invented
        assert len(store.batch_calls) == 1  # tried exactly once
        # every symbol was then read individually (plus the in-loop empty-fetch checks)
        assert set(store.snapshot_calls) >= set(_SCENARIO_SYMBOLS)

    def test_a_raising_batch_logs_and_does_not_raise(self, caplog):
        store = _BatchStore(_scenario_rows())
        store.mode = "raise"
        with caplog.at_level("WARNING"):
            df, _ = _run_step(store)
        assert "batched snapshot read failed" in " ".join(r.getMessage() for r in caplog.records)
        assert df.set_index("Symbol").loc["FRESH", "Analyst_Target_Consensus"] == pytest.approx(111.0)

    def test_a_store_without_the_method_uses_the_per_symbol_read(self):
        store = _FakeStore(_scenario_rows())
        assert not hasattr(store, "analyst_latest_snapshots")
        out = _read_final_analyst_snapshots(store, ["FRESH", "MISSING"])
        assert out == {"FRESH": store.get_analyst_snapshot("FRESH")}
        assert store.snapshot_calls.count("FRESH") == 2 and "MISSING" in store.snapshot_calls

    def test_a_non_empty_batch_is_trusted_for_absent_symbols(self):
        store = _BatchStore(_scenario_rows())
        out = _read_final_analyst_snapshots(store, ["FRESH", "MISSING"])
        assert list(out) == ["FRESH"]
        assert store.snapshot_calls == []  # "MISSING" is not re-read: the batch said no row


class TestQueryCount:
    def test_steady_state_cycle_reads_the_archive_once_not_per_symbol(self):
        n = 260
        syms = [f"T{i:03d}" for i in range(n)]
        rows = {
            (s, _day(0)): _row(s, _day(0), _iso_ago(hours=1), 100.0 + i, 0.5)
            for i, s in enumerate(syms)
        }
        store = _BatchStore(rows)
        df, fetched = _run_step(store, symbols=syms, prices=[100.0] * n, fetch={})
        assert fetched == []  # nothing due: this is the cycle br006 describes
        assert store.status_calls == 1
        assert len(store.batch_calls) == 1
        assert store.snapshot_calls == []  # was n calls before the fix
        assert df["Analyst_Target_Consensus"].notna().all()

    def test_the_batch_read_after_upserts_serves_this_cycles_fetches(self):
        n = 260
        syms = [f"T{i:03d}" for i in range(n)]
        rows = {}
        for i, s in enumerate(syms):
            stale = i < 3
            rows[(s, _day(2 if stale else 0))] = _row(
                s, _day(2 if stale else 0),
                _iso_ago(hours=30 if stale else 1), 1.0, 0.5,
            )
        store = _BatchStore(rows)
        fetch = {s: {"target_consensus": 500.0 + k, "grade_score": 0.8, "source": "fmp"}
                 for k, s in enumerate(syms[:3])}
        df, fetched = _run_step(store, symbols=syms, prices=[100.0] * n, fetch=fetch)
        assert sorted(fetched) == syms[:3]
        assert len(store.batch_calls) == 1
        assert store.snapshot_calls == []  # successful fetches need no per-symbol read
        by = df.set_index("Symbol")
        for k, s in enumerate(syms[:3]):  # the refetched, not the archived, value
            assert by.loc[s, "Analyst_Target_Consensus"] == pytest.approx(500.0 + k)
        assert by.loc[syms[10], "Analyst_Target_Consensus"] == pytest.approx(1.0)

    def test_per_symbol_reads_are_only_the_empty_fetch_checks(self):
        rows = _scenario_rows()
        store = _BatchStore(rows)
        _run_step(store)
        # KEEP and NEW had an empty fetch: one `prev` read each, nothing else.
        assert sorted(store.snapshot_calls) == ["KEEP", "NEW"]
        assert len(store.batch_calls) == 1

    def test_end_to_end_on_the_real_store(self, real, monkeypatch):
        n = 260
        syms = [f"R{i:03d}" for i in range(n)]
        for i, s in enumerate(syms):
            real.seed(s, _day(0), _iso_ago(hours=1), tc=50.0 + i)
        calls = {"snap": 0, "batch": 0}
        orig_snap, orig_batch = real.store.get_analyst_snapshot, real.store.analyst_latest_snapshots

        def snap(*a, **kw):
            calls["snap"] += 1
            return orig_snap(*a, **kw)

        def batch(*a, **kw):
            calls["batch"] += 1
            return orig_batch(*a, **kw)

        monkeypatch.setattr(real.store, "get_analyst_snapshot", snap)
        monkeypatch.setattr(real.store, "analyst_latest_snapshots", batch)
        df, fetched = _run_step(real.store, symbols=syms, prices=[100.0] * n, fetch={})
        assert fetched == []
        assert calls == {"snap": 0, "batch": 1}
        assert df.set_index("Symbol").loc["R007", "Analyst_Target_Consensus"] == pytest.approx(57.0)
