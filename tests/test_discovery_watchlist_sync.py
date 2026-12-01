"""Tests for pilots/discovery_watchlist_sync.py (step tests: test_discovery_watchlist_step.py).

Everything runs on temp files; nothing touches the live watchlist or state.
"""
from __future__ import annotations

import fcntl
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import pilots.discovery_watchlist_sync as dws
from pilots import watchlist_writer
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
        excluded=None if excluded is None else set(excluded),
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


def test_watchlist_env_set_still_manages_the_file(files, monkeypatch):
    # The universe is the union of the variable and the file.
    monkeypatch.setattr(settings, "WATCHLIST", "SPY")
    _scan(files, {"AAA": "SELL"})
    assert _run(files).added == ["AAA"]
    reports = [_run(files, now=d, readings={"AAA": "SELL"}) for d in DAYS]

    assert reports[-1].removed_sell == ["AAA"]
    assert _listed(files) == ["OLD"]
    assert settings.WATCHLIST == "SPY"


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


def test_removal_waits_for_a_sell_reading_after_the_name_is_released_by_holdings(files):
    _seed(files, {"AAA": "SELL"})
    for d in DAYS:
        _run(files, now=d, readings={"AAA": "SELL"}, protected={"AAA"})
    assert len(_state(files)["managed"]["AAA"]["sell_days"]) == 5

    next_day = DAYS[4] + timedelta(days=1)
    assert _run(files, now=next_day, readings={}).removed_sell == []
    assert _run(files, now=next_day, readings={"AAA": None}).removed_sell == []
    assert "AAA" in _listed(files)
    assert _run(files, now=next_day, readings={"AAA": "SELL"}).removed_sell == ["AAA"]


@pytest.mark.parametrize("gap_end, kept", [
    (datetime(2026, 12, 3, 16, 0, tzinfo=timezone.utc), True),   # one missed day
    (datetime(2026, 12, 4, 16, 0, tzinfo=timezone.utc), True),   # two missed days
    (datetime(2026, 12, 7, 16, 0, tzinfo=timezone.utc), False),  # three, over a weekend
])
def test_count_restarts_after_more_than_three_sessions(files, gap_end, kept):
    _seed(files, {"AAA": "SELL"})
    _run(files, now=DAYS[0], readings={"AAA": "SELL"})
    _run(files, now=gap_end, readings={"AAA": "SELL"})

    days = [gap_end.date().isoformat()]
    assert _state(files)["managed"]["AAA"]["sell_days"] == (["2026-12-01", *days] if kept else days)


def test_old_full_streak_does_not_remove_on_one_new_sell(files):
    _seed(files, {"AAA": "SELL"})
    for d in DAYS:
        _run(files, now=d, readings={"AAA": "SELL"}, protected={"AAA"})
    later = datetime(2026, 12, 21, 16, 0, tzinfo=timezone.utc)

    assert _run(files, now=later, readings={"AAA": "SELL"}).removed_sell == []
    assert _state(files)["managed"]["AAA"]["sell_days"] == ["2026-12-21"]


# ── Rating-dropped names ─────────────────────────────────────────────────────

def test_rating_dropped_name_that_last_read_sell_is_removed(files):
    _seed(files, {"AAA": "SELL", "BBB": "SELL", "CCC": "SELL"})
    _run(files, now=DAYS[0], readings={"AAA": "SELL", "BBB": "HOLD", "CCC": "SELL"})

    # No reading any more: the drop alone removes it, well short of five days.
    report = _run(files, now=DAYS[1], excluded={"AAA", "BBB", "OLD"})

    assert report.removed_sell == ["AAA"]
    assert _listed(files) == ["OLD", "BBB", "CCC"]
    assert _state(files)["removed"][-1] == {
        "symbol": "AAA", "date": "2026-12-02", "reason": "rating_dropped_sell",
    }
    assert _state(files)["cooldown"] == {"AAA": "2026-12-02"}
    _scan(files, {"AAA": "HOLD"}, generated_at=DAYS[2])
    assert _run(files, now=DAYS[2]).added == []


@pytest.mark.parametrize("kwargs", [
    {"protected": {"AAA"}},
    {"protected": None},
    {"excluded": None},
    {"now": NOW + timedelta(days=4)},  # Saturday
])
def test_rating_dropped_removal_needs_a_trading_day_known_holdings_and_drops(files, kwargs):
    _seed(files, {"AAA": "SELL"})

    report = _run(files, **{"now": DAYS[1], "excluded": {"AAA"}, **kwargs})

    assert report.removed_sell == []
    assert "AAA" in _listed(files)


def test_unreadable_drop_list_defers_the_import_but_still_removes_sells(files, monkeypatch):
    monkeypatch.setattr(settings, "DISCOVERY_AUTO_WATCH_MAX_ACTIVE", 2)
    _seed(files, {"AAA": "SELL"})
    for d in DAYS[:4]:
        _run(files, now=d, readings={"AAA": "SELL"})
    imported = _state(files)["imported_generated_at"]
    _scan(files, {"NEW": "BUY"}, generated_at=DAYS[4])

    report = _run(files, now=DAYS[4], readings={"AAA": "SELL"}, excluded=None)

    assert report.removed_sell == ["AAA"]
    assert (report.deferred, report.added, report.removed_cap) == (True, [], [])
    assert _listed(files) == ["OLD"]
    assert _state(files)["imported_generated_at"] == imported
    assert _run(files, now=DAYS[4]).added == ["NEW"]


