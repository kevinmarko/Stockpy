"""tests/test_scoring_parity_diff.py

``scripts/scoring_parity_diff.py`` -- the read-only per-symbol diff of the
paper-pipeline score (StrategyEvalStep, vectorized) vs the live-queue score
(engine/advisory.py, per ticker). Plan
``.claude/scoring_parity_and_input_defaults_implementation_plan.md`` Phase 0
item 6. What the two paths compute is pinned by
``tests/test_strategy_eval_scoring_path_parity.py``; this file pins the tool:
text and ``--json`` output on the offline fixture, that it writes nothing, that
``read_only_mode`` restores every override, the ``--proposed`` variant
hook Phases 1-2 will use, and the honest exit on unavailable live inputs.
"""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
from typing import Dict, Tuple

import pytest

from scripts import scoring_parity_diff as spd
from settings import settings


def _tree_state(*roots) -> Dict[str, Tuple[int, int]]:
    """path -> (size, mtime_ns) for every file under the roots."""
    state: Dict[str, Tuple[int, int]] = {}
    for root in roots:
        root = Path(root)
        if not root.exists():
            continue
        for dirpath, _dirs, files in os.walk(root):
            for f in files:
                p = Path(dirpath) / f
                try:
                    st = p.stat()
                except OSError:
                    continue
                state[str(p)] = (st.st_size, st.st_mtime_ns)
    return state


def test_text_output_lists_every_fixture_symbol_with_both_paths(capsys):
    assert spd.main(["--fixture", "realistic"]) == 0
    out = capsys.readouterr().out
    assert "== current: fixture:realistic ==" in out
    for sym in spd.FIXTURE_SYMBOLS:
        line = next(l for l in out.splitlines() if l.startswith(sym + " "))
        # pipeline "score SIGNAL", live "score SIGNAL -> ACTION", the delta
        assert "->" in line
    # Since scoring-parity Phases 1-2 (2026-11-17) the paths agree module by
    # module on both fixtures: every symbol's module column reads "-".
    assert all(l.rstrip().endswith("-") for l in out.splitlines()
               if l.split(" ")[0] in spd.FIXTURE_SYMBOLS)
    assert "insufficient data" not in out  # nothing floored with SPY + full history
    assert spd.main(["--fixture", "spy_missing_short_history"]) == 0
    out = capsys.readouterr().out
    sym_lines = [l for l in out.splitlines() if l.split(" ")[0] in spd.FIXTURE_SYMBOLS]
    assert len(sym_lines) == len(spd.FIXTURE_SYMBOLS)
    assert all(l.rstrip().endswith("-") for l in sym_lines)
    # The 20-bar symbol is held at "HOLD (insufficient data)" on both paths,
    # marked "*" with a legend line.
    mid = next(l for l in sym_lines if l.startswith("MID "))
    assert mid.count("HOLD*") == 2
    assert "held at HOLD (insufficient data)" in out


def test_json_output_is_strict_json_with_per_module_deltas(capsys):
    assert spd.main(["--fixture", "spy_missing_short_history", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)  # strict: allow_nan=False upstream
    assert payload["proposed"] is None
    cur = payload["current"]
    assert cur["source"] == "fixture:spy_missing_short_history"
    assert set(cur["symbols"]) == set(spd.FIXTURE_SYMBOLS)
    mid = cur["symbols"]["MID"]
    # Since scoring-parity Phases 1-2 (2026-11-17): the 20-bar symbol was
    # RISK REDUCE on the pipeline (fabricated "bearish crossover" from a
    # 0.0-filled MACD, reason A) and STRONG BUY on the live queue (fabricated
    # "+10 Bullish" aroon fallback, reason H). Both paths now hold it at
    # "HOLD (insufficient data)".
    for side in ("pipeline", "advisory"):
        assert mid[side]["signal"] == "HOLD" and mid[side]["score"] == 50
        assert mid[side]["insufficient_data"] is True
        macd = mid[side]["modules"]["macd_momentum"]
        assert not macd["contribution"] and "Bearish Crossover" not in macd["explanation"]
    assert mid["score_delta"] == 0
    assert all(e["module_deltas"] == {} for e in cur["symbols"].values())
    for sym, e in cur["symbols"].items():
        for side in ("pipeline", "advisory"):
            assert e[side]["scored"] is True
            assert isinstance(e[side]["modules"], dict) and e[side]["modules"]


_WRITE_MODE_CHARS = set("wax+")
_audit_sink: Dict[str, list] = {}  # "opens" -> list while a test records, else absent


def _record_write_opens(event: str, args: tuple) -> None:
    """Audit hook (installed once per process, inert unless a test is
    recording): every ``open`` this process makes for writing."""
    sink = _audit_sink.get("opens")
    if sink is None or event != "open" or len(args) < 2:
        return
    path, mode = args[0], args[1]
    flags = args[2] if len(args) > 2 else 0
    writes = (isinstance(mode, str) and bool(_WRITE_MODE_CHARS & set(mode))) or (
        mode is None and isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT)
    )
    if writes and isinstance(path, (str, bytes, os.PathLike)):
        sink.append(os.fsdecode(path))


_AUDIT_HOOK_INSTALLED = False


@contextlib.contextmanager
def _recording_write_opens():
    global _AUDIT_HOOK_INSTALLED
    import sys

    if not _AUDIT_HOOK_INSTALLED:
        sys.addaudithook(_record_write_opens)  # cannot be removed; inert outside this block
        _AUDIT_HOOK_INSTALLED = True
    opens: list = []
    _audit_sink["opens"] = opens
    try:
        yield opens
    finally:
        _audit_sink.pop("opens", None)


