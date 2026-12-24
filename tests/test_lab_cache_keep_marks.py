"""The keep marks that travel with the lab's dated caches.

The cache folder is machine-wide, but coverage records live under ``OUTPUT_DIR``, which env or ``.env``
can change per checkout. A run that sees no records must still not delete a cache another output dir's
frozen read or pending ``--freeze`` needs, so an empty ``<stem>_<end>.pkl.keep`` is left beside each cache
a record names, and every pruner honours it. Every scheduler pass but a dry run writes marks (at the
coverage freeze, at pass start and before pruning); the sleeve builder alone marks L7 only when it
reaches L7's rows.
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
from tests.test_lab_scheduler import END, NOW, sched  # noqa: F401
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


@pytest.mark.parametrize("record", ["{not json", "{}", '{"end": "soon"}', "[]", "null"])
def test_a_coverage_record_without_a_readable_end_raises(tmp_path, record):
    path = tmp_path / "l7_earnings_drift_coverage.json"
    assert lab_files.coverage_record_ends(path) == []            # no record: no date is needed
    path.write_text(record)
    with pytest.raises((ValueError, KeyError, TypeError)):
        lab_files.coverage_record_ends(path)


def test_keep_record_caches_marks_every_stem_for_the_records_end(tmp_path):
    path, cache = tmp_path / "coverage.json", tmp_path / "cache"
    path.write_text(json.dumps({"end": PENDING}))
    assert lab_files.keep_record_caches(cache, path, ["l8_facts", "l8_mcaps"]) == [PENDING]
    assert _marks(cache) == {f"{stem}_{PENDING}.pkl.keep" for stem in ("l8_facts", "l8_mcaps")}


def test_keep_record_caches_without_a_record_marks_nothing(tmp_path):
    cache = tmp_path / "cache"
    assert lab_files.keep_record_caches(cache, tmp_path / "coverage.json", ["l3_facts"]) == []
    assert not cache.exists()


def test_keep_record_caches_raises_on_an_unreadable_record_or_an_unwritable_mark(tmp_path, monkeypatch):
    path, cache = tmp_path / "coverage.json", tmp_path / "cache"
    path.write_text("{not json")
    with pytest.raises(ValueError):
        lab_files.keep_record_caches(cache, path, ["l3_facts"])
    assert not _marks(cache)
    path.write_text(json.dumps({"end": PENDING}))
    _fail_marks(monkeypatch, "l3_facts")
    with pytest.raises(OSError):
        lab_files.keep_record_caches(cache, path, ["l3_facts"])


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
    assert _marks(cache) == {f"{stem}_{PENDING}.pkl.keep" for stem in ("l3_facts", "l8_facts_v2")}


def test_a_scheduler_mark_that_cannot_be_written_deletes_nothing_of_that_group(
        sched, tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    _fill(cache, "l3_facts", "l8_facts_v2")
    for study in ("l3", "l8"):
        _record(sched["out"], ls.file_name(study))
    _fail_marks(monkeypatch, "l8_facts_v2")
    sched["make"]().prune_group_caches()
    assert _left(cache, "l8_facts_v2") == {PENDING, *STALE}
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


def test_the_record_alone_still_protects_from_the_scheduler_without_a_mark(sched, tmp_path, monkeypatch):
    """Defence in depth: the record's end is also passed as ``protect``."""
    cache = tmp_path / "cache"
    _fill(cache, "l3_facts")
    _record(sched["out"], ls.file_name("l3"))
    monkeypatch.setattr(lab_files, "keep_dated_cache", lambda *a: None)
    sched["make"]().prune_group_caches()
    assert not _marks(cache)
    assert _left(cache, "l3_facts") == {PENDING, *STALE[-3:]}


# -- the scheduler marks before a pass can die ----------------------------------

def _die(*_args):
    raise KeyboardInterrupt


def test_a_pass_that_dies_after_a_coverage_freeze_has_already_marked_its_caches(sched, tmp_path):
    cache = tmp_path / "cache"
    runs = []

    def die_after_the_reads(_sched):
        runs.append(1)
        if len(runs) == 2:                                         # the repeat run, after a read froze
            raise KeyboardInterrupt
        return []

    with pytest.raises(KeyboardInterrupt):
        sched["make"](sleeve_stage=die_after_the_reads).run_pass()  # never reaches the end-of-pass pruning
    assert {f"{stem}_{END}.pkl.keep" for stem in ("l3_facts", "l7_events", "l8_facts_v2")} <= _marks(cache)
    for d in (END, "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"):
        (cache / f"l3_facts_{d}.pkl").write_bytes(b"x")
    other = replace(sched["make"](now_utc=LATER), output_dir=tmp_path / "other")
    other.prune_group_caches()
    assert _left(cache, "l3_facts") == {END, "2026-12-02", "2026-12-03", "2026-12-04"}


