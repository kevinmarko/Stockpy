"""One read-only SymbolRatingStore per snapshot write (batch1 review fix): the
rating helpers reuse a passed store instead of building one per call."""
from __future__ import annotations

from reporting import state_snapshot as ss
from settings import settings


class _Store:
    def __init__(self):
        self.calls = 0

    def get_consecutive_bad_cycles(self, symbol):
        self.calls += 1
        return 9


def test_helpers_use_the_passed_store_and_never_build_another(monkeypatch):
    import rating.symbol_rating_store as mod

    def _boom(*a, **k):
        raise AssertionError("a second store was built")

    monkeypatch.setattr(mod, "SymbolRatingStore", _boom)
    monkeypatch.setattr(settings, "SYMBOL_RATING_DROP_THRESHOLD_CYCLES", 5)
    store = _Store()
    assert ss._rating_consecutive_cycles("AAA", store=store) == 9
    assert ss._rating_is_excluded("AAA", is_held=False, store=store) is True
    assert ss._rating_is_excluded("AAA", is_held=None, store=store) is False  # unknown never excluded
    assert ss._rating_is_excluded("AAA", is_held=True, store=store) is False
    assert store.calls == 2


def test_build_rating_store_degrades_to_none(monkeypatch):
    import rating.symbol_rating_store as mod

    def _boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(mod, "SymbolRatingStore", _boom)
    assert ss._build_rating_store() is None


# ---------------------------------------------------------------------------
# Batch 2 review: two bulk reads per snapshot write, exclusion = the store's
# own auto-drop set (the rule api/data_api.py badges)
# ---------------------------------------------------------------------------
class _BulkStore:
    def __init__(self, cycles, excluded, raises=False):
        self.cycles, self.excluded, self.raises = cycles, excluded, raises
        self.bulk_calls, self.excluded_calls, self.single_calls = [], [], 0

    def get_consecutive_bad_cycles_bulk(self, symbols):
        self.bulk_calls.append(list(symbols))
        if self.raises:
            raise RuntimeError("db down")
        return dict(self.cycles)

    def get_excluded_symbols(self, *, threshold_cycles, known_symbols=None):
        self.excluded_calls.append((threshold_cycles, list(known_symbols)))
        return set(self.excluded)

    def get_consecutive_bad_cycles(self, symbol):  # the N+1 path: must not be used
        self.single_calls += 1
        return 0


def test_rating_bulk_makes_one_call_of_each_kind(monkeypatch):
    monkeypatch.setattr(settings, "SYMBOL_RATING_DROP_THRESHOLD_CYCLES", 5)
    store = _BulkStore({"AAA": 7}, {"AAA"})
    cycles, excluded = ss._rating_bulk(["aaa", "BBB", ""], store=store)
    assert cycles == {"AAA": 7} and excluded == {"AAA"}
    assert store.bulk_calls == [["AAA", "BBB"]]
    assert store.excluded_calls == [(5, ["AAA", "BBB"])]
    assert store.single_calls == 0


def test_rating_bulk_degrades_to_unknown(monkeypatch):
    store = _BulkStore({}, set(), raises=True)
    assert ss._rating_bulk(["AAA"], store=store) == (None, set())


def test_excluded_is_store_membership_never_a_rederived_streak():
    # A long BAD streak alone is not "excluded": only the store's own set says so
    # (its newest row's measured holding decides, as api/data_api.py badges).
    assert ss._rating_excluded_from_bulk("AAA", set(), is_held=False) is False
    assert ss._rating_excluded_from_bulk("aaa", {"AAA"}, is_held=False) is True
    # This cycle's held / unknown holding only ever narrows the store's answer.
    assert ss._rating_excluded_from_bulk("AAA", {"AAA"}, is_held=True) is False
    assert ss._rating_excluded_from_bulk("AAA", {"AAA"}, is_held=None) is False


def test_snapshot_writer_reads_ratings_in_bulk(monkeypatch, tmp_path):
    import json

    import pandas as pd

    import main_orchestrator as mo

    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(settings, "SYMBOL_RATING_DROP_THRESHOLD_CYCLES", 5)
    store = _BulkStore({"AAA": 6, "BBB": 1}, {"AAA"})
    monkeypatch.setattr(mo, "_build_rating_store", lambda: store)
    final_df = pd.DataFrame([
        {"Symbol": s, "Action Signal": "HOLD", "Price": 10.0, "Robinhood Shares": 0.0}
        for s in ("AAA", "BBB", "CCC")
    ])
    mo._write_state_snapshot({"market_regime": "RISK ON"}, final_df, ["AAA", "BBB", "CCC"])
    snap = json.loads((tmp_path / "state_snapshot.json").read_text(encoding="utf-8"))
    by = {s["symbol"]: s for s in snap["signals"]}
    assert len(store.bulk_calls) == 1 and len(store.excluded_calls) == 1
    assert store.single_calls == 0
    assert by["AAA"]["symbol_rating_consecutive_bad_cycles"] == 6
    assert by["BBB"]["symbol_rating_consecutive_bad_cycles"] == 1
    assert by["CCC"]["symbol_rating_consecutive_bad_cycles"] == 0  # no history
    assert by["AAA"]["symbol_rating_excluded"] is True
    # BBB has a streak but the store does not drop it: never badged.
    assert by["BBB"]["symbol_rating_excluded"] is False


def test_snapshot_writer_without_a_store_reports_unknown(monkeypatch, tmp_path):
    import json

    import pandas as pd

    import main_orchestrator as mo

    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(mo, "_build_rating_store", lambda: None)
    final_df = pd.DataFrame([{"Symbol": "AAA", "Action Signal": "HOLD", "Price": 10.0,
                              "Robinhood Shares": 0.0}])
    mo._write_state_snapshot({"market_regime": "RISK ON"}, final_df, ["AAA"])
    snap = json.loads((tmp_path / "state_snapshot.json").read_text(encoding="utf-8"))
    (sig,) = snap["signals"]
    assert sig["symbol_rating_consecutive_bad_cycles"] is None
    assert sig["symbol_rating_excluded"] is False
