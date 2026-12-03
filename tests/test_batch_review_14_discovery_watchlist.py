"""Batch review 14, br008 + br009: the discovery auto-watch.

br008: an auto-watch header block emptied by a removal is dropped (no header
line per scan accumulates). br009: the step hands ``sync`` lazy holdings /
rating-drop inputs, computed only when a removal or an import needs them.
Doc: ``docs/known_issues/batch_review_14_fixes_2026_12.md``.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import pilots.discovery_watchlist_sync as dws
from pilots import watchlist_writer
from settings import settings
from tests.test_discovery_watchlist_step import _ctx, _snapshot  # noqa: F401

NOW = datetime(2026, 12, 1, 16, 0, tzinfo=timezone.utc)  # Tuesday 11:00 ET
HEADER = "# added via discovery auto-watch on 2026-12-01 UTC"


@pytest.fixture(autouse=True)
def _defaults(monkeypatch):
    monkeypatch.setattr(settings, "WATCHLIST", "")
    monkeypatch.setattr(settings, "DISCOVERY_AUTO_WATCH_MAX_ACTIVE", 400)
    monkeypatch.setattr(settings, "DISCOVERY_AUTO_WATCH_SELL_DAYS", 5)


@pytest.fixture
def files(tmp_path):
    watchlist = tmp_path / "watchlist.txt"
    watchlist.write_text("# mine\nOLD\n", encoding="utf-8")
    return SimpleNamespace(
        watchlist=watchlist, candidates=tmp_path / "scan_candidates.json", state=tmp_path / "state.json",
    )


def _scan(files, actions, generated_at=NOW):
    files.candidates.write_text(json.dumps({
        "generated_at": generated_at.isoformat(),
        "candidates": [{"symbol": s, "action": a} for s, a in actions.items()],
    }), encoding="utf-8")


def _sync(files, *, now=NOW, readings=None, protected=frozenset(), excluded=frozenset()):
    return dws.sync(
        readings=readings or {}, protected=protected, excluded=excluded, now=now,
        watchlist_path=files.watchlist, candidates_path=files.candidates, state_path=files.state,
    )


# ── br008 ────────────────────────────────────────────────────────────────────

class TestBr008EmptiedHeaders:
    P = dws._HEADER_PREFIX

    def _write(self, tmp_path, text):
        p = tmp_path / "w.txt"
        p.write_text(text, encoding="utf-8")
        return p

    def test_emptied_block_loses_its_header_and_spacer(self, tmp_path):
        p = self._write(tmp_path, f"# mine\nOLD\n\n{HEADER}\nAAA\nBBB\n\n# added via discovery auto-watch on 2026-12-02 UTC\nCCC\n")
        out = watchlist_writer.remove_symbols(["CCC"], path=p, empty_header_prefix=self.P)
        assert out == ["CCC"]
        assert p.read_text() == f"# mine\nOLD\n\n{HEADER}\nAAA\nBBB\n"

    def test_a_block_with_tickers_left_keeps_its_header(self, tmp_path):
        p = self._write(tmp_path, f"OLD\n\n{HEADER}\nAAA\nBBB\n")
        watchlist_writer.remove_symbols(["AAA"], path=p, empty_header_prefix=self.P)
        assert p.read_text() == f"OLD\n\n{HEADER}\nBBB\n"

    def test_operator_comments_and_lines_are_never_touched(self, tmp_path):
        p = self._write(tmp_path, f"# mine, nothing under me but a note\n\n# core\nOLD\n\n{HEADER}\nAAA\n\n# my own header\n")
        watchlist_writer.remove_symbols(["AAA"], path=p, empty_header_prefix=self.P)
        assert p.read_text() == "# mine, nothing under me but a note\n\n# core\nOLD\n\n# my own header\n"

    def test_stale_empty_header_from_an_earlier_removal_is_swept_too(self, tmp_path):
        p = self._write(tmp_path, f"OLD\n\n{HEADER}\n\n# added via discovery auto-watch on 2026-12-02 UTC\nAAA\n")
        watchlist_writer.remove_symbols(["AAA"], path=p, empty_header_prefix=self.P)
        assert p.read_text() == "OLD\n"

    def test_default_behaviour_without_the_prefix_is_unchanged(self, tmp_path):
        p = self._write(tmp_path, f"OLD\n\n{HEADER}\nAAA\n")
        watchlist_writer.remove_symbols(["AAA"], path=p)
        assert HEADER in p.read_text()

    def test_no_removal_writes_nothing(self, tmp_path):
        text = f"OLD\n\n{HEADER}\n"
        p = self._write(tmp_path, text)
        assert watchlist_writer.remove_symbols(["ZZZ"], path=p, empty_header_prefix=self.P) == []
        assert p.read_text() == text

    def test_sync_removal_does_not_leave_the_header_behind(self, files):
        _scan(files, {"AAA": "SELL"})
        _sync(files)
        assert HEADER in files.watchlist.read_text()
        days = [NOW + timedelta(days=d) for d in (0, 1, 2, 3, 6)]
        for d in days:
            report = _sync(files, now=d, readings={"AAA": "SELL"})
        assert report.removed_sell == ["AAA"]
        assert files.watchlist.read_text() == "# mine\nOLD\n"


# ── br009 ────────────────────────────────────────────────────────────────────

class _Counting:
    def __init__(self, value):
        self.value, self.calls = value, 0

    def __call__(self, *a, **k):
        self.calls += 1
        return self.value


class TestBr009LazyInputs:
    def test_nothing_to_do_builds_neither_input(self, files):
        protected, excluded = _Counting(set()), _Counting(set())
        report = _sync(files, protected=protected, excluded=excluded)
        assert (protected.calls, excluded.calls) == (0, 0)
        assert report.added == [] and report.reason is None

    def test_an_import_needs_the_drop_list_but_not_the_holdings_under_the_cap(self, files):
        _scan(files, {"AAA": "BUY"})
        protected, excluded = _Counting(set()), _Counting(set())
        report = _sync(files, protected=protected, excluded=excluded)
        assert report.added == ["AAA"]
        assert (protected.calls, excluded.calls) == (0, 1)

    def test_at_the_cap_the_holdings_are_read_once(self, files, monkeypatch):
        monkeypatch.setattr(settings, "DISCOVERY_AUTO_WATCH_MAX_ACTIVE", 1)
        _scan(files, {"AAA": "BUY"})
        protected, excluded = _Counting(set()), _Counting(set())
        _sync(files, protected=protected, excluded=excluded)
        assert (protected.calls, excluded.calls) == (1, 1)

    def test_a_due_removal_reads_the_holdings_once_and_blocks_on_none(self, files):
        _scan(files, {"AAA": "SELL"})
        _sync(files)
        days = [NOW + timedelta(days=d) for d in (0, 1, 2, 3)]
        for d in days:
            _sync(files, now=d, readings={"AAA": "SELL"})
        protected = _Counting(None)  # unknown holdings: nothing is removed
        report = _sync(files, now=NOW + timedelta(days=6), readings={"AAA": "SELL"},
                       protected=protected, excluded=_Counting(set()))
        assert protected.calls == 1 and report.removed_sell == []
        assert "AAA" in files.watchlist.read_text()

    def test_unknown_drop_list_still_defers_the_import(self, files):
        _scan(files, {"AAA": "BUY"})
        report = _sync(files, excluded=lambda: None)
        assert report.deferred is True and report.added == []

    def test_step_passes_callables_that_are_not_called_when_idle(self, files, monkeypatch):
        import pipeline.production_steps as ps

        built = _Counting(set())
        monkeypatch.setattr(ps, "_discovery_watch_protected", built)
        excluded = _Counting(set())
        monkeypatch.setattr(ps, "_discovery_watch_excluded", excluded)
        monkeypatch.setattr(dws, "default_state_path", lambda: files.state)
        ps.DiscoveryWatchlistStep().run(_ctx(files))
        assert (built.calls, excluded.calls) == (0, 0)