def test_no_coverage_is_frozen_when_its_mark_cannot_be_written(sched, tmp_path, monkeypatch):
    failing = "l8_facts_v2"
    record = lab_guards.coverage_path(sched["out"], ls.file_name("l8"))
    with monkeypatch.context() as m:
        _fail_marks(m, failing)
        events = sched["make"]().run_pass()
        assert not record.exists()
        assert any(e.study == "l8" and e.kind == "error" and "no space left" in e.detail for e in events)
        assert lab_guards.coverage_path(sched["out"], ls.file_name("l3")).exists()   # the others freeze
    sched["make"]().run_pass()                                      # retried by the next pass
    assert record.exists()
    assert f"{failing}_{END}.pkl.keep" in _marks(tmp_path / "cache")


def test_a_coverage_pass_that_freezes_nothing_leaves_no_mark(sched, tmp_path):
    """A mark is permanent: one per failed pass would let the cache grow without bound."""
    sched["runner"].fail = {"l3"}
    sched["make"]().run_pass()
    assert not lab_guards.coverage_path(sched["out"], ls.file_name("l3")).exists()
    assert not list((tmp_path / "cache").glob("l3_facts_*.keep"))


@pytest.mark.parametrize("prune", [True, False])
def test_a_pass_marks_every_recorded_cache_before_it_runs_anything(sched, tmp_path, prune):
    """A record left unmarked (a crash, or a freeze by older code) is marked at pass start."""
    _record(sched["out"], ls.file_name("l8"))
    with pytest.raises(KeyboardInterrupt):
        sched["make"](runner=_die, prune_caches=prune).run_pass()
    assert _marks(tmp_path / "cache") == {f"{stem}_{PENDING}.pkl.keep" for stem in ("l8_facts_v2",)}


def test_an_unreadable_record_at_pass_start_is_logged_and_the_others_are_still_marked(sched, tmp_path, caplog):
    _record(sched["out"], ls.file_name("l8"))
    lab_guards.coverage_path(sched["out"], ls.file_name("l3")).write_text("{not json")
    with caplog.at_level("WARNING", logger=ls.logger.name), pytest.raises(KeyboardInterrupt):
        sched["make"](runner=_die).run_pass()
    assert f"l8_facts_v2_{PENDING}.pkl.keep" in _marks(tmp_path / "cache")
    assert any("l3: keep marks not written" in r.getMessage() for r in caplog.records)


def test_a_dry_run_pass_writes_no_mark(sched, tmp_path):
    _record(sched["out"], ls.file_name("l3"))
    sched["make"](dry_run=True).run_pass()
    assert not _marks(tmp_path / "cache")


def test_the_end_of_pass_retries_a_mark_that_failed_at_the_start_even_with_pruning_off(
        sched, tmp_path, monkeypatch):
    """The backstop in ``prune_group_caches``, reached through ``run_pass``."""
    path = lab_guards.coverage_path(sched["out"], ls.file_name("l3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"end": PENDING, "frozen_at": NOW.isoformat(), "short_rebalances": 0}))
    name, real, failed = f"l3_facts_{PENDING}.pkl.keep", lab_files.write_once, []

    def write_once(target, text):
        if Path(target).name == name and not failed:
            failed.append(target)
            raise OSError("no space left on device")
        return real(target, text)

    monkeypatch.setattr(lab_files, "write_once", write_once)
    sched["make"](prune_caches=False, sleeve_stage=lambda s: []).run_pass()
    assert failed and name in _marks(tmp_path / "cache")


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


def test_the_scheduler_reads_the_builders_marks(lab, tmp_path):
    b = _builder(lab)
    b._prune_l7_caches(L7_END)
    _fill(b.symbol_cache_dir, "l7_events")
    other = ls.Scheduler(output_dir=tmp_path / "other", cache_dir=b.symbol_cache_dir, now_utc=LATER)
    other.prune_group_caches()                                         # no record there, no protect
    assert _left(b.symbol_cache_dir, "l7_events") == {PENDING, *STALE[-3:]}


def test_the_record_alone_still_protects_from_the_builder_without_a_mark(lab, monkeypatch):
    """Defence in depth: the record's end is also passed as ``protect``."""
    b = _builder(lab)
    monkeypatch.setattr(lab_files, "keep_dated_cache", lambda *a: None)
    b._prune_l7_caches(L7_END)
    assert not _marks(b.symbol_cache_dir)
    assert _left(b.symbol_cache_dir, "l7_events") == {PENDING, *STALE} - set(PRUNED)


def test_a_builder_run_with_pruning_off_marks_when_it_reaches_l7s_rows(lab):
    b = replace(_builder(lab), prune_caches=False)
    b.events_fetch = lambda _symbol: []
    b.run()
    assert _marks(b.symbol_cache_dir) == {f"l7_events_{PENDING}.pkl.keep"}
    assert {PENDING, *STALE} <= _left(b.symbol_cache_dir, "l7_events")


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
