"""Runner tests for L7's and L8's reads (scripts/lab_backtest.py --study
l7|l8, lab plan PR 4). No network: the fake bars, harness and read-only
database of tests/test_lab_backtest.py, and the fake earnings rows, company
facts and FMP market values of tests/test_lab_backtest_coverage_studies.py.
A frozen read must be decidable by execution/lab_eligibility.py."""
from __future__ import annotations

import json
from unittest import mock

import pandas as pd
import pytest

from execution import lab_eligibility as le
from scripts import lab_backtest as bt
from tests.test_lab_backtest import FakeHarness, _sha, env  # noqa: F401  (env is a fixture)
from tests.test_lab_backtest_coverage_studies import (NAMES, FakeEvents, FakeMcaps, FakeValueFacts, _groups,
                                                      _main, _sectors)
from validation.lab_stats import LAB_GATE_BASIS


class DriftEvents(FakeEvents):
    """FakeEvents with a different surprise per name and quarter, so the
    top-fifth rule has something to choose."""

    def __call__(self, sym):
        rows = super().__call__(sym)
        if rows is None:
            return None
        k = int(sym[1:])
        for j, r in enumerate(rows):
            if r.get("eps_actual") is not None and r["event_date"] < "2026":
                r["eps_actual"] = 1.0 + 0.05 * (((k * 7 + j * 3) % 11) - 4)
        return rows


def _read(env, capsys, study, *extra, **kw):  # noqa: F811
    code = _main(env, study, "--json", *extra, harness_cls=FakeHarness, **kw)
    return code, json.loads(capsys.readouterr().out)


def test_l7_read_shape_gate_and_controls(env, capsys):  # noqa: F811
    before = _sha(env["db"])
    code, rep = _read(env, capsys, "l7", events_fetch=DriftEvents())
    assert code == 2 and rep["study"] == "l7_earnings_drift"   # 30 names: a short universe
    assert rep["labels"] == {"treatment": "top_surprise", "control": "all_reporters"}
    assert rep["registered_start"] == "2005-01-01" and rep["data"]["start"] == "2004-01-01"
    # The synthetic bars start in 2015, so the window starts there; the recomputed
    # window is reported, never applied.
    assert rep["comparison_start"] >= "2015-01-01" and rep["window_matches_registered"] is False
    assert set(rep["gate"]) == {"top_surprise", "all_reporters"}   # never the shared controls
    assert all(g["gate_basis"] == LAB_GATE_BASIS for g in rep["gate"].values())
    assert set(rep["arms"]) == {"top_surprise", "all_reporters", "control", "equal_weight"}
    ev = rep["events"]
    assert ev["usable"] > 0 and 0 < ev["top_surprise"] < ev["by_status"]["ok"]
    assert rep["primary_read"]["d_t"]["n"] > 100
    assert "e_t_vs_equal_weight" in rep["guard_inputs"]
    names = sorted(h.run_args["name"] for h in FakeHarness.instances)
    assert names == ["lab_l7_all_reporters", "lab_l7_top_surprise"]
    assert _sha(env["db"]) == before and not (env["out"] / "lab_studies" / "l7_earnings_drift_backtest.json").exists()


def test_l8_read_shape_gate_and_share_class_screen(env, capsys):  # noqa: F811
    mc = FakeMcaps(env["fetch"], NAMES, factor={"S04": 1000.0})
    code, rep = _read(env, capsys, "l8", mcap_fetch=mc)
    assert code == 2 and rep["study"] == "l8_value"
    assert rep["labels"] == {"treatment": "cheap", "control": "equal_weight"}
    assert rep["control_sleeve_id"] == "lab/control/equal_weight"
    assert set(rep["gate"]) == {"cheap", "equal_weight"}
    assert rep["mv_mismatch_names"] == ["S04"]
    assert any("S04" in r["mv_mismatch"] for r in rep["selection_log"])
    assert rep["comparison_start"] >= "2015-01-01"
    assert rep["share_class_screen"].startswith("FMP market-value cross-check, factor 1.25")
    assert "e_t_vs_equal_weight" in rep["guard_inputs"]


def test_l8_never_holds_a_name_whose_count_disagrees_with_fmp(env, capsys):  # noqa: F811
    from validation import lab_value

    seen = {}
    orig = lab_value.l8_schedules

    def spy(*a, **k):
        out = orig(*a, **k)
        seen.update(out["schedules"]["cheap"])
        return out

    with pytest.MonkeyPatch.context() as m:
        m.setattr(lab_value, "l8_schedules", spy)
        _read(env, capsys, "l8", mcap_fetch=FakeMcaps(env["fetch"], NAMES, factor={"S04": 1000.0}))
    assert seen and all("S04" not in w for w in seen.values())
    assert any(w for w in seen.values())


