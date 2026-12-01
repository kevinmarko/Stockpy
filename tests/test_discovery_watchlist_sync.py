"""Tests for pilots/discovery_watchlist_sync.py and DiscoveryWatchlistStep.

Everything runs on temp files; nothing touches the live watchlist or state.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import pilots.discovery_watchlist_sync as dws
from pilots.watchlist_writer import append_symbols
from settings import settings

# Tuesday 2026-12-01, 11:00 ET.
NOW = datetime(2026, 12, 1, 16, 0, tzinfo=timezone.utc)
# The five trading days from there, then the next session.
DAYS = [NOW + timedelta(days=d) for d in (0, 1, 2, 3, 6)]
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
        watchlist=watchlist,
        candidates=tmp_path / "scan_candidates.json",
        state=tmp_path / "state.json",
    )


def _scan(files, actions, generated_at=NOW):
    files.candidates.write_text(json.dumps({
        "generated_at": generated_at.isoformat(),
        "candidates": [{"symbol": s, "action": a} for s, a in actions.items()],
    }), encoding="utf-8")


def _run(files, now=NOW, readings=None, protected=frozenset(), excluded=frozenset(), **kw):
    return dws.sync(
        readings=readings or {},
        protected=None if protected is None else set(protected),
        excluded=set(excluded),
        now=now,
        watchlist_path=files.watchlist,
        candidates_path=files.candidates,
        state_path=files.state,
        **kw,
    )


def _listed(files):
    return [ln for ln in files.watchlist.read_text().splitlines() if ln and not ln.startswith("#")]


def _state(files):
    return json.loads(files.state.read_text())


# ── Import ───────────────────────────────────────────────────────────────────

def test_imports_every_action_once_under_its_header(files):
    _scan(files, {"AAA": "BUY", "BBB": "SELL", "CCC": "HOLD", "DDD": None})
    report = _run(files)

    assert sorted(report.added) == ["AAA", "BBB", "CCC", "DDD"]
    assert HEADER in files.watchlist.read_text()
    assert sorted(_state(files)["managed"]) == ["AAA", "BBB", "CCC", "DDD"]
    assert _run(files).added == []
    assert len(_listed(files)) == 5


def test_name_deleted_by_hand_is_not_re_added_from_the_same_scan(files):
    _scan(files, {"AAA": "BUY"})
    _run(files)
    files.watchlist.write_text("# mine\nOLD\n", encoding="utf-8")

    report = _run(files)

    assert report.released == ["AAA"]
    assert report.added == []
    assert _listed(files) == ["OLD"]


def test_already_listed_names_are_never_managed(files):
    _scan(files, {"OLD": "SELL", "AAA": "BUY"})
    _run(files)

    assert list(_state(files)["managed"]) == ["AAA"]
    assert _listed(files).count("OLD") == 1


@pytest.mark.parametrize("age", [timedelta(days=5), timedelta(days=-2)])
def test_stale_or_future_scan_is_ignored(files, age):
    _scan(files, {"AAA": "BUY"}, generated_at=NOW - age)
    assert _run(files).added == []
    assert _listed(files) == ["OLD"]


@pytest.mark.parametrize("payload", ["not json", "[]", '{"candidates": 3}', '{"candidates": []}'])
def test_bad_candidates_file_changes_nothing(files, payload):
    files.candidates.write_text(payload, encoding="utf-8")
    assert _run(files).added == []
    assert _listed(files) == ["OLD"]


def test_invalid_symbols_are_skipped_one_by_one(files):
    _scan(files, {"AAA": "BUY", "bad symbol!": "BUY", "BRK.B": "HOLD"})
    assert sorted(_run(files).added) == ["AAA", "BRK.B"]


def test_auto_dropped_candidate_is_not_added(files):
    _scan(files, {"AAA": "BUY", "DROP": "BUY"})
    assert _run(files, excluded={"DROP"}).added == ["AAA"]


def test_watchlist_env_set_leaves_the_file_alone(files, monkeypatch):
    monkeypatch.setattr(settings, "WATCHLIST", "SPY")
    _scan(files, {"AAA": "BUY"})
    assert _run(files).reason == "watchlist_env_set"
    assert _listed(files) == ["OLD"]
    assert not files.state.exists()


def test_unreadable_state_does_nothing(files):
    files.state.write_text("{broken", encoding="utf-8")
    _scan(files, {"AAA": "BUY"})
    assert _run(files).reason == "state_unreadable"
    assert _listed(files) == ["OLD"]
    assert files.state.read_text() == "{broken"


def test_may_not_persist_writes_nothing(files):
    _scan(files, {"AAA": "BUY"})
    assert _run(files, may_persist=lambda: False).reason == "may_not_persist"
    assert _listed(files) == ["OLD"]
    assert not files.state.exists()


# ── SELL for a week ──────────────────────────────────────────────────────────

def _seed(files, actions):
    _scan(files, actions)
    _run(files)


def test_removed_on_the_fifth_sell_trading_day(files):
    _seed(files, {"AAA": "SELL", "BBB": "BUY"})
    reports = [_run(files, now=d, readings={"AAA": "SELL", "BBB": "BUY", "OLD": "SELL"}) for d in DAYS]

    assert [r.removed_sell for r in reports] == [[], [], [], [], ["AAA"]]
    # OLD is the operator's: SELL for a week changes nothing.
    assert _listed(files) == ["OLD", "BBB"]
    assert _state(files)["removed"][-1] == {"symbol": "AAA", "date": "2026-12-07", "reason": "sell_5_days"}


def test_repeat_cycles_and_weekends_do_not_count(files):
    _seed(files, {"AAA": "SELL"})
    saturday = NOW + timedelta(days=4)
    for _ in range(6):
        _run(files, readings={"AAA": "SELL"})
    _run(files, now=saturday, readings={"AAA": "SELL"})

    assert _state(files)["managed"]["AAA"]["sell_days"] == ["2026-12-01"]


@pytest.mark.parametrize("break_action", ["HOLD", "BUY"])
def test_measured_non_sell_resets_the_count(files, break_action):
    _seed(files, {"AAA": "SELL"})
    for d in DAYS[:3]:
        _run(files, now=d, readings={"AAA": "SELL"})
    _run(files, now=DAYS[3], readings={"AAA": break_action})
    report = _run(files, now=DAYS[4], readings={"AAA": "SELL"})

    assert report.removed_sell == []
    assert _state(files)["managed"]["AAA"]["sell_days"] == ["2026-12-07"]


def test_no_data_neither_counts_nor_resets(files):
    _seed(files, {"AAA": "SELL"})
    _run(files, now=DAYS[0], readings={"AAA": "SELL"})
    _run(files, now=DAYS[1], readings={"AAA": None})
    _run(files, now=DAYS[2], readings={})

    assert _state(files)["managed"]["AAA"]["sell_days"] == ["2026-12-01"]


@pytest.mark.parametrize("protected", [{"AAA"}, None])
def test_held_or_unknown_holdings_block_removal(files, protected):
    _seed(files, {"AAA": "SELL"})
    reports = [_run(files, now=d, readings={"AAA": "SELL"}, protected=protected) for d in DAYS]

    assert all(r.removed_sell == [] for r in reports)
    assert "AAA" in _listed(files)


@pytest.mark.parametrize("claim", ["second_line", "other_header", "watch_button"])
def test_operator_claimed_name_is_never_removed(files, claim):
    _seed(files, {"AAA": "SELL"})
    if claim == "second_line":
        with files.watchlist.open("a") as fh:
            fh.write("\n# mine again\nAAA\n")
    elif claim == "other_header":
        files.watchlist.write_text("# mine\nOLD\nAAA\n", encoding="utf-8")
    else:
        append_symbols(["AAA"], path=files.watchlist, watchlist_env="")
        assert dws.release(["aaa"], state_path=files.state) == ["AAA"]
    for d in DAYS:
        _run(files, now=d, readings={"AAA": "SELL"})

    assert "AAA" in _listed(files)
    assert "AAA" not in _state(files)["managed"]


def test_sell_removal_cools_down_unless_a_new_scan_says_buy(files):
    _seed(files, {"AAA": "SELL", "BBB": "SELL"})
    for d in DAYS:
        _run(files, now=d, readings={"AAA": "SELL", "BBB": "SELL"})
    assert _listed(files) == ["OLD"]

    next_day = DAYS[4] + timedelta(days=1)
    _scan(files, {"AAA": "SELL", "BBB": "BUY"}, generated_at=next_day)
    assert _run(files, now=next_day).added == ["BBB"]

    # Five sessions after the 12-07 removal is 12-14.
    later = datetime(2026, 12, 14, 16, 0, tzinfo=timezone.utc)
    _scan(files, {"AAA": "SELL"}, generated_at=later)
    assert _run(files, now=later).added == ["AAA"]


# ── The limit ────────────────────────────────────────────────────────────────

def test_limit_rotates_sell_then_unscored_then_hold_then_buy(files, monkeypatch):
    monkeypatch.setattr(settings, "DISCOVERY_AUTO_WATCH_MAX_ACTIVE", 5)
    _seed(files, {"BUYY": "BUY", "HLD": "HOLD", "UNS": None, "SEL": "SELL"})

    evicted = []
    for i, name in enumerate(["NA", "NB", "NC", "ND"], start=1):
        day = DAYS[i]
        scan = {n: "BUY" for n in ["NA", "NB", "NC", "ND"][:i]}  # earlier ones stay in the scan
        _scan(files, scan, generated_at=day)
        report = _run(files, now=day)
        assert report.added == [name]
        evicted += report.removed_cap

    assert evicted == ["SEL", "UNS", "HLD", "BUYY"]
    assert _listed(files) == ["OLD", "NA", "NB", "NC", "ND"]


def test_longest_sell_streak_leaves_first(files, monkeypatch):
    monkeypatch.setattr(settings, "DISCOVERY_AUTO_WATCH_MAX_ACTIVE", 3)
    _seed(files, {"AAA": "SELL", "ZZZ": "SELL"})
    _run(files, now=DAYS[0], readings={"ZZZ": "SELL"})
    _run(files, now=DAYS[1], readings={"ZZZ": "SELL", "AAA": "SELL"})

    _scan(files, {"NEW": "BUY"}, generated_at=DAYS[2])
    assert _run(files, now=DAYS[2]).removed_cap == ["ZZZ"]


def test_protected_and_operator_names_are_never_rotated(files, monkeypatch):
    monkeypatch.setattr(settings, "DISCOVERY_AUTO_WATCH_MAX_ACTIVE", 2)
    _seed(files, {"AAA": "SELL"})
    _scan(files, {"NEW": "BUY"}, generated_at=DAYS[1])

    report = _run(files, now=DAYS[1], protected={"AAA"})

    assert report.removed_cap == []
    assert report.added == []
    assert report.over_cap == ["NEW"]
    assert _listed(files) == ["OLD", "AAA"]


def test_without_room_the_best_actions_get_in(files, monkeypatch):
    monkeypatch.setattr(settings, "DISCOVERY_AUTO_WATCH_MAX_ACTIVE", 3)
    _scan(files, {"SEL": "SELL", "HLD": "HOLD", "BUYY": "BUY", "UNS": None})

    report = _run(files)

    assert report.added == ["BUYY", "UNS"]
    assert report.over_cap == ["HLD", "SEL"]


def test_auto_dropped_names_do_not_count_toward_the_limit(files, monkeypatch):
    monkeypatch.setattr(settings, "DISCOVERY_AUTO_WATCH_MAX_ACTIVE", 2)
    files.watchlist.write_text("# mine\nOLD\nDEAD\n", encoding="utf-8")
    _scan(files, {"AAA": "BUY"})

    assert _run(files, excluded={"DEAD"}).added == ["AAA"]


def test_unknown_holdings_at_the_limit_defer_the_import(files, monkeypatch):
    monkeypatch.setattr(settings, "DISCOVERY_AUTO_WATCH_MAX_ACTIVE", 2)
    _seed(files, {"AAA": "SELL"})
    _scan(files, {"NEW": "BUY"}, generated_at=DAYS[1])

    assert _run(files, now=DAYS[1], protected=None).deferred is True
    assert _listed(files) == ["OLD", "AAA"]
    # Holdings readable again: the same scan is imported.
    assert _run(files, now=DAYS[1]).added == ["NEW"]


def test_failed_append_is_retried(files, monkeypatch):
    _scan(files, {"AAA": "BUY"})
    with monkeypatch.context() as m:
        def boom(*a, **k):
            raise OSError("disk full")
        m.setattr(dws, "append_symbols", boom)
        with pytest.raises(OSError):
            _run(files)

    report = _run(files)

    assert report.added == ["AAA"]
    assert list(_state(files)["managed"]) == ["AAA"]
    assert not list(files.state.parent.glob("*.tmp"))


# ── The pipeline step ────────────────────────────────────────────────────────

def _rec(symbol, action, rsi=50.0, synthetic=False):
    return SimpleNamespace(
        symbol=symbol, action=action, key_indicators={"rsi": rsi}, synthetic_inputs=synthetic,
    )


def test_readings_treat_no_data_as_unmeasured():
    from pipeline.production_steps import _advisory_readings

    assert _advisory_readings([
        _rec("aaa", "SELL"),
        _rec("BBB", "HOLD", rsi=float("nan")),
        _rec("CCC", "HOLD", synthetic=True),
    ]) == {"AAA": "SELL", "BBB": None, "CCC": None}


def _ctx(files, **extras):
    return SimpleNamespace(
        force_account=False,
        watchlist_file=str(files.watchlist),
        recommendations=[],
        snapshot=SimpleNamespace(positions={}),
        context_extras={"advisory_overlay_ok": True, "robinhood_positions": {}, **extras},
    )


@pytest.mark.parametrize("case", ["disabled", "synthetic", "dry_run", "advisory_failed"])
def test_step_skips_without_calling_sync(files, monkeypatch, case):
    from pipeline.production_steps import DiscoveryWatchlistStep

    calls = []
    monkeypatch.setattr(dws, "sync", lambda **k: calls.append(k))
    ctx = _ctx(files)
    if case == "disabled":
        monkeypatch.setattr(settings, "DISCOVERY_AUTO_WATCH_ENABLED", False)
    elif case == "synthetic":
        ctx.context_extras["data_is_synthetic"] = True
    elif case == "dry_run":
        ctx.force_account = True
    else:
        ctx.context_extras["advisory_overlay_ok"] = False

    DiscoveryWatchlistStep().run(ctx)

    assert calls == []


def test_step_runs_sync_and_never_raises(files, monkeypatch):
    from pipeline.production_steps import DiscoveryWatchlistStep

    calls = []

    def fake(**kwargs):
        calls.append(kwargs)
        raise RuntimeError("boom")

    monkeypatch.setattr(dws, "sync", fake)
    ctx = _ctx(files)
    ctx.recommendations = [_rec("AAA", "SELL")]

    DiscoveryWatchlistStep().run(ctx)

    assert calls[0]["readings"] == {"AAA": "SELL"}
    assert calls[0]["watchlist_path"] == files.watchlist


def test_protected_symbols_cover_every_holding_source(files, monkeypatch):
    import execution.agentic_holdings as agentic
    from data.paper_account_store import PaperAccountStore
    from pipeline.production_steps import _discovery_watch_protected

    monkeypatch.setattr(agentic, "load_agentic_positions", lambda *_: {"AGT": object()})
    monkeypatch.setattr(PaperAccountStore, "all_open_position_symbols", lambda self: {"PPR"})
    ctx = _ctx(files, robinhood_positions={"RH": {}})

    assert {"RH", "AGT", "PPR"} <= _discovery_watch_protected(ctx)


def test_protected_is_unknown_without_a_snapshot_or_on_a_read_error(files, monkeypatch):
    from data.paper_account_store import PaperAccountStore
    from pipeline.production_steps import _discovery_watch_protected

    assert _discovery_watch_protected(_ctx(files, robinhood_positions=None)) is None

    def boom(self):
        raise RuntimeError("db locked")

    monkeypatch.setattr(PaperAccountStore, "all_open_position_symbols", boom)
    assert _discovery_watch_protected(_ctx(files)) is None


def test_all_open_position_symbols_spans_strategies(tmp_path):
    from data.paper_account_store import PaperAccountStore, PaperPosition, session_scope

    store = PaperAccountStore(f"sqlite:///{tmp_path / 'paper.db'}")
    assert store.all_open_position_symbols() == set()
    with session_scope(store.Session) as session:
        for symbol, strategy, qty in (("AAA", "main_pipeline", 1), ("bbb", "module/x", 2), ("CCC", "manual", 0)):
            session.add(PaperPosition(symbol=symbol, strategy_id=strategy, qty=qty, avg_entry_price=1.0))

    assert store.all_open_position_symbols() == {"AAA", "BBB"}