def test_unreadable_drop_list_never_rotates_names_out(files, monkeypatch):
    monkeypatch.setattr(settings, "DISCOVERY_AUTO_WATCH_MAX_ACTIVE", 2)
    _seed(files, {"AAA": "SELL"})
    _scan(files, {"NEW": "BUY"}, generated_at=DAYS[1])

    report = _run(files, now=DAYS[1], excluded=None)

    assert (report.deferred, report.removed_cap) == (True, [])
    assert _listed(files) == ["OLD", "AAA"]


# ── The state belongs to one watchlist file ──────────────────────────────────

def test_run_against_another_file_does_nothing(files, tmp_path, caplog):
    _seed(files, {"AAA": "SELL"})
    assert _state(files)["watchlist_path"] == str(files.watchlist.resolve())
    before = files.state.read_text()
    other = tmp_path / "other" / "watchlist.txt"
    other.parent.mkdir()
    other.write_text("ELSE\n", encoding="utf-8")
    _scan(files, {"NEW": "BUY"}, generated_at=DAYS[1])
    elsewhere = SimpleNamespace(**{**vars(files), "watchlist": other})

    report = _run(elsewhere, now=DAYS[1])

    assert report.reason == "watchlist_path_mismatch"
    assert (report.released, report.added) == ([], [])
    assert other.read_text() == "ELSE\n"
    assert files.state.read_text() == before
    assert "nothing done" in caplog.text
    # The right checkout still imports that scan.
    assert _run(files, now=DAYS[1]).added == ["NEW"]


def test_symlink_to_the_same_file_is_not_another_file(files, tmp_path):
    _seed(files, {"AAA": "BUY"})
    link = tmp_path / "link.txt"
    link.symlink_to(files.watchlist)

    report = _run(SimpleNamespace(**{**vars(files), "watchlist": link}))

    assert report.reason is None
    assert report.released == []


def test_missing_watchlist_with_managed_names_does_nothing(files):
    _seed(files, {"AAA": "BUY"})
    before = files.state.read_text()
    files.watchlist.unlink()
    _scan(files, {"NEW": "BUY"}, generated_at=DAYS[1])

    report = _run(files, now=DAYS[1])

    assert report.reason == "watchlist_missing"
    assert not files.watchlist.exists()
    assert files.state.read_text() == before


def test_missing_watchlist_with_nothing_managed_is_created(files):
    files.watchlist.unlink()
    _scan(files, {"AAA": "BUY"})

    assert _run(files).added == ["AAA"]
    assert _listed(files) == ["AAA"]


def test_release_gives_up_while_another_process_holds_the_state(files, monkeypatch, caplog):
    _seed(files, {"AAA": "SELL"})
    monkeypatch.setattr(watchlist_writer, "_LOCK_TIMEOUT_SECONDS", 0.1)
    with open(f"{files.state.resolve()}.lock", "a") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        assert dws.release(["AAA"], state_path=files.state) == []
        with pytest.raises(watchlist_writer.WatchlistLockTimeoutError):
            _run(files)

    assert "could not release" in caplog.text
    assert dws.release(["AAA"], state_path=files.state) == ["AAA"]


def test_default_relative_watchlist_never_reaches_the_repo_file(files):
    """The daemon step passes the bare ``watchlist.txt``; conftest redirects it."""
    repo_file = Path(__file__).resolve().parents[1] / "watchlist.txt"
    target = watchlist_writer.resolve_watchlist_path(repo_file)
    assert target != repo_file  # checked before anything is written
    existed = repo_file.exists()
    before = repo_file.read_bytes() if existed else None
    _scan(files, {"ZZTEST": "BUY"})

    for path in (Path("watchlist.txt"), None):
        files.state.unlink(missing_ok=True)
        with pytest.MonkeyPatch.context() as m:
            m.chdir(repo_file.parent)
            _run(SimpleNamespace(**{**vars(files), "watchlist": path}))

    assert "ZZTEST" in target.read_text()
    assert repo_file.exists() is existed
    assert not existed or repo_file.read_bytes() == before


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


@pytest.mark.parametrize("listed, newcomer, replaced", [
    ("BUY", "SELL", False), ("BUY", "HOLD", False), ("HOLD", "SELL", False),
    ("HOLD", None, False), (None, "HOLD", True), ("SELL", "SELL", True),
    ("HOLD", "HOLD", True), ("BUY", "BUY", True), ("SELL", "BUY", True),
])
def test_a_newcomer_only_replaces_the_same_rating_or_worse(files, monkeypatch, listed, newcomer, replaced):
    monkeypatch.setattr(settings, "DISCOVERY_AUTO_WATCH_MAX_ACTIVE", 2)
    _seed(files, {"AAA": listed})
    _scan(files, {"NEW": newcomer}, generated_at=DAYS[1])

    report = _run(files, now=DAYS[1])

    assert report.removed_cap == (["AAA"] if replaced else [])
    assert report.added == (["NEW"] if replaced else [])
    assert report.over_cap == ([] if replaced else ["NEW"])
    assert _listed(files) == ["OLD", "NEW" if replaced else "AAA"]


def test_a_file_over_the_limit_is_trimmed_worst_first(files, monkeypatch):
    _seed(files, {"BUYY": "BUY", "HLD": "HOLD", "SEL": "SELL"})
    monkeypatch.setattr(settings, "DISCOVERY_AUTO_WATCH_MAX_ACTIVE", 2)
    _scan(files, {"NEW": "SELL"}, generated_at=DAYS[1])

    report = _run(files, now=DAYS[1])

    assert report.removed_cap == ["HLD", "SEL"]
    assert report.added == []
    assert _listed(files) == ["OLD", "BUYY"]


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
