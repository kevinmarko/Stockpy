"""``SymbolRatingStore.get_excluded_symbols(raise_on_error=True)``: a caller
that cannot undo acting on "nobody is excluded" must see a failed read."""
from __future__ import annotations

import pytest
from sqlalchemy.exc import SQLAlchemyError

from rating.symbol_rating_store import SymbolRatingStore


def _url(path):
    return f"sqlite:///{path}"


@pytest.mark.parametrize("create_empty_file", [False, True])
def test_missing_database_or_table(tmp_path, create_empty_file):
    path = tmp_path / "ratings.db"
    if create_empty_file:  # a database with no symbol_rating_events table
        path.write_bytes(b"")
    store = SymbolRatingStore(_url(path), readonly=True)

    assert store.get_excluded_symbols(threshold_cycles=1) == set()  # default: unchanged
    with pytest.raises(SQLAlchemyError):
        store.get_excluded_symbols(threshold_cycles=1, raise_on_error=True)
    assert path.exists() is create_empty_file  # read-only never creates it


def test_readable_history_returns_the_same_set_either_way(tmp_path):
    url = _url(tmp_path / "ratings.db")
    SymbolRatingStore(url).record_ratings([
        {"symbol": "BAD", "score": 1.0, "tier": "BAD", "is_held": False},
        {"symbol": "UNKNOWN", "score": 1.0, "tier": "BAD", "is_held": None},
    ])
    store = SymbolRatingStore(url, readonly=True)

    assert store.get_excluded_symbols(threshold_cycles=1, raise_on_error=True) == {"BAD"}
    assert store.get_excluded_symbols(threshold_cycles=1) == {"BAD"}


def test_a_failed_column_probe_does_not_drop_the_unknown_holding_guard(tmp_path):
    url = _url(tmp_path / "ratings.db")
    SymbolRatingStore(url).record_ratings(
        [{"symbol": "UNKNOWN", "score": 1.0, "tier": "BAD", "is_held": None}],
    )
    store = SymbolRatingStore(url, readonly=True)
    store._has_held_known = False  # as after a transient probe failure in __init__

    assert store.get_excluded_symbols(threshold_cycles=1, raise_on_error=True) == set()
