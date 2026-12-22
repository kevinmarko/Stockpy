"""L7 ``/earnings`` fetch reuse in the paper lab's nightly sleeve builder (batch review 17 br006
follow-up, docs/experiments/l7_earnings_drift.md dated note of 2026-12-03).

The builder keeps each name's last FMP rows in ``l7_events_store.json`` and fetches a name again only
when ``lab_events.l7_refetch_reason`` says those rows may have changed. These tests pin that reuse
never changes what a lab sleeve is told to hold: reused rows give byte-identical targets and estimate
snapshots to a full refetch, nothing dated after the pinned session can reach its book, and a failed
refetch stays a failed fetch (no target), never "no events" or a stale row. Offline: synthetic bars and
rows, a counting fake for the vendor call."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from execution import lab_eligibility as le
from execution import lab_files
from scripts import lab_sleeve_build as sb
from tests.test_lab_sleeve_build import (CAL, COST, FILL, NAMES, NIGHT, SIGNAL, VIX,  # noqa: F401
                                         _freeze, lab, make_bars, truncate)
from tests.test_lab_sleeve_build_l7_l8 import NIGHT2, L7_ALL, l7_loader
from validation import lab_events
from validation.lab_events import L7ReuseParams, l7_max_age_days, l7_refetch_reason, l7_reuse_plan

P = date(2019, 4, 1)          # the pinned session of NIGHT2
D = date.fromisoformat


def row(sym, d, actual, est=1.0):
    return {"symbol": sym, "event_date": d, "eps_actual": actual, "eps_estimated": est,
            "revenue_actual": None, "revenue_estimated": None}


# ---------------------------------------------------------------------------
# The policy, on known answers
# ---------------------------------------------------------------------------

def _quiet(pinned=P):
    """A name that reported long ago with its next report far off."""
    return [row("Q", (pinned - timedelta(days=60)).isoformat(), 1.0),
            row("Q", (pinned + timedelta(days=40)).isoformat(), None)]


def _fresh_stamp(pinned=P):
    return pinned - timedelta(days=1)


def test_a_quiet_name_is_reused():
    assert l7_refetch_reason("Q", _quiet(), _fresh_stamp(), P) is None


@pytest.mark.parametrize("offset,expected", [(1, "upcoming"), (14, "upcoming"), (15, None), (0, "settling"),
                                             (-3, "settling"), (-4, None)])
def test_the_report_windows_have_exact_edges(offset, expected):
    # A row with its actual in, so only the date window can fire (a null actual would add pending_actual).
    rows = _quiet() + [row("Q", (P + timedelta(days=offset)).isoformat(), 1.0)]
    assert l7_refetch_reason("Q", rows, _fresh_stamp(), P) == expected


@pytest.mark.parametrize("offset,expected", [(-4, "pending_actual"), (-14, "pending_actual"), (-15, None)])
def test_a_report_still_waiting_for_its_actual_is_refetched_until_the_window_ends(offset, expected):
    rows = _quiet() + [row("Q", (P + timedelta(days=offset)).isoformat(), None)]
    assert l7_refetch_reason("Q", rows, _fresh_stamp(), P) == expected


def test_no_stored_rows_is_a_refetch_and_a_bad_stamp_fails_closed():
    assert l7_refetch_reason("Q", None, "2019-03-31", P) == "no_entry"
    assert l7_refetch_reason("Q", _quiet(), "not-a-date", P) == "bad_stamp"
    assert l7_refetch_reason("Q", _quiet(), "2019-04-02", P) == "bad_stamp"      # fetched after the pinned session


def test_no_listed_next_report_is_refetched_once_it_could_be_due():
    # Nothing listed after the latest report: the earliest the next can fall is latest + 60 days, which
    # enters the 14-day window when the latest is 46 or more days old.
    def only(days_ago):
        return [row("Q", (P - timedelta(days=days_ago)).isoformat(), 1.0)]
    assert l7_refetch_reason("Q", only(45), _fresh_stamp(), P) is None
    assert l7_refetch_reason("Q", only(46), _fresh_stamp(), P) == "next_unknown"
    assert l7_refetch_reason("Q", only(80), _fresh_stamp(), P) == "next_unknown"
    # A name whose latest report is older than 200 days is not an active reporter: only the age cap.
    assert l7_refetch_reason("Q", only(201), _fresh_stamp(), P) is None
    assert l7_refetch_reason("Q", only(200), _fresh_stamp(), P) == "next_unknown"


def test_a_name_with_no_dated_rows_is_always_due():
    # Audit finding A: an empty answer (a new listing, or FMP not yet listing it) must not be reused for
    # 7-13 nights: its first report row can appear any night and needs its pre-report snapshot.
    assert l7_refetch_reason("Q", [], _fresh_stamp(), P) == "no_dated_rows"
    assert l7_refetch_reason("Q", [{"symbol": "Q", "event_date": None, "eps_actual": 1.0}], _fresh_stamp(), P) \
        == "no_dated_rows"
    assert l7_refetch_reason("Q", [{"event_date": "garbage"}], _fresh_stamp(), P) == "no_dated_rows"


def test_a_malformed_stored_row_never_raises_it_is_ignored_or_refetched():
    # Audit finding B: policy level (a non-mapping element is not a dated row).
    assert l7_refetch_reason("Q", [1, "x", None], _fresh_stamp(), P) == "no_dated_rows"
    assert l7_refetch_reason("Q", _quiet() + [1], _fresh_stamp(), P) is None


def test_the_age_cap_is_deterministic_staggered_and_bounded():
    caps = {s: l7_max_age_days(s) for s in NAMES}
    assert all(7 <= c <= 13 for c in caps.values())
    assert len(set(caps.values())) > 3                                             # spread over the days
    assert caps == {s: l7_max_age_days(s) for s in NAMES}
    cap = caps["S01"]
    rows = _quiet()
    assert l7_refetch_reason("S01", rows, P - timedelta(days=cap - 1), P) is None
    assert l7_refetch_reason("S01", rows, P - timedelta(days=cap), P) == "max_age"


def test_the_plan_splits_reuse_from_refetch_with_reasons():
    store = {"A": {"fetched_on": "2019-03-31", "rows": _quiet()},
             "B": {"fetched_on": "2019-03-31", "rows": _quiet() + [row("B", "2019-04-05", None)]},
             "C": {"fetched_on": "2019-03-31", "rows": "garbage"}}
    reuse, refetch = l7_reuse_plan(["A", "B", "C", "D"], store, P)
    assert reuse == ["A"] and refetch == {"B": "upcoming", "C": "no_entry", "D": "no_entry"}


def test_the_store_filename_is_not_one_the_dated_cache_pruner_touches(tmp_path):
    dated = tmp_path / "l7_events_2019-01-01.pkl"
    for p in (dated, tmp_path / sb.L7_STORE_NAME):
        p.write_bytes(b"x")
    # keep nothing: every file the pattern matches is deleted, so what survives did not match
    removed = lab_files.prune_dated_caches(tmp_path, "l7_events", "2019-03-29", keep=0, max_age_days=0)
    assert removed == [dated.name]
    assert (tmp_path / sb.L7_STORE_NAME).exists()


# ---------------------------------------------------------------------------
# The builder: a counting vendor and two nights
# ---------------------------------------------------------------------------

class Vendor:
    """FMP's ``/earnings`` answer per symbol, counting every call. ``fail`` maps a symbol to None
    (a failed fetch) or an exception to raise."""

    def __init__(self, rows):
        self.rows = rows
        self.calls = []
        self.fail = {}

    def __call__(self, sym):
        self.calls.append(sym)
        if sym in self.fail:
            if isinstance(self.fail[sym], Exception):
                raise self.fail[sym]
            return self.fail[sym]
        return self.rows.get(sym)


A_LATE, B_UP, C_FAR = "S03", "S07", "S11"      # three names the vendor changes (or not) between the nights


def vendor_rows(night):
    """Night 1 (pinned 2019-03-29) or night 2 (pinned 2019-04-01). Every name but A_LATE reported on 2019-01-15 and
    lists its next report on 2019-04-30 (outside the 14-day window). Between the nights the vendor
    changes only inside the windows: A_LATE's 03-29 report gets its actual, B_UP's 04-10 estimate is
    revised. C_FAR (05-02, beyond the window) is listed identically on both nights."""
    out = {}
    for k, n in enumerate(NAMES):
        out[n] = ([row(n, "2019-01-15", 1.0 + 0.01 * k)] if n != A_LATE else []) + [row(n, "2019-04-30", None, 1.0)]
    out[A_LATE] += [row(A_LATE, "2019-03-29", 1.3 if night == 2 else None)]   # its only report: held once the actual is in
    out[B_UP] += [row(B_UP, "2019-04-10", None, 1.05 if night == 2 else 1.0)]
    out[C_FAR] += [row(C_FAR, "2019-05-02", None, 2.0)]
    return out


def make_builder(lab, tmp_path, tag, vendor, now):
    """An independent builder (own output and cache folders) that trades only L7."""
    out = tmp_path / f"out_{tag}"
    if not (out / "lab_studies").exists():          # the same tag is the same folders, the next night
        (out / "lab_studies").mkdir(parents=True)
        src = lab["out"] / "lab_studies"
        for name in ("lab_candidates.txt", "lab_exclusions.txt"):
            (out / "lab_studies" / name).write_text((src / name).read_text())
        _freeze(out, "l7_earnings_drift", ["all_reporters", "top_surprise"])
    b = sb.SleeveBuilder(output_dir=out, cache_dir=tmp_path / f"cache_{tag}", now_utc=now,
                         candidates_file=lambda: out / "lab_studies" / "lab_candidates.txt",
                         exclusions_file=lambda: out / "lab_studies" / "lab_exclusions.txt", fetch=lab["fetch"],
                         vix_reader=lambda: VIX, guards_fn=lambda _o: {})
    b.events_fetch = vendor
    return b


def _files(out: Path, sub: str):
    base = out / "lab_sleeves" / sub
    return {str(p.relative_to(base)): p.read_bytes() for p in sorted(base.rglob("*.json"))}


def _store(b):
    return json.loads((b.symbol_cache_dir / sb.L7_STORE_NAME).read_text())["items"]


def _errors(events):
    return [e for e in events if e.kind == "error"]


def test_reused_rows_give_byte_identical_targets_and_snapshots_to_a_full_refetch(lab, tmp_path):
    v1, v2 = Vendor(vendor_rows(1)), Vendor(vendor_rows(2))
    # Reuse: night 1 fills the store, night 2 reuses it for every name the vendor did not touch.
    r1 = make_builder(lab, tmp_path, "reuse", v1, NIGHT)
    assert not _errors(r1.run())
    assert sorted(v1.calls) == sorted(NAMES)                       # night 1 is a full fetch (empty store)
    r2 = make_builder(lab, tmp_path, "reuse", v2, NIGHT2)          # same folders, the next night
    assert not _errors(r2.run())
    assert sorted(set(v2.calls)) == sorted([A_LATE, B_UP]), v2.calls   # only the two names with a report near
    assert r2.l7_fetch_stats["reasons"] == {"settling": 1, "upcoming": 1}
    # Full refetch: the same two nights with the store removed before each.
    f1v, f2v = Vendor(vendor_rows(1)), Vendor(vendor_rows(2))
    f1 = make_builder(lab, tmp_path, "full", f1v, NIGHT)
    assert not _errors(f1.run())
    (f1.symbol_cache_dir / sb.L7_STORE_NAME).unlink()
    for p in f1.symbol_cache_dir.glob("l7_events_*.pkl"):
        p.unlink()
    f2 = make_builder(lab, tmp_path, "full", f2v, NIGHT2)
    assert not _errors(f2.run())
    assert sorted(set(f2v.calls)) == sorted(NAMES)                 # a full refetch fetched every name
    assert len(v2.calls) < len(f2v.calls)
    # Targets (both arms, both nights) and the pre-report estimate snapshots: byte for byte.
    t_reuse, t_full = _files(r1.output_dir, "targets"), _files(f1.output_dir, "targets")
    l7 = {k: v for k, v in t_reuse.items() if "l7_earnings_drift" in k}
    assert l7 and l7 == {k: v for k, v in t_full.items() if "l7_earnings_drift" in k}
    e_reuse, e_full = _files(r1.output_dir, sb.ESTIMATES_DIRNAME), _files(f1.output_dir, sb.ESTIMATES_DIRNAME)
    assert e_reuse and e_reuse == e_full
    est = json.loads(sb.estimates_path(r1.output_dir, B_UP).read_text())
    assert est["2019-04-10"]["eps_estimated"] == 1.05              # the revision before the report was seen
    # The late name's actual was caught up through the refetch (it is in a book on both sides).
    rec = json.loads(sb.target_path(r1.output_dir, L7_ALL, FILL).read_text())
    assert A_LATE in rec["weights"] and rec["catch_up"] is True


def test_a_second_pass_the_same_night_fetches_nothing_more(lab, tmp_path):
    v = Vendor(vendor_rows(1))
    b = make_builder(lab, tmp_path, "same", v, NIGHT)
    b.run()
    n = len(v.calls)
    again = make_builder(lab, tmp_path, "same", v, NIGHT)
    again.run()
    assert len(v.calls) == n


def test_the_pass_reports_how_many_names_were_fetched(lab, tmp_path):
    b = make_builder(lab, tmp_path, "report", Vendor(vendor_rows(1)), NIGHT)
    ev = [e for e in b.run() if e.kind == "estimates_snapshot"]
    assert ev and f"requested for {len(NAMES)} of {len(NAMES)} names" in ev[0].detail and "reused" in ev[0].detail


# ---------------------------------------------------------------------------
# Lookahead: nothing dated after the pinned session reaches its book
# ---------------------------------------------------------------------------

END = "2019-03-29"


def _future_perturbed(rows):
    """Every row dated after the pinned session set to an extreme actual, plus new rows dated just after it
    (a Saturday and the next sessions), which would enter at FILL if they leaked."""
    out = {}
    for n, rs in rows.items():
        mod = [({**r, "eps_actual": 50.0} if r["event_date"] > END else r) for r in rs]
        mod += [row(n, "2019-03-30", 50.0, 1.0), row(n, "2019-04-02", 50.0, 1.0), row(n, "2019-04-03", 50.0, 1.0)]
        out[n] = mod
    return out


def _l7_book_through_fill(lab, tmp_path, tag, store_rows, vendor_rows_now):
    """L7's schedules at SIGNAL through the builder's own loader (``_l7_rows`` with reuse): the store holds
    ``store_rows`` as fetched the night before, the vendor now answers ``vendor_rows_now``."""
    prior = make_builder(lab, tmp_path, tag, Vendor(store_rows), NIGHT)
    prior._l7_rows(list(NAMES), "2019-03-28")                      # the earlier night's fetch fills the store
    now = make_builder(lab, tmp_path, tag, Vendor(vendor_rows_now), NIGHT)
    fam = sb.family_schedules("l7", truncate(lab["data"], SIGNAL), {"SPY"}, None, COST, extra_sessions=[FILL],
                              l7_loader=now._l7_loader(END))
    return {arm: {d: w for d, w in s.items() if d <= FILL} for arm, s in fam["schedules"].items()}, now


def _assert_book_unchanged(lab, tmp_path, tag):
    base_rows = vendor_rows(1)
    clean, _ = _l7_book_through_fill(lab, tmp_path, tag + "_c", base_rows, base_rows)
    moved, now = _l7_book_through_fill(lab, tmp_path, tag + "_m", base_rows, _future_perturbed(base_rows))
    assert clean["all_reporters"], "the fixture must produce a book, or the test proves nothing"
    assert moved == clean
    return now


def test_future_earnings_rows_cannot_change_a_past_pinned_sessions_book(lab, tmp_path):
    now = _assert_book_unchanged(lab, tmp_path, "perturb")
    # The perturbation really went through the vendor: names with a report near were fetched (and saw it),
    # and quiet names were reused (and could not).
    assert now.l7_fetch_stats["reused"] > 0 and now.l7_fetch_stats["refetched"] > 0


def test_the_perturbation_test_catches_a_leak(lab, tmp_path, monkeypatch):
    # Mutation check: a deliberately leaky usable_events (ignores as_of) must fail the same assertion.
    real = lab_events.usable_events
    monkeypatch.setattr(lab_events, "usable_events", lambda rows, *, as_of=None, params=L7ReuseParams: real(
        rows, as_of=None, params=lab_events.L7Params()))
    with pytest.raises(AssertionError):
        _assert_book_unchanged(lab, tmp_path, "leak")


# ---------------------------------------------------------------------------
# A failed refetch stays a failed fetch
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("failure", [None, RuntimeError("boom")], ids=["none", "raises"])
def test_a_failed_refetch_writes_no_target_and_is_never_replaced_by_stored_rows(lab, tmp_path, failure):
    v1 = Vendor(vendor_rows(1))
    b1 = make_builder(lab, tmp_path, "fail", v1, NIGHT)
    assert not _errors(b1.run())
    before = _store(b1)[A_LATE]
    assert before["fetched_on"] == "2019-03-29"
    v2 = Vendor(vendor_rows(2))
    v2.fail[A_LATE] = failure                                       # in its report window: it must be refetched
    b2 = make_builder(lab, tmp_path, "fail", v2, NIGHT2)
    events = b2.run()
    errs = [e for e in _errors(events) if e.subject == "l7"]
    assert errs and "fetch incomplete" in errs[0].detail and "retried next pass" in errs[0].detail
    assert not sb.target_path(b1.output_dir, L7_ALL, FILL).exists()          # no target from a partial fetch
    assert b2.l7_fetch_stats["failed"] >= 1
    assert _store(b2)[A_LATE] == before                             # not overwritten, and not marked fresh
    assert A_LATE in v2.calls
    # The next clean pass writes the target and refreshes the entry.
    v3 = Vendor(vendor_rows(2))
    b3 = make_builder(lab, tmp_path, "fail", v3, NIGHT2)
    assert not _errors(b3.run())
    assert sb.target_path(b1.output_dir, L7_ALL, FILL).exists()
    assert _store(b3)[A_LATE]["fetched_on"] == "2019-04-01"


def test_a_failed_name_keeps_its_old_stamp_so_it_is_due_again(lab, tmp_path):
    b = make_builder(lab, tmp_path, "due", Vendor(vendor_rows(1)), NIGHT)
    b.run()
    store = _store(b)
    cap = l7_max_age_days("S01")
    # Aged past its cap, the fetch fails: still due on the next call (stamp unchanged), never reused.
    b.symbol_cache_dir.joinpath(sb.L7_STORE_NAME).write_text(json.dumps(
        {"kind": sb.L7_STORE_KIND, "version": sb.L7_STORE_VERSION,
         "items": {**store, "S01": {**store["S01"], "fetched_on": (P - timedelta(days=cap + 1)).isoformat()}}}))
    v = Vendor(vendor_rows(2))
    v.fail["S01"] = None
    b.events_fetch = v
    rows = b._l7_rows(["S01", "S02"], "2019-04-01")
    assert rows["S01"] is None and rows["S02"] is not None
    assert _store(b)["S01"]["fetched_on"] == (P - timedelta(days=cap + 1)).isoformat()
    assert l7_refetch_reason("S01", _store(b)["S01"]["rows"], _store(b)["S01"]["fetched_on"], P) == "max_age"
    from scripts import lab_backtest as bt
    assert bt.fetch_failures(rows, ["S01", "S02"])["failed_symbols"] == ["S01"]     # a frozen read refuses it


@pytest.mark.parametrize("content", ["not json {", json.dumps({"kind": "other", "version": 1, "items": {}}),
                                     json.dumps({"kind": sb.L7_STORE_KIND, "version": 99, "items": {}}),
                                     json.dumps([1, 2])], ids=["garbage", "kind", "version", "shape"])
def test_a_bad_store_means_a_full_fetch_and_is_rewritten(lab, tmp_path, content):
    b = make_builder(lab, tmp_path, "bad", Vendor(vendor_rows(1)), NIGHT)
    path = b.symbol_cache_dir / sb.L7_STORE_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    v = Vendor(vendor_rows(1))
    b.events_fetch = v
    rows = b._l7_rows(list(NAMES), "2019-03-29")
    assert sorted(v.calls) == sorted(NAMES) and all(rows[n] for n in NAMES)
    assert set(_store(b)) == set(NAMES)


def test_an_unwritable_store_never_stops_the_pass(lab, tmp_path, monkeypatch):
    b = make_builder(lab, tmp_path, "ro", Vendor(vendor_rows(1)), NIGHT)
    monkeypatch.setattr(sb.lab_files, "replace_atomic", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    assert all(b._l7_rows(list(NAMES), "2019-03-29")[n] for n in NAMES)


# ---------------------------------------------------------------------------
# The saving, on a fixture (not a measurement of FMP traffic)
# ---------------------------------------------------------------------------

def _calendar_vendor(names, state):
    """Each name reports every 63 sessions (staggered). The vendor lists its past reports with their actuals
    and only the next report (actual null), as FMP does; ``state['day']`` is the session being pinned."""
    sessions = [d.date() for d in CAL]
    reports = {n: [sessions[i] for i in range(5 * k, len(sessions), 63)] for k, n in enumerate(names)}

    def fetch(sym):
        today = state["day"]
        past = [row(sym, d.isoformat(), 1.0) for d in reports[sym] if d <= today]
        nxt = next((d for d in reports[sym] if d > today), None)
        return past + ([row(sym, nxt.isoformat(), None)] if nxt else [])
    return fetch


def test_over_a_quarter_of_nights_the_builder_fetches_far_fewer_names(lab, tmp_path):
    state = {"day": None}
    fetch = _calendar_vendor(NAMES, state)
    calls = []

    def counting(sym):
        calls.append(sym)
        return fetch(sym)

    b = make_builder(lab, tmp_path, "sim", counting, NIGHT)
    days = [d.date() for d in CAL if date(2018, 1, 2) <= d.date() <= date(2018, 4, 2)]       # ~63 sessions
    for day in days:
        state["day"] = day
        rows = b._l7_rows(list(NAMES), day.isoformat())
        assert all(rows[n] is not None for n in NAMES)
    full = len(days) * len(NAMES)
    assert len(calls) < 0.55 * full, (len(calls), full)             # night 1 is the full fetch, included


# ---------------------------------------------------------------------------
# Audit follow-ups: corrupt entries, dry runs, growth
# ---------------------------------------------------------------------------

def test_a_corrupt_entry_in_a_well_shaped_store_is_dropped_not_fatal(lab, tmp_path):
    # Audit finding B: rows that are not dicts must mean "fetch it", never an exception that wedges L7.
    b = make_builder(lab, tmp_path, "entry", Vendor(vendor_rows(1)), NIGHT)
    b._l7_rows(list(NAMES), "2019-03-28")
    store = _store(b)
    store["S01"] = {"fetched_on": "2019-03-28", "rows": [1, "x"]}
    store["S02"] = {"fetched_on": "2019-03-28", "rows": "nope"}
    (b.symbol_cache_dir / sb.L7_STORE_NAME).write_text(json.dumps(
        {"kind": sb.L7_STORE_KIND, "version": sb.L7_STORE_VERSION, "items": store}))
    assert "S01" not in sb.read_l7_store(b.symbol_cache_dir / sb.L7_STORE_NAME)
    v = Vendor(vendor_rows(1))
    b.events_fetch = v
    rows = b._l7_rows(["S01", "S02", "S04"], "2019-03-29")
    assert {"S01", "S02"} <= set(v.calls) and all(rows[n] for n in ("S01", "S02", "S04"))
    assert _store(b)["S01"]["fetched_on"] == "2019-03-29"                      # rewritten clean


def test_a_dry_run_writes_no_store(lab, tmp_path):
    # Audit finding D: --dry-run is "compute, write and push nothing"; the store is a new durable file.
    b = make_builder(lab, tmp_path, "dry", Vendor(vendor_rows(1)), NIGHT)
    b.dry_run = True
    rows = b._l7_rows(list(NAMES), "2019-03-29")
    assert all(rows[n] for n in NAMES)
    assert not (b.symbol_cache_dir / sb.L7_STORE_NAME).exists()


def test_entries_for_names_that_left_the_candidates_are_dropped_after_60_days(lab, tmp_path):
    # Audit finding E: the store does not grow without bound.
    b = make_builder(lab, tmp_path, "grow", Vendor(vendor_rows(1)), NIGHT)
    b._l7_rows(["S01", "S02"], "2019-03-29")
    store = _store(b)
    store["GONE"] = {"fetched_on": (P - timedelta(days=61)).isoformat(), "rows": _quiet()}
    store["RECENT"] = {"fetched_on": (P - timedelta(days=59)).isoformat(), "rows": _quiet()}
    (b.symbol_cache_dir / sb.L7_STORE_NAME).write_text(json.dumps(
        {"kind": sb.L7_STORE_KIND, "version": sb.L7_STORE_VERSION, "items": store}))
    b.events_fetch = Vendor(vendor_rows(2))
    b._l7_rows(["S05"], "2019-04-01")                    # any write prunes
    kept = set(_store(b))
    assert "GONE" not in kept and {"RECENT", "S01", "S02", "S05"} <= kept


# --- batch review 30 br023 / br024 -------------------------------------------

def test_br023_the_target_build_reuses_the_pass_rows_without_reading_the_store(lab, tmp_path, monkeypatch):
    reads = {"n": 0}
    real_read = sb.read_l7_store

    def counting_read(path):
        reads["n"] += 1
        return real_read(path)

    monkeypatch.setattr(sb, "read_l7_store", counting_read)
    v = Vendor(vendor_rows(1))
    b = make_builder(lab, tmp_path, "pass", v, NIGHT)
    assert not _errors(b.run())
    # The estimates snapshot reads the store once; the L7 target build of the same
    # pass takes its rows from the pass memory (its members are a subset).
    assert reads["n"] == 1
    assert sorted(v.calls) == sorted(NAMES)


def test_br024_a_store_that_cannot_be_written_is_an_event(lab, tmp_path, monkeypatch):
    monkeypatch.setattr(sb, "write_l7_store", lambda path, items: False)
    b = make_builder(lab, tmp_path, "nowrite", Vendor(vendor_rows(1)), NIGHT)
    ev = [e for e in b.run() if e.kind == "estimates_store_not_written"]
    assert len(ev) == 1 and sb.L7_STORE_NAME in ev[0].detail and ev[0].push is False