@pytest.mark.parametrize("study, arms", [("l7", ("all_reporters", "top_surprise")), ("l8", ("cheap",))])
def test_a_frozen_read_is_decidable_by_lab_eligibility(env, capsys, study, arms):  # noqa: F811
    # A frozen read uses the registered 10,000 draws (no --n-draws).
    argv = ["--study", study, "--end", "2018-06-30", "--db", str(env["db"]), "--exclude-file",
            str(env["exclude"]), "--output-dir", str(env["out"]), "--freeze", "--json"]
    # The synthetic bars start in 2015, so L8's real PIT check is unmeasurable (refused, see the
    # 2026-12-02 tests below); this test is about the frozen read, so it sees a pass.
    with mock.patch.object(bt.lab_value, "pit_verdict", lambda rows: {"verdict": "pass", "reasons": []}):
        code = bt.main(argv, fetch=env["fetch"], harness_cls=FakeHarness, events_fetch=DriftEvents(),
                       value_facts_fetch=FakeValueFacts(), mcap_fetch=FakeMcaps(env["fetch"], NAMES),
                       sector_of=_sectors(), peer_groups_fn=_groups)
    capsys.readouterr()
    assert code == 2
    group = bt.STUDY_FILES[study]
    rep, err = le.read_frozen(env["out"], group)
    assert err is None and rep["study"] == group
    for arm in arms:
        assert le.arm_gate(rep, arm)["passes"] is True
    if study == "l8":
        assert le.arm_gate(rep, le.EQUAL_WEIGHT_GATE_KEY)["passes"] is True
    assert "control" not in rep["gate"]   # these reads never gate lab/control/random
    # A second --freeze prints the frozen read and never rewrites it.
    before = _sha(le.frozen_read_path(env["out"], group))
    assert bt.main(argv, fetch=env["fetch"], harness_cls=FakeHarness) == 0
    assert _sha(le.frozen_read_path(env["out"], group)) == before


def test_l8_market_values_are_cached_and_a_failed_fetch_is_retried(env, capsys, tmp_path):  # noqa: F811
    cache = tmp_path / "mcaps.pkl"
    first = FakeMcaps(env["fetch"], NAMES)
    failing = lambda sym, s, e: None if sym == "S02" else first(sym, s, e)  # noqa: E731
    _main(env, "l8", "--coverage-only", "--mcap-cache", str(cache), mcap_fetch=failing)
    items = pd.read_pickle(cache)
    assert items["kind"] == "fmp_market_caps" and "S02" not in items["items"]
    again = FakeMcaps(env["fetch"], NAMES)
    _main(env, "l8", "--coverage-only", "--mcap-cache", str(cache), mcap_fetch=again)
    assert again.calls == ["S02"]


def test_the_l7_text_read_names_the_arms(env, capsys):  # noqa: F811
    _main(env, "l7", harness_cls=FakeHarness, events_fetch=DriftEvents())
    out = capsys.readouterr().out
    assert "Primary d_t (top_surprise - all_reporters)" in out
    assert "Gate top_surprise: PASS" in out and "Gate all_reporters: PASS" in out


# ---------------------------------------------------------------------------
# Operator decisions of 2026-11-30 and the review findings (lr009, lr011,
# lr012, lr024): a read is never frozen on a partial vendor fetch, with no
# gate, or on a non-registered window; the freeze is write-once.
# ---------------------------------------------------------------------------

def _freeze_argv(env, study, *extra):  # noqa: F811
    return ["--study", study, "--end", "2018-06-30", "--db", str(env["db"]), "--exclude-file",
            str(env["exclude"]), "--output-dir", str(env["out"]), "--freeze", "--json", *extra]


PIT_PASS = {"verdict": "pass", "reasons": []}


