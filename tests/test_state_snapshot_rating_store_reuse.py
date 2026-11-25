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
