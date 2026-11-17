"""Tests for shared/trade_side.py::normalize_trade_side (the one trade-side vocabulary)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from shared.trade_side import normalize_trade_side


@pytest.mark.parametrize("side", ["long", "LONG", " Long ", "buy", "BUY", "\tBuy\n"])
def test_long_spellings(side):
    assert normalize_trade_side(side) == "long"
    assert normalize_trade_side(side, none_means_long=True) == "long"


@pytest.mark.parametrize("side", ["short", "SHORT", " Short ", "sell", "SELL",
                                  "sell_short", "SELL_SHORT", " Sell_Short "])
def test_short_spellings(side):
    assert normalize_trade_side(side) == "short"
    assert normalize_trade_side(side, none_means_long=True) == "short"


@pytest.mark.parametrize("side", ["?", "hold", "cover", "buy_to_cover", "sell short",
                                  "sellshort", "longs", "0", 0, 1, 1.5, True, False,
                                  ["long"], {"side": "long"}])
def test_unrecognized_is_none_even_when_none_means_long(side):
    assert normalize_trade_side(side) is None
    assert normalize_trade_side(side, none_means_long=True) is None


@pytest.mark.parametrize("side", [None, "", "   "])
def test_not_supplied_defaults_only_on_opt_in(side):
    assert normalize_trade_side(side) is None
    assert normalize_trade_side(side, none_means_long=False) is None
    assert normalize_trade_side(side, none_means_long=True) == "long"


def test_none_means_long_is_keyword_only():
    with pytest.raises(TypeError):
        normalize_trade_side(None, True)  # type: ignore[misc]


def test_module_is_stdlib_only():
    # observability/trade_postmortem.py must stay dependency-light.
    src = Path(__file__).resolve().parents[1] / "shared" / "trade_side.py"
    tree = ast.parse(src.read_text())
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module.split(".")[0])
    assert mods <= {"__future__", "typing"}, mods