def _freeze(env, study, *extra, pit=PIT_PASS, **kw):  # noqa: F811
    """``pit``: the L8 point-in-time verdict the freeze sees. The synthetic bars start in
    2015, so the real check is "unmeasurable" here; a freeze test that is not about the
    check stubs a pass. ``pit=None`` runs the real ``lab_value.pit_verdict``."""
    kw.setdefault("events_fetch", DriftEvents())
    kw.setdefault("value_facts_fetch", FakeValueFacts())
    kw.setdefault("mcap_fetch", FakeMcaps(env["fetch"], NAMES))
    run = lambda: bt.main(_freeze_argv(env, study, *extra), fetch=env["fetch"], harness_cls=FakeHarness,  # noqa: E731
                          sector_of=_sectors(), peer_groups_fn=_groups, **kw)
    if pit is None:
        return run()
    with mock.patch.object(bt.lab_value, "pit_verdict", lambda rows: dict(pit)):
        return run()


@pytest.mark.parametrize("study, kw", [
    ("l7", lambda env: {"events_fetch": DriftEvents(fail={"S03"})}),
    ("l8", lambda env: {"mcap_fetch": lambda s, a, b: None if s == "S03" else FakeMcaps(env["fetch"], NAMES)(s, a, b)}),
    ("l8", lambda env: {"value_facts_fetch": lambda s: None if s == "S03" else FakeValueFacts()(s)}),
])
def test_a_freeze_with_a_failed_member_fetch_is_refused_and_writes_nothing(env, capsys, study, kw):  # noqa: F811
    FakeHarness.instances.clear()
    code = _freeze(env, study, **kw(env))
    out = capsys.readouterr()
    assert code == bt.FREEZE_REFUSED_EXIT
    assert not le.frozen_read_path(env["out"], bt.STUDY_FILES[study]).exists()
    refused = json.loads(out.out)
    assert refused["freeze_refused"] is True
    assert any(v["failed"] == 1 and v["failed_symbols"] == ["S03"] for v in refused["fetch"].values())
    assert "refused" in out.err
    assert FakeHarness.instances == []          # no return and no gate was computed
    # The next run, whose fetches all succeed, freezes.
    assert _freeze(env, study) == 2
    assert le.frozen_read_path(env["out"], bt.STUDY_FILES[study]).exists()


def test_every_l7_and_l8_read_records_its_fetch_failures(env, capsys):  # noqa: F811
    _, rep7 = _read(env, capsys, "l7", events_fetch=DriftEvents(fail={"S05"}))
    assert rep7["fetch"]["events"]["failed"] == 1 and rep7["fetch"]["events"]["failed_symbols"] == ["S05"]
    _, rep8 = _read(env, capsys, "l8")
    assert rep8["fetch"]["market_caps"]["failed"] == 0 and rep8["fetch"]["facts"]["failed"] == 0
    assert rep8["fetch"]["market_caps"]["requested"] > 0


def test_a_real_empty_vendor_answer_is_not_a_failure(env, capsys):  # noqa: F811
    # FMP listing no market values ([]) is an answer (no_mv_check), not a failed fetch.
    code = _freeze(env, "l8", mcap_fetch=FakeMcaps(env["fetch"], NAMES, missing={"S03"}))
    capsys.readouterr()
    assert code == 2 and le.frozen_read_path(env["out"], "l8_value").exists()


@pytest.mark.parametrize("extra", [("--no-gate",), ("--start", "2015-01-01")])
@pytest.mark.parametrize("study", ["l7", "l8"])
def test_a_freeze_must_be_gated_and_on_the_registered_window(env, capsys, study, extra):  # noqa: F811
    assert _freeze(env, study, *extra) == 1
    assert "frozen read" in capsys.readouterr().err
    assert not le.frozen_read_path(env["out"], bt.STUDY_FILES[study]).exists()


def test_freeze_is_write_once_even_when_a_concurrent_freeze_wins_the_race(tmp_path, monkeypatch):
    path = tmp_path / "lab_studies" / "x_backtest.json"
    bt.freeze({"study": "first"}, path)
    # Simulate the race: the existence check misses the other process's file.
    monkeypatch.setattr(type(path), "exists", lambda self: False)
    with pytest.raises(FileExistsError):
        bt.freeze({"study": "second"}, path)
    assert json.loads(path.read_text())["study"] == "first"


def test_the_l7_read_carries_an_exploratory_non_gating_bounded_split_d_t(env, capsys):  # noqa: F811
    _, rep = _read(env, capsys, "l7", events_fetch=DriftEvents())
    b = rep["exploratory"]["d_t_bounded_split_flag"]
    assert b["exploratory"] is True and b["gating"] is False
    assert "sqrt(f) < EPS ratio < f*sqrt(f)" in b["rule"]
    assert "d_t" in b and b["comparison_start"] == rep["comparison_start"]
    assert set(rep["gate"]) == {"top_surprise", "all_reporters"}   # the gate is unchanged