def test_run_writes_nothing(monkeypatch, tmp_path, capsys):
    """No file under OUTPUT_DIR / LOCAL_DATA_ROOT is created or modified, and
    a DATABASE_URL pointing at a not-yet-existing SQLite file is never created
    (any write-mode store, even DDL alone, would create it).

    OUTPUT_DIR / LOCAL_DATA_ROOT point at this test's own empty dirs, so other
    xdist workers writing into the shared session dirs cannot make it flaky
    (it failed that way once in a full ``-n 8`` run, 2026-11-26). A path
    constant bound at import time still points at the shared dirs, so this
    process's own write-mode ``open`` calls under either the private or the
    shared roots are also recorded (an audit hook sees only this process)."""
    shared_roots = [Path(settings.OUTPUT_DIR), Path(settings.LOCAL_DATA_ROOT)]
    out_dir, data_root = tmp_path / "output", tmp_path / "local_data"
    out_dir.mkdir()
    data_root.mkdir()
    monkeypatch.setattr(settings, "OUTPUT_DIR", type(settings.OUTPUT_DIR)(out_dir))
    monkeypatch.setattr(settings, "LOCAL_DATA_ROOT", type(settings.LOCAL_DATA_ROOT)(data_root))
    fresh_db = tmp_path / "must_not_exist.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{fresh_db}")
    roots = [out_dir, data_root]
    before = _tree_state(*roots)
    with _recording_write_opens() as opens:
        assert spd.main(["--fixture", "realistic"]) == 0
        assert spd.main(["--fixture", "spy_missing_short_history", "--json"]) == 0
    capsys.readouterr()
    after = _tree_state(*roots)
    assert after == before, {
        "created": sorted(set(after) - set(before)),
        "modified": sorted(k for k in before if k in after and after[k] != before[k]),
    }
    watched = [r.resolve() for r in roots + shared_roots]
    hits = sorted({p for p in opens
                   if any(Path(p).resolve().is_relative_to(r) for r in watched)})
    assert not hits, {"opened_for_writing": hits}
    assert not fresh_db.exists()


def test_write_open_recorder_sees_a_write_under_a_watched_root(tmp_path):
    """The recorder the test above relies on really sees a write (and not a read)."""
    target = tmp_path / "probe.txt"
    target.write_text("x")
    with _recording_write_opens() as opens:
        target.read_text()
        assert str(target) not in opens
        with open(target, "a") as fh:
            fh.write("y")
    assert str(target) in opens


def test_read_only_mode_overrides_and_restores_everything():
    import data.historical_store as hs
    import engine.advisory as adv

    original = {k: getattr(settings, k) for k in spd.READ_ONLY_SETTING_OVERRIDES if hasattr(settings, k)}
    assert original, "the read-only overrides name real settings"
    init, getter = hs.HistoricalStore.__init__, adv._get_transactions_store
    sentinel = object()
    with spd.read_only_mode(sentinel):
        for key in original:
            assert getattr(settings, key) == spd.READ_ONLY_SETTING_OVERRIDES[key]
        assert hs.HistoricalStore.__init__ is not init
        assert adv._get_transactions_store() is sentinel
    assert {k: getattr(settings, k) for k in original} == original
    assert hs.HistoricalStore.__init__ is init and adv._get_transactions_store is getter


def test_proposed_variant_runs_both_and_reports_each(monkeypatch, capsys):
    """The hook Phases 1-2 use: a registered variant patches the code under
    test for its run only. Here a toy variant disables relative_strength."""

    @contextlib.contextmanager
    def _no_rs():
        with pytest.MonkeyPatch.context() as m:
            m.setattr(settings, "DISABLED_SIGNAL_MODULES", ["relative_strength"])
            yield

    monkeypatch.setitem(spd.VARIANTS, "toy_no_rs", _no_rs)
    report = spd.compare(spd.build_fixture_inputs("realistic"), proposed="toy_no_rs")
    cur, prop = report["current"], report["proposed"]
    assert prop["variant"] == "toy_no_rs"

    def _rs(res, side):
        return [e[side]["modules"].get("relative_strength", {}).get("contribution")
                for e in res["symbols"].values()]

    # Current: relative_strength is measured (SPY present) and scores on both
    # paths; proposed: disabled on both paths for that run only.
    for side in ("pipeline", "advisory"):
        assert any(c for c in _rs(cur, side)), side
        assert not any(c for c in _rs(prop, side)), side
    assert settings.DISABLED_SIGNAL_MODULES != ["relative_strength"]  # restored

    assert spd.main(["--fixture", "realistic", "--proposed", "toy_no_rs"]) == 0
    assert "== proposed (toy_no_rs): fixture:realistic ==" in capsys.readouterr().out


def test_unknown_variant_is_refused():
    with pytest.raises(KeyError):
        spd.compare(spd.build_fixture_inputs("realistic"), proposed="no_such_variant")
    with pytest.raises(SystemExit):
        spd.main(["--fixture", "realistic", "--proposed", "no_such_variant"])


def test_live_inputs_unavailable_exits_1_without_fabricating(monkeypatch, capsys):
    def _no_macro(*a, **k):
        raise RuntimeError("macro DTO unavailable: FRED down")

    monkeypatch.setattr(spd, "build_live_inputs", _no_macro)
    assert spd.main(["--symbols", "AAA"]) == 1
    captured = capsys.readouterr()
    assert "inputs unavailable" in captured.err and captured.out == ""


def test_json_safe_maps_non_finite_to_null():
    import numpy as np

    out = spd._json_safe({"a": float("nan"), "b": np.float64("inf"), "c": np.int64(3), "d": [1.5, None]})
    assert out == {"a": None, "b": None, "c": 3, "d": [1.5, None]}
    json.dumps(out, allow_nan=False)
