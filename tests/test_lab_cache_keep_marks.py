"""The keep marks that travel with the lab's dated caches.

The cache folder is machine-wide, but coverage records live under ``OUTPUT_DIR``, which env or ``.env``
can change per checkout. A run that sees no records must still not delete a cache another output dir's
frozen read or pending ``--freeze`` needs, so every run but a dry run leaves an empty
``<stem>_<end>.pkl.keep`` beside each cache its own records name, and every pruner honours it.
"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from execution import lab_files
from scripts import lab_guards
from scripts import lab_scheduler as ls
from scripts import lab_sleeve_build as sb
from tests.test_lab_scheduler import NOW, sched  # noqa: F401
from tests.test_lab_sleeve_build import NIGHT, lab  # noqa: F401

#: The end the live coverage records name; older than everything below, so only a mark or a record saves it.
PENDING = "2018-01-02"
#: More stale files than keep=3 protects, all far outside the age window.
STALE = ("2018-06-01", "2018-06-02", "2018-06-03", "2018-06-04", "2018-06-05")
#: The two oldest of STALE: what a pruner with nothing to protect removes beside PENDING.
PRUNED = STALE[:2]
L7_END = "2019-03-29"
LATER = datetime(2027, 1, 12, 2, 30, tzinfo=timezone.utc)


def _fill(cache: Path, *stems: str) -> None:
    cache.mkdir(parents=True, exist_ok=True)
    for stem in stems:
        for d in (PENDING, *STALE):
            (cache / f"{stem}_{d}.pkl").write_bytes(b"x")


def _left(cache: Path, stem: str) -> set:
    return {p.name[len(stem) + 1:-len(".pkl")] for p in cache.glob(f"{stem}_*.pkl")}


def _marks(cache: Path) -> set:
    return {p.name for p in cache.glob("*.keep")}


def _record(output_dir: Path, name: str, end: str = PENDING) -> None:
    path = lab_guards.coverage_path(output_dir, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"end": end}))


def _fail_marks(monkeypatch, prefix: str) -> None:
    """Make the write of every mark whose name starts with ``prefix`` fail like a full disk."""
    real = lab_files.write_once

    def write_once(path, text):
        if Path(path).name.startswith(prefix) and Path(path).name.endswith(".keep"):
            raise OSError("no space left on device")
        return real(path, text)

    monkeypatch.setattr(lab_files, "write_once", write_once)


# -- lab_files ----------------------------------------------------------------

def test_a_keep_mark_is_an_empty_file_written_once(tmp_path):
    lab_files.keep_dated_cache(tmp_path / "cache", "l3_facts", PENDING)
    lab_files.keep_dated_cache(tmp_path / "cache", "l3_facts", PENDING)
    assert [p.name for p in (tmp_path / "cache").iterdir()] == [f"l3_facts_{PENDING}.pkl.keep"]
    assert (tmp_path / "cache" / f"l3_facts_{PENDING}.pkl.keep").read_bytes() == b""


@pytest.mark.parametrize("end", ["soon", "", None, "2018-13-01", "../2018-01-02"])
def test_a_keep_mark_needs_an_iso_date(tmp_path, end):
    with pytest.raises(ValueError):
        lab_files.keep_dated_cache(tmp_path, "l3_facts", end)
    assert not list(tmp_path.iterdir())


def test_a_keep_mark_that_cannot_be_written_raises(tmp_path, monkeypatch):
    _fail_marks(monkeypatch, "l3_facts")
    with pytest.raises(OSError):
        lab_files.keep_dated_cache(tmp_path, "l3_facts", PENDING)


def test_a_marked_date_is_never_pruned_and_the_mark_stays(tmp_path):
    _fill(tmp_path, "l3_facts")
    lab_files.keep_dated_cache(tmp_path, "l3_facts", PENDING)
    for _ in range(2):
        lab_files.prune_dated_caches(tmp_path, "l3_facts", "2019-01-02")
    assert _left(tmp_path, "l3_facts") == {PENDING, *STALE[-3:]}
    assert _marks(tmp_path) == {f"l3_facts_{PENDING}.pkl.keep"}


def test_a_mark_protects_only_its_own_stem(tmp_path):
    _fill(tmp_path, "l8_facts", "l8_mcaps")
    lab_files.keep_dated_cache(tmp_path, "l8_facts", PENDING)
    lab_files.keep_dated_cache(tmp_path, "xl8_mcaps", PENDING)
    for stem in ("l8_facts", "l8_mcaps"):
        lab_files.prune_dated_caches(tmp_path, stem, "2019-01-02")
    assert PENDING in _left(tmp_path, "l8_facts")
    assert PENDING not in _left(tmp_path, "l8_mcaps")


def test_marks_do_not_count_among_the_newest_kept(tmp_path):
    _fill(tmp_path, "l3_facts")
    for d in ("2018-12-01", "2018-12-02", "2018-12-03"):              # marks with no cache file
        lab_files.keep_dated_cache(tmp_path, "l3_facts", d)
    lab_files.prune_dated_caches(tmp_path, "l3_facts", "2019-01-02")
    assert _left(tmp_path, "l3_facts") == set(STALE[-3:])


# -- the scheduler's pruner ---------------------------------------------------

def test_another_output_dir_cannot_delete_a_marked_wave1_cache(sched, tmp_path):
    cache = tmp_path / "cache"
    _fill(cache, "l3_facts")
    _record(sched["out"], ls.file_name("l3"))
    sched["make"]().prune_group_caches()                              # the live lab marks what it needs
    _fill(cache, "l3_facts")
    other = replace(sched["make"](now_utc=LATER), output_dir=tmp_path / "other")
    assert other.prune_caches and other.coverage_record("l3") is None
    other.prune_group_caches()
    assert _left(cache, "l3_facts") == {PENDING, *STALE[-3:]}


def test_the_scheduler_marks_only_the_frozen_coverage_ends(sched, tmp_path):
    """Not the current end, and not the end a refused wave-3 coverage pass pinned."""
    cache = tmp_path / "cache"
    s = sched["make"]()
    for study in ("l3", "l8"):
        _record(sched["out"], ls.file_name(study))
    s.coverage_pending_path("l16").write_text(json.dumps({"end": "2018-06-01"}))
    s.prune_group_caches()
    assert _marks(cache) == {f"{stem}_{PENDING}.pkl.keep" for stem in ("l3_facts", "l8_facts", "l8_mcaps")}


@pytest.mark.parametrize("failing", ["l8_facts", "l8_mcaps"])
def test_a_scheduler_mark_that_cannot_be_written_deletes_nothing_of_that_group(
        sched, tmp_path, monkeypatch, failing):
    cache = tmp_path / "cache"
    _fill(cache, "l3_facts", "l8_facts", "l8_mcaps")
    for study in ("l3", "l8"):
        _record(sched["out"], ls.file_name(study))
    _fail_marks(monkeypatch, failing)
    sched["make"]().prune_group_caches()
    for stem in ("l8_facts", "l8_mcaps"):
        assert _left(cache, stem) == {PENDING, *STALE}, stem
    assert _left(cache, "l3_facts") == {PENDING, *STALE[-3:]}          # the other group is still pruned


def test_a_scheduler_dry_run_writes_no_mark_and_deletes_nothing(sched, tmp_path):
    cache = tmp_path / "cache"
    _fill(cache, "l3_facts")
    _record(sched["out"], ls.file_name("l3"))
    sched["make"](dry_run=True).prune_group_caches()
    assert not _marks(cache)
    assert _left(cache, "l3_facts") == {PENDING, *STALE}


def test_a_scheduler_with_pruning_off_still_marks_and_deletes_nothing(sched, tmp_path):
    """``--output-dir`` alone may freeze a coverage in the shared cache; only the mark tells a later
    default run that the file is needed."""
    cache = tmp_path / "cache"
    _fill(cache, "l3_facts")
    _record(sched["out"], ls.file_name("l3"))
    sched["make"](prune_caches=False).prune_group_caches()
    assert _marks(cache) == {f"l3_facts_{PENDING}.pkl.keep"}
    assert _left(cache, "l3_facts") == {PENDING, *STALE}


def test_no_trading_calendar_still_marks_and_deletes_nothing(sched, tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    _fill(cache, "l3_facts")
    _record(sched["out"], ls.file_name("l3"))
    monkeypatch.setattr("shared.market_hours.is_nyse_trading_day", lambda d: None)
    sched["make"]().prune_group_caches()
    assert _marks(cache) == {f"l3_facts_{PENDING}.pkl.keep"}
    assert _left(cache, "l3_facts") == {PENDING, *STALE}


# -- the sleeve builder's pruner ----------------------------------------------

def _builder(lab):
    b = lab["builder"](NIGHT)
    _fill(b.symbol_cache_dir, "l7_events")
    _record(lab["out"], "l7_earnings_drift")
    return b


def test_another_output_dir_cannot_delete_a_marked_l7_cache(lab, tmp_path):
    b = _builder(lab)
    b._prune_l7_caches(L7_END)                                         # the live lab marks what it needs
    assert _marks(b.symbol_cache_dir) == {f"l7_events_{PENDING}.pkl.keep"}
    _fill(b.symbol_cache_dir, "l7_events")
    other = replace(b, output_dir=tmp_path / "other")
    assert other.prune_caches and other.symbol_cache_dir == b.symbol_cache_dir
    other._prune_l7_caches(L7_END)
    assert _left(b.symbol_cache_dir, "l7_events") == {PENDING, *STALE[-3:]}


def test_the_builder_and_the_scheduler_read_each_others_marks(sched, tmp_path):
    cache = tmp_path / "cache"
    _fill(cache, "l7_events")
    _record(sched["out"], "l7_earnings_drift")
    sched["make"]().prune_group_caches()
    _fill(cache, "l7_events")
    sb.prune_l7_event_caches(cache, L7_END)                            # no record, no protect
    assert _left(cache, "l7_events") == {PENDING, *STALE[-3:]}


def test_a_builder_mark_that_cannot_be_written_deletes_nothing(lab, monkeypatch, caplog):
    b = _builder(lab)
    _fail_marks(monkeypatch, "l7_events")
    with caplog.at_level("WARNING", logger="lab_sleeve_build"):
        b._prune_l7_caches(L7_END)
    assert _left(b.symbol_cache_dir, "l7_events") == {PENDING, *STALE}
    assert any("l7: caches not pruned" in r.getMessage() for r in caplog.records)


def test_a_builder_dry_run_writes_no_mark_and_deletes_nothing(lab):
    b = replace(_builder(lab), dry_run=True)
    b._prune_l7_caches(L7_END)
    assert not _marks(b.symbol_cache_dir)
    assert _left(b.symbol_cache_dir, "l7_events") == {PENDING, *STALE}


def test_a_builder_with_pruning_off_still_marks_and_deletes_nothing(lab):
    b = replace(_builder(lab), prune_caches=False)
    b._prune_l7_caches(L7_END)
    assert _marks(b.symbol_cache_dir) == {f"l7_events_{PENDING}.pkl.keep"}
    assert _left(b.symbol_cache_dir, "l7_events") == {PENDING, *STALE}


def test_a_builder_that_may_prune_does(lab):
    """The control for the two tests above: the same setup is otherwise pruned."""
    b = _builder(lab)
    b._prune_l7_caches(L7_END)
    assert _left(b.symbol_cache_dir, "l7_events") == {PENDING, *STALE} - set(PRUNED)


# -- one CLI rule -------------------------------------------------------------

@pytest.mark.parametrize("output_arg, cache_arg, prunes", [
    (None, None, True),
    (None, Path("c"), True),
    (Path("o"), Path("c"), True),
    (Path("o"), None, False),
])
def test_may_prune_caches(output_arg, cache_arg, prunes):
    assert ls.may_prune_caches(output_arg, cache_arg) is prunes


@pytest.mark.parametrize("answer", [True, False])
def test_both_clis_ask_the_one_rule(sched, tmp_path, monkeypatch, answer):
    from settings import settings

    asked, seen = [], []
    monkeypatch.setattr(ls, "may_prune_caches", lambda o, c: asked.append((o, c)) or answer)
    monkeypatch.setattr(settings, "LOCAL_DATA_ROOT", str(tmp_path / "root"))
    monkeypatch.setattr(ls.Scheduler, "run_pass", lambda self: seen.append(self.prune_caches) or [])
    monkeypatch.setattr(sb, "_default_paths", lambda: (tmp_path / "out", tmp_path / "caches"))
    monkeypatch.setattr(sb.SleeveBuilder, "run", lambda self: seen.append(self.prune_caches) or [])
    out = tmp_path / "o"
    args = ["--output-dir", str(out), "--dry-run"]
    assert ls.main(args, runner=sched["runner"], notifier=lambda *a: None, now_utc=NOW) == 0
    assert sb.main(["--run", *args]) == 0
    assert asked == [(out, None), (out, None)]
    assert seen == [answer, answer]