def test_l8_coverage_only_writes_the_market_value_table_with_isolated_caches(env, capsys, tmp_path):  # noqa: F811
    iso = tmp_path / "isolated"
    table = iso / "l8_mv_by_year.csv"
    code = _main(env, "l8", "--coverage-only", "--json", "--bars-cache", str(iso / "bars.pkl"),
                 "--facts-cache", str(iso / "facts.pkl"), "--mcap-cache", str(iso / "mcaps.pkl"),
                 "--coverage-table", str(table),
                 mcap_fetch=FakeMcaps(env["fetch"], NAMES, factor={"S04": 1000.0}))
    out = capsys.readouterr().out
    assert code in (0, 2)
    rep = json.loads(out)                     # stdout is the JSON alone (the file note goes to stderr)
    years = rep["mv_check_by_year"]
    assert years and all({"checked", "mismatch_rate", "no_mv_check_rate", "median_abs_log_mv"} <= set(r)
                         for r in years)
    assert all("abs_log_mv_ratios" not in r for r in rep["coverage_by_rebalance"])
    assert rep["pit_check"]["verdict"] in ("pass", "abort", "bring_to_operator", "unmeasurable")
    text = table.read_text()
    assert text.splitlines()[0].startswith("year,rebalances,checked,mv_mismatch,mismatch_rate")
    assert "verdict," in text
    # bars.pkl may be absent: the fixture's bars end before 2018-06-30's last session, and main's lr030
    # rule never writes a bars cache the bars do not reach. Every cache this run wrote is under iso.
    assert {p.name for p in iso.iterdir()} - {"bars.pkl"} == {"facts.pkl", "l8_mv_by_year.csv", "mcaps.pkl"}


def test_coverage_table_is_for_l8_coverage_only(env, capsys, tmp_path):  # noqa: F811
    assert _main(env, "l8", "--coverage-table", str(tmp_path / "t.csv")) == 1
    assert _main(env, "l7", "--coverage-only", "--coverage-table", str(tmp_path / "t.csv")) == 1


def test_edgar_value_facts_tell_a_failure_from_no_facts(monkeypatch):
    import urllib.error

    from data import edgar_fundamentals as ef

    monkeypatch.setattr(ef, "_cik_cache", {"AAA": "0000000001"})
    monkeypatch.setattr(ef, "get_cik", lambda s: ef._cik_cache.get(s))

    def http(code):
        def get(url):
            raise urllib.error.HTTPError(url, code, "x", {}, None)
        return get

    monkeypatch.setattr(ef, "_http_get", http(404))
    assert bt.edgar_fetch_value_facts("AAA") == {}              # EDGAR has none: an answer
    assert bt.edgar_fetch_value_facts("ZZZ") == {}              # not in the loaded map: an answer
    monkeypatch.setattr(ef, "_http_get", http(503))
    assert bt.edgar_fetch_value_facts("AAA") is None            # a failure, retried
    monkeypatch.setattr(ef, "_http_get", lambda url: (_ for _ in ()).throw(OSError("reset")))
    assert bt.edgar_fetch_value_facts("AAA") is None
    monkeypatch.setattr(ef, "_cik_cache", {})
    assert bt.edgar_fetch_value_facts("AAA") is None            # the ticker map did not load


# ---------------------------------------------------------------------------
# Operator decision of 2026-12-02: L8's point-in-time check gates the freeze.
# abort -> exit PIT_ABORT_EXIT; unmeasurable or missing -> exit FREEZE_REFUSED_EXIT;
# nothing written, no return or gate computed in any refusal.
# ---------------------------------------------------------------------------

def _assert_pit_refusal(env, capsys, code, want_code, verdict):  # noqa: F811
    out = capsys.readouterr()
    assert code == want_code
    assert not le.frozen_read_path(env["out"], "l8_value").exists()
    assert FakeHarness.instances == []          # no return and no gate was computed
    refused = json.loads(out.out)
    assert refused["freeze_refused"] is True and refused["pit_check"]["verdict"] == verdict
    assert "refused" in out.err and verdict in out.err
    return refused


def test_an_l8_freeze_is_refused_on_a_pit_abort_with_its_reasons(env, capsys):  # noqa: F811
    FakeHarness.instances.clear()
    abort = {"verdict": "abort", "reasons": ["A: early median |ln| 0.2000 > 2 x late 0.0300"]}
    code = _freeze(env, "l8", pit=abort)
    refused = _assert_pit_refusal(env, capsys, code, bt.PIT_ABORT_EXIT, "abort")
    assert refused["pit_check"]["reasons"] == abort["reasons"]
    # A distinct exit code, so the scheduler records it once instead of retrying.
    assert bt.PIT_ABORT_EXIT != bt.FREEZE_REFUSED_EXIT


def test_an_l8_freeze_is_refused_when_the_pit_check_is_unmeasurable(env, capsys):  # noqa: F811
    FakeHarness.instances.clear()
    code = _freeze(env, "l8", pit={"verdict": "unmeasurable", "reasons": ["no market-value cross-check in 2010-2014"]})
    _assert_pit_refusal(env, capsys, code, bt.FREEZE_REFUSED_EXIT, "unmeasurable")


def test_the_real_pit_check_on_short_synthetic_history_is_unmeasurable_and_refuses(env, capsys):  # noqa: F811
    FakeHarness.instances.clear()
    code = _freeze(env, "l8", pit=None)
    _assert_pit_refusal(env, capsys, code, bt.FREEZE_REFUSED_EXIT, "unmeasurable")


def test_an_l8_freeze_is_refused_when_the_pit_check_is_missing(env, capsys):  # noqa: F811
    FakeHarness.instances.clear()
    code = _freeze(env, "l8", pit={})           # the read would carry no verdict at all
    _assert_pit_refusal(env, capsys, code, bt.FREEZE_REFUSED_EXIT, "missing")
    assert bt._refuse_freeze_pit("l8", None, False) == bt.FREEZE_REFUSED_EXIT
    assert bt._refuse_freeze_pit("l8", {"verdict": "something_new"}, False) == bt.FREEZE_REFUSED_EXIT


def test_an_l8_freeze_goes_ahead_on_a_pit_pass(env, capsys):  # noqa: F811
    code = _freeze(env, "l8", pit={"verdict": "pass", "reasons": []})
    capsys.readouterr()
    assert code == 2 and le.frozen_read_path(env["out"], "l8_value").exists()


BRING = {"verdict": "bring_to_operator", "reasons": ["C: 2012 no-check rate 14.00% > 10%"]}


def test_an_l8_freeze_is_held_on_bring_to_operator_without_a_release(env, capsys):  # noqa: F811
    FakeHarness.instances.clear()
    code = _freeze(env, "l8", pit=BRING)
    refused = _assert_pit_refusal(env, capsys, code, bt.PIT_REVIEW_EXIT, "bring_to_operator")
    assert refused["pit_check"]["reasons"] == BRING["reasons"] and "mv_check_by_year" in refused
    assert len({bt.PIT_REVIEW_EXIT, bt.PIT_ABORT_EXIT, bt.FREEZE_REFUSED_EXIT}) == 3


def test_an_operator_release_lets_bring_to_operator_freeze(env, capsys):  # noqa: F811
    code = _freeze(env, "l8", "--accept-pit-coverage", pit=BRING)
    capsys.readouterr()
    assert code == 2 and le.frozen_read_path(env["out"], "l8_value").exists()


@pytest.mark.parametrize("verdict, want", [("abort", bt.PIT_ABORT_EXIT), ("unmeasurable", bt.FREEZE_REFUSED_EXIT),
                                           ("missing", bt.FREEZE_REFUSED_EXIT)])
def test_a_release_never_overrides_abort_unmeasurable_or_missing(env, capsys, verdict, want):  # noqa: F811
    FakeHarness.instances.clear()
    pit = {} if verdict == "missing" else {"verdict": verdict, "reasons": ["x"]}
    code = _freeze(env, "l8", "--accept-pit-coverage", pit=pit)
    _assert_pit_refusal(env, capsys, code, want, verdict)


def test_the_pit_gate_does_not_touch_a_dry_run_or_l7(env, capsys):  # noqa: F811
    # A dry run (no --freeze) of L8 still prints its read when the check aborts; L7 has no PIT check.
    with mock.patch.object(bt.lab_value, "pit_verdict", lambda rows: {"verdict": "abort", "reasons": ["B: x"]}):
        code, rep = _read(env, capsys, "l8")
    assert code == 2 and rep["pit_check"]["verdict"] == "abort" and "primary_read" in rep
    assert _freeze(env, "l7", pit={"verdict": "abort", "reasons": []}) == 2
