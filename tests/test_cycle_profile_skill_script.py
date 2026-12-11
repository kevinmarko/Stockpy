"""Tests for .claude/skills/cycle-profile/scripts/cycle_profile.py (stdlib log profiler).

All inputs are synthetic logs written into tmp_path: the script is read-only, so no
live log, DB or network is involved.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = (Path(__file__).resolve().parent.parent
          / ".claude" / "skills" / "cycle-profile" / "scripts" / "cycle_profile.py")
EM = "—"


def _load():
    spec = importlib.util.spec_from_file_location("cycle_profile_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cp = _load()


def L(ts: str, level: str, logger: str, msg: str) -> str:
    return f"{ts}  {level:<9} {logger} {EM} {msg}"


WAKE = "Daemon memory (timer wake): RSS 0.03 GiB; 4.3 of 16.0 GiB available, pressure normal, swap 2.4/4.0 GiB"
RUN_ID = "40d43540-abea-4955-b071-e4073f2a75bc"
END = f"Daemon memory (after run {RUN_ID}): RSS 0.72 GiB; 4.7 of 16.0 GiB available, pressure normal, swap 2.4/4.0 GiB"


def step(ts: str, name: str, secs: str) -> str:
    return L(ts, "INFO", "pipeline.runner", f"Pipeline step '{name}' finished in {secs}s")


STRATEGY_PHASES = (
    "Strategy phases (260 symbols scored, step wall=127.45s; seconds, serial): "
    "paper_features=1.10s pre_compute=12.40s feeds=30.25s scoring_setup=4.50s aggregate=9.75s "
    "per_symbol=60.20s post=8.80s | feeds: sector_heat=2.00s trends=0.00s fmp_analyst=14.50s "
    "fmp_earnings=6.25s fmp_insider=5.00s fmp_sector=0.50s fmp_econ=0.25s attention=1.75s"
)


def sample_cycle(day: str = "2026-12-04", run_id: str = RUN_ID, strategy: str = "224.49",
                 pipeline: str = "379.51", kelly: int = 0,
                 strategy_phases: str | None = None) -> list:
    lines = [
        L(f"{day} 05:09:02", "INFO", "OrchestratorDaemon", WAKE),
        step(f"{day} 05:09:23", "data", "20.29"),
        step(f"{day} 05:09:24", "paper_corporate_actions", "0.84"),
        step(f"{day} 05:09:25", "macro_volatility", "1.34"),
        step(f"{day} 05:09:51", "macro_volatility", "25.64"),
        step(f"{day} 05:10:08", "processing", "17.89"),
        L(f"{day} 05:11:59", "INFO", "QuantTelemetry",
          "Forecast ledger phases: prefetch=49.91s (260 symbols) flush=1.38s "
          "(1040 records written, 0 dropped, 0 failed)"),
        L(f"{day} 05:11:59", "INFO", "QuantTelemetry",
          "Forecasting phases (260 symbols, 8 workers, step wall=110.06s; seconds summed over workers): "
          "total=450.15s fits=100.32s cnn_lstm=118.39s prophet=153.43s monte_carlo=77.50s garch_sigma=0.02s "
          "tracker_read=44.93s tracker_write=6.08s tracker_commit=0.26s (1 commits) "
          "tracker_lock_wait=0.00s (0 contended)"),
        step(f"{day} 05:11:59", "forecasting", "110.13"),
        L(f"{day} 05:13:05", "WARNING", "data.sentiment_sources",
          "GDELTSource.fetch(KRO): wall-clock budget reached after 0 window(s); returning the 0 document(s) "
          "already collected rather than overrunning the cycle budget."),
        L(f"{day} 05:13:05", "WARNING", "data.sentiment_sources",
          "CompositeSentimentSource: per-cycle wall-clock budget (60 s) exceeded; skipping ingestion."),
        L(f"{day} 05:13:53", "WARNING", "ProductionPipeline",
          "FMP analyst feed: cycle time budget (120s) reached; remaining symbols served from archive."),
    ]
    lines += [L(f"{day} 05:14:10", "INFO", "sizing.kelly",
                f"Kelly lower bound for SYM{i:03d}: n={i + 3} trades, p={i / 1000:.3f}") for i in range(kelly)]
    if strategy_phases is not None:
        lines.append(L(f"{day} 05:15:43", "INFO", "QuantTelemetry", strategy_phases))
    lines += [
        step(f"{day} 05:15:43", "strategy", strategy),
        step(f"{day} 05:15:43", "run_pipeline", pipeline),
        step(f"{day} 05:16:05", "execution", "21.70"),
        step(f"{day} 05:16:05", "agentic_queue", "0.06"),
        step(f"{day} 05:16:55", "execution", "50.53"),
        step(f"{day} 05:17:10", "module_sleeves", "13.39"),
        step(f"{day} 05:17:12", "snapshot", "1.00"),
        L(f"{day} 05:17:12", "INFO", "OrchestratorDaemon", END.replace(RUN_ID, run_id)),
    ]
    return lines


def parse(lines):
    cycles, skipped, idle = cp.parse_cycles(lines)
    return [cp.summarize(c, None, 10) for c in cycles], skipped, idle


def write(path: Path, lines) -> Path:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def steps_by_key(s):
    return {r["key"]: r for r in s["steps"]}


def test_sample_cycle_parses_fully():
    (s,), skipped, idle = parse(sample_cycle())
    assert (skipped, idle) == (0, 0)
    assert s["run_id"] == "40d43540" and s["complete"] and s["start_inferred"] is False
    assert s["start"] == "2026-12-04 05:09:02" and s["end"] == "2026-12-04 05:17:12"
    assert s["wall_seconds"] == 490.0
    assert steps_by_key(s)["strategy#1"]["seconds"] == 224.49
    assert steps_by_key(s)["strategy#1"]["pct_of_wall"] == pytest.approx(45.8, abs=0.05)
    fc = s["forecasting"]
    assert (fc["symbols"], fc["workers"], fc["step_wall_s"]) == (260, 8, 110.06)
    assert fc["cnn_lstm_s"] == 118.39 and fc["prophet_s"] == 153.43 and fc["tracker_read_s"] == 44.93
    assert fc["tracker_lock_wait_s"] == 0.0 and fc["total_s"] == 450.15
    lg = s["ledger"]
    assert lg == {"prefetch_s": 49.91, "prefetch_symbols": 260, "flush_s": 1.38,
                  "records_written": 1040, "dropped": 0, "failed": 0}
    assert s["memory"]["start"]["rss_gib"] == 0.03
    assert s["memory"]["end"]["rss_gib"] == 0.72 and s["memory"]["end"]["swap_total_gib"] == 4.0
    assert s["memory"]["end"]["pressure"] == "normal" and s["memory"]["end"]["total_gib"] == 16.0
    assert s["symbol_count"] == 260
    assert (s["errors"], s["tracebacks"]) == (0, 0)


def test_budget_warnings_counted_and_grouped():
    (s,), _, _ = parse(sample_cycle())
    assert s["budget_warning_count"] == 3
    assert {b["logger"] for b in s["budget_warnings"]} == {"data.sentiment_sources", "ProductionPipeline"}
    lines = sample_cycle()
    lines.insert(5, L("2026-12-04 05:09:30", "WARNING", "data.sentiment_sources",
                      "GDELTSource.fetch(AAPL): wall-clock budget reached after 2 window(s); "
                      "returning the 4 document(s) already collected rather than overrunning the cycle budget."))
    (s2,), _, _ = parse(lines)
    gdelt = [b for b in s2["budget_warnings"] if "GDELTSource" in b["example"]]
    assert len(gdelt) == 1 and gdelt[0]["count"] == 2  # KRO and AAPL group into one template


def test_duplicate_step_names_keep_order_and_occurrence():
    (s,), _, _ = parse(sample_cycle())
    keys = [r["key"] for r in s["steps"]]
    assert keys.count("macro_volatility#1") == 1 and "macro_volatility#2" in keys
    assert "execution#1" in keys and "execution#2" in keys
    assert steps_by_key(s)["execution#1"]["seconds"] == 21.70
    assert steps_by_key(s)["execution#2"]["seconds"] == 50.53
    assert keys.index("execution#1") < keys.index("agentic_queue#1") < keys.index("execution#2")


def test_run_pipeline_children_are_not_double_counted():
    (s,), _, _ = parse(sample_cycle())
    rows = steps_by_key(s)
    nested = {k for k, r in rows.items() if r["nested_in"] == "run_pipeline#1"}
    assert nested == {"macro_volatility#1", "macro_volatility#2", "processing#1", "forecasting#1", "strategy#1"}
    assert rows["paper_corporate_actions#1"]["nested_in"] is None  # before the container: top level
    expected = round(20.29 + 0.84 + 379.51 + 21.70 + 0.06 + 50.53 + 13.39 + 1.00, 2)
    assert s["top_level_sum_seconds"] == expected
    assert s["top_level_coverage_pct"] == pytest.approx(100 * expected / 490, abs=0.06)


def test_incomplete_cycle_at_restart_has_no_invented_end():
    first = sample_cycle()[:8]  # cut after the ledger line: the daemon restarted
    second = sample_cycle(day="2026-12-04", run_id="aaaaaaaa-0000-0000-0000-000000000000")
    second[0] = L("2026-12-04 06:09:02", "INFO", "OrchestratorDaemon", WAKE)
    cut, done = parse(first + second)[0]
    assert cut["complete"] is False and cut["end"] is None and cut["wall_seconds"] is None
    assert cut["run_id"] is None and cut["observed_seconds"] > 0
    assert cut["top_level_coverage_pct"] is None
    assert done["complete"] and done["run_id"] == "aaaaaaaa"
    assert "INCOMPLETE" in "\n".join(cp.render_cycle(cut))


def test_idle_wake_without_steps_is_not_a_cycle():
    lines = [L("2026-12-04 03:00:00", "INFO", "OrchestratorDaemon", WAKE)] + sample_cycle()
    cycles, _, idle = parse(lines)
    assert len(cycles) == 1 and idle == 1


def test_standalone_run_without_wake_line_infers_start():
    lines = [step("2026-12-04 05:00:30", "data", "30.00"), step("2026-12-04 05:00:40", "processing", "10.00")]
    (s,), _, _ = parse(lines)
    assert s["start_inferred"] is True and s["start"] == "2026-12-04 05:00:00"
    assert s["complete"] is False and s["wall_seconds"] is None


def test_flood_normalization_collapses_per_symbol_lines():
    a = cp.normalize("Kelly lower bound for AAPL: n=12 trades, p=0.123")
    b = cp.normalize("Kelly lower bound for MSFT: n=950 trades, p=0.5")
    assert a == b == "Kelly lower bound for <SYM>: n=<N> trades, p=<N>"
    assert cp.normalize("GDELTSource.fetch(KRO): x 5") == cp.normalize("GDELTSource.fetch(BRK.B): x 7")
    assert cp.normalize("No bars for 'ZZZ' in run 40d43540-abea-4955-b071-e4073f2a75bc") == \
        "No bars for <SYM> in run <uuid>"
    assert cp.normalize("Fund data fetched: 12/260 - AAPL") == "Fund data fetched: <N>/<N> - <SYM>"


def test_per_symbol_flood_flagged_with_count_260():
    (s,), _, _ = parse(sample_cycle(kelly=260))
    top = s["floods"][0]
    assert top["count"] == 260 and top["logger"] == "sizing.kelly" and top["level"] == "INFO"
    assert top["template"] == "Kelly lower bound for <SYM>: n=<N> trades, p=<N>"
    assert top["per_symbol"] is True and s["per_symbol_flood_count"] == 1
    assert "PER-SYMBOL" in "\n".join(cp.render_cycle(s))
    assert s["lines_by_logger"]["sizing.kelly"] == 260


def test_threshold_is_eighty_percent_of_symbols():
    (s,), _, _ = parse(sample_cycle(kelly=207))  # 207 < 0.8 * 260 = 208
    assert s["floods"][0]["count"] == 207 and s["floods"][0]["per_symbol"] is False
    (s,), _, _ = parse(sample_cycle(kelly=208))
    assert s["floods"][0]["per_symbol"] is True
    cycles, _, _ = cp.parse_cycles(sample_cycle(kelly=100))
    assert cp.summarize(cycles[0], 100, 10)["floods"][0]["per_symbol"] is True  # --symbols override


LATE_FC_LINE = ("Forecasting phases (1 symbols, 1 workers, step wall=0.14s; seconds summed over workers): "
                "total=0.12s fits=0.05s prophet=0.04s monte_carlo=0.03s")


def _with_late_forecast(lines, before_step_finish: bool = True):
    """Insert a 1-symbol forecasting line logged during the execution step (2026-12-11 shape).

    With ``before_step_finish=False`` the ``forecasting`` step line is also removed, so the
    script must fall back to picking by symbol count.
    """
    out = []
    for ln in lines:
        if not before_step_finish and "Pipeline step 'forecasting' finished" in ln:
            continue
        out.append(ln)
        if "Pipeline step 'execution' finished in 21.70s" in ln:
            out.append(L("2026-12-04 05:16:30", "INFO", "QuantTelemetry", LATE_FC_LINE))
    return out


def test_late_one_symbol_forecast_does_not_replace_the_step_line():
    # Regression (live log 2026-12-11, cycles b5d0dc89 / 1045cbe9 / 5694ca73): a second
    # "Forecasting phases" line for a 1-symbol forecast came during the execution step and,
    # being last, became the cycle's forecasting profile and its flood symbol count.
    (s,), _, _ = parse(_with_late_forecast(sample_cycle(kelly=260)))
    fc = s["forecasting"]
    assert (fc["symbols"], fc["workers"], fc["step_wall_s"]) == (260, 8, 110.06)
    assert fc["prophet_s"] == 153.43
    assert s["forecasting_source"] == "forecasting_step" and s["forecasting_lines"] == 2
    assert s["symbol_count"] == 260
    # 260 kelly lines against 260 symbols is still per-symbol; the bug made the threshold 0.8.
    assert s["floods"][0]["per_symbol"] is True
    text = "\n".join(cp.render_cycle(s))
    assert "forecasting: 260 symbols, 8 workers" in text and "of 260 symbols" in text
    assert "2 forecasting lines" in text


def test_floods_below_threshold_are_not_flagged_because_of_a_late_one_symbol_line():
    (s,), _, _ = parse(_with_late_forecast(sample_cycle(kelly=100)))
    assert s["floods"][0]["count"] == 100 and s["floods"][0]["per_symbol"] is False


def test_forecasting_falls_back_to_most_symbols_without_the_step_line():
    (s,), _, _ = parse(_with_late_forecast(sample_cycle(), before_step_finish=False))
    assert s["forecasting"]["symbols"] == 260 and s["forecasting_source"] == "most_symbols"
    assert s["symbol_count"] == 260


def test_baseline_diff_has_no_fake_forecasting_drop_from_a_late_line():
    (base,), _, _ = parse(sample_cycle())
    (now,), _, _ = parse(_with_late_forecast(sample_cycle(day="2026-12-05", run_id="5" * 36)))
    d = cp.diff(now, base)
    assert all(r["delta"] == 0 for r in d["forecasting"]), d["forecasting"]


def test_symbol_count_falls_back_to_strategy_line_without_forecasting():
    lines = [ln for ln in sample_cycle(strategy_phases=STRATEGY_PHASES)
             if "Forecasting phases" not in ln and "Forecast ledger phases" not in ln]
    (s,), _, _ = parse(lines)
    assert s["forecasting"] == {} and s["forecasting_source"] is None
    assert s["symbol_count"] == 260  # "260 symbols scored"


def test_single_lines_are_not_floods():
    (s,), _, _ = parse(sample_cycle())
    assert all(f["count"] >= 2 for f in s["floods"])


def test_errors_and_tracebacks_counted_with_continuation_lines():
    lines = sample_cycle()
    lines.insert(4, L("2026-12-04 05:09:26", "ERROR", "data_engine", "fetch failed for XYZ"))
    lines.insert(5, "Traceback (most recent call last):")
    lines.insert(6, '  File "x.py", line 1, in <module>')
    lines.insert(7, "ValueError: boom")
    (s,), skipped, _ = parse(lines)
    assert (s["errors"], s["tracebacks"], skipped) == (1, 1, 0)


def test_malformed_lines_are_skipped_and_counted():
    lines = ["orphan text before any record", "", "2026-12-04 99:99:99  INFO      x " + EM + " bad time",
             "2026-12-04 05:09:00 garbage with date but no logger"] + sample_cycle()
    (s,), skipped, _ = parse(lines)
    assert skipped == 3 and s["run_id"] == "40d43540"


def test_baseline_diff_per_step_and_flood_deltas():
    base = sample_cycle(day="2026-12-03", run_id="bbbbbbbb-1111-1111-1111-111111111111", kelly=260)
    now = sample_cycle(day="2026-12-04", strategy="150.00", pipeline="305.02", kelly=0)
    summaries, _, _ = parse(base + now)
    b, n = summaries
    d = cp.diff(n, b)
    assert d["vs"] == "bbbbbbbb"
    st = {r["key"]: r for r in d["steps"]}
    assert st["strategy#1"]["delta_s"] == -74.49 and st["strategy#1"]["delta_pct"] == pytest.approx(-33.2, abs=0.05)
    assert st["data#1"]["delta_s"] == 0.0
    assert d["wall"]["delta_s"] == 0.0 and d["floods"][0]["base"] == 260 and d["floods"][0]["now"] == 0
    fc = {r["field"]: r for r in d["forecasting"]}
    assert fc["cnn_lstm_s"]["delta"] == 0.0
    assert "vs baseline bbbbbbbb" in "\n".join(cp.render_diff(d))


def test_baseline_diff_step_missing_on_one_side():
    base = sample_cycle(day="2026-12-03", run_id="bbbbbbbb-1111-1111-1111-111111111111")
    base = [x for x in base if "module_sleeves" not in x]
    b, n = parse(base + sample_cycle())[0]
    st = {r["key"]: r for r in cp.diff(n, b)["steps"]}
    assert st["module_sleeves#1"]["base_s"] is None and st["module_sleeves#1"]["delta_s"] is None


def test_pick_baseline_by_prefix_and_time():
    day1 = sample_cycle(day="2026-12-03", run_id="bbbbbbbb-1111-1111-1111-111111111111")
    summaries, _, _ = parse(day1 + sample_cycle())
    assert cp.pick_baseline(summaries, "bbbbbbbb", None)["run_id"] == "bbbbbbbb"
    assert cp.pick_baseline(summaries, "zzzz", None) is None
    assert cp.pick_baseline(summaries, None, "05:12")["run_id"] == "40d43540"  # latest day wins ties
    assert cp.pick_baseline(summaries, None, "2026-12-03 05:12")["run_id"] == "bbbbbbbb"
    assert cp.pick_baseline(summaries, None, "11:00") is None  # nothing within 30 min


def test_rotated_logs_read_oldest_first(tmp_path, capsys):
    cyc = sample_cycle()
    # the cycle spans the rotation: first half in .log.1, rest in the live log; an older cycle in .log.2
    older = sample_cycle(day="2026-12-02", run_id="cccccccc-2222-2222-2222-222222222222")
    write(tmp_path / "investyo.log.2", older)
    write(tmp_path / "investyo.log.1", cyc[:10])
    live = write(tmp_path / "investyo.log", cyc[10:])
    assert cp.main(["--log", str(live), "--include-rotated", "--last", "5", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    ids = [c["run_id"] for c in out["cycles"]]
    assert ids == ["cccccccc", "40d43540"]
    assert out["cycles"][1]["complete"] is True and out["cycles"][1]["start"] == "2026-12-04 05:09:02"
    assert [Path(p).name for p in out["logs"]] == ["investyo.log.2", "investyo.log.1", "investyo.log"]
    # without --include-rotated only the live log is read
    assert cp.main(["--log", str(live), "--json"]) == 0
    only = json.loads(capsys.readouterr().out)
    assert [Path(p).name for p in only["logs"]] == ["investyo.log"]


def test_json_shape(tmp_path, capsys):
    log = write(tmp_path / "investyo.log",
                sample_cycle(day="2026-12-03", run_id="bbbbbbbb-1111-1111-1111-111111111111") + sample_cycle(kelly=260))
    assert cp.main(["--log", str(log), "--last", "1", "--baseline", "bbbbbbbb", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert set(out) == {"logs", "skipped_lines", "idle_wakes", "cycles", "baseline", "diffs"}
    (c,) = out["cycles"]
    for key in ("run_id", "start", "end", "wall_seconds", "complete", "steps", "top_level_sum_seconds",
                "forecasting", "strategy", "ledger", "budget_warnings", "memory", "floods", "lines_by_logger",
                "errors", "tracebacks", "symbol_count"):
        assert key in c
    assert set(c["steps"][0]) >= {"key", "name", "occurrence", "seconds", "pct_of_wall", "nested_in"}
    assert set(c["floods"][0]) >= {"template", "logger", "level", "count", "per_symbol"}
    assert out["baseline"]["run_id"] == "bbbbbbbb" and len(out["diffs"]) == 1
    assert not any(k.startswith("_") for k in c)


def test_since_and_last_filters(tmp_path, capsys):
    log = write(tmp_path / "investyo.log",
                sample_cycle(day="2026-12-03", run_id="bbbbbbbb-1111-1111-1111-111111111111") + sample_cycle())
    assert cp.main(["--log", str(log), "--since", "2026-12-04 00:00", "--json"]) == 0
    assert [c["run_id"] for c in json.loads(capsys.readouterr().out)["cycles"]] == ["40d43540"]
    assert cp.main(["--log", str(log), "--last", "1", "--json"]) == 0
    assert [c["run_id"] for c in json.loads(capsys.readouterr().out)["cycles"]] == ["40d43540"]


def test_missing_log_and_unknown_baseline_exit_2(tmp_path, capsys):
    assert cp.main(["--log", str(tmp_path / "nope.log")]) == 2
    log = write(tmp_path / "investyo.log", sample_cycle())
    assert cp.main(["--log", str(log), "--baseline", "zzzzzzzz"]) == 2
    empty = write(tmp_path / "empty.log", ["nothing useful here"])
    assert cp.main(["--log", str(empty)]) == 2
    capsys.readouterr()


def test_text_report_for_sample_cycle(tmp_path, capsys):
    log = write(tmp_path / "investyo.log", sample_cycle(kelly=260))
    assert cp.main(["--log", str(log)]) == 0
    text = capsys.readouterr().out
    assert "cycle 40d43540" in text and "490s" in text and "COMPLETE" in text
    assert "run_pipeline#1" in text and "strategy#1" in text
    assert "budget warnings: 3" in text and "cnn_lstm=118.39s" in text
    assert "prefetch=49.91s (260 symbols)" in text and "PER-SYMBOL" in text


def test_script_is_stdlib_only_and_read_only():
    src = SCRIPT.read_text(encoding="utf-8")
    import ast
    tree = ast.parse(src, feature_version=(3, 9))
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".")[0])
    assert roots <= {"__future__", "argparse", "json", "re", "sys", "collections", "datetime", "pathlib", "sqlite3", "statistics", "zoneinfo", "math", "urllib",
                     "typing"}
    assert "open(p, \"r\"" in src and "\"w\"" not in src and "write_text" not in src


def test_identical_text_flood_is_distinguished_from_symbol_naming_flood():
    lines = sample_cycle(kelly=260)
    idx = next(i for i, x in enumerate(lines) if "'strategy'" in x)
    lines[idx:idx] = [L("2026-12-04 05:14:30", "INFO", "sizing.kelly",
                        "Loaded 412 closed trades from transactions ledger") for _ in range(260)]
    (s,), _, _ = parse(lines)
    by_logger_text = {f["template"]: f for f in s["floods"]}
    same = by_logger_text["Loaded <N> closed trades from transactions ledger"]
    named = by_logger_text["Kelly lower bound for <SYM>: n=<N> trades, p=<N>"]
    assert same["per_symbol"] and same["names_symbol"] is False
    assert named["per_symbol"] and named["names_symbol"] is True
    text = "\n".join(cp.render_cycle(s))
    assert "PER-SYMBOL(identical text: hoist?)" in text and "PER-SYMBOL(names symbol)" in text


def test_strategy_phases_line_parses_main_buckets_and_nested_feeds():
    (s,), _, _ = parse(sample_cycle(strategy_phases=STRATEGY_PHASES))
    st = s["strategy"]
    assert st["symbols"] == 260 and st["step_wall_s"] == 127.45
    assert st["paper_features_s"] == 1.10 and st["per_symbol_s"] == 60.20 and st["post_s"] == 8.80
    assert st["feeds_s"] == 30.25  # the main bucket, not a sub-span
    assert st["feeds.fmp_analyst_s"] == 14.50 and st["feeds.attention_s"] == 1.75
    assert st["feeds.trends_s"] == 0.0
    assert "fmp_analyst_s" not in st  # nested keys only live under the feeds. prefix
    assert "pit_snapshot_s" not in st  # a phase that did not run is absent, not 0.0


def test_strategy_phases_tolerates_missing_keys_and_unknown_scored_count():
    line = ("Strategy phases (symbols scored n/a, step wall=3.50s; seconds, serial): "
            "paper_features=0.10s feeds=1.25s | feeds: sector_heat=0.50s")
    (s,), _, _ = parse(sample_cycle(strategy_phases=line))
    st = s["strategy"]
    assert st == {"symbols": None, "step_wall_s": 3.5, "paper_features_s": 0.1, "feeds_s": 1.25,
                  "feeds.sector_heat_s": 0.5}
    text = "\n".join(cp.render_cycle(s))
    assert "strategy: symbols scored n/a, step wall=3.50s" in text
    nan_line = "Strategy phases (3 symbols scored, step wall=nans; seconds, serial): post=0.10s"
    (s2,), _, _ = parse(sample_cycle(strategy_phases=nan_line))
    assert "step_wall_s" not in s2["strategy"] and s2["strategy"]["symbols"] == 3
    assert "step wall n/a" in "\n".join(cp.render_cycle(s2))


def test_strategy_phases_missing_line_is_empty_and_render_unchanged():
    (s,), _, _ = parse(sample_cycle())
    assert s["strategy"] == {}
    text = "\n".join(cp.render_cycle(s))
    assert "strategy:" not in text
    # every other section still renders
    assert "forecasting:" in text and "forecast ledger:" in text


def test_strategy_phases_rendered_with_nested_feeds_segment():
    (s,), _, _ = parse(sample_cycle(strategy_phases=STRATEGY_PHASES))
    text = "\n".join(cp.render_cycle(s))
    assert ("strategy: 260 symbols scored, step wall=127.45s | serial seconds: paper_features=1.10s "
            "pre_compute=12.40s feeds=30.25s") in text
    assert "per_symbol=60.20s post=8.80s | nested in feeds: sector_heat=2.00s" in text
    assert "attention=1.75s" in text


def test_baseline_diff_includes_strategy_rows():
    slow = STRATEGY_PHASES
    fast = slow.replace("per_symbol=60.20s", "per_symbol=30.10s").replace("fmp_analyst=14.50s", "fmp_analyst=7.25s")
    base = sample_cycle(day="2026-12-03", run_id="bbbbbbbb-1111-1111-1111-111111111111",
                        strategy_phases=slow)
    now = sample_cycle(strategy_phases=fast)
    (b, n), _, _ = parse(base + now)
    d = cp.diff(n, b)
    rows = {r["field"]: r for r in d["strategy"]}
    assert rows["per_symbol_s"]["base"] == 60.2 and rows["per_symbol_s"]["now"] == 30.1
    assert rows["per_symbol_s"]["delta"] == -30.1
    assert rows["per_symbol_s"]["delta_pct"] == pytest.approx(-50.0, abs=0.05)
    assert rows["feeds.fmp_analyst_s"]["delta"] == -7.25
    assert rows["paper_features_s"]["delta"] == 0.0
    assert "symbols" not in rows  # ints are not timing rows
    text = "\n".join(cp.render_diff(d))
    assert "strategy.per_symbol_s" in text and "strategy.feeds.fmp_analyst_s" in text


def test_baseline_diff_strategy_present_on_one_side_only():
    base = sample_cycle(day="2026-12-03", run_id="bbbbbbbb-1111-1111-1111-111111111111")
    now = sample_cycle(strategy_phases=STRATEGY_PHASES)
    (b, n), _, _ = parse(base + now)
    rows = {r["field"]: r for r in cp.diff(n, b)["strategy"]}
    assert rows["per_symbol_s"]["base"] is None and rows["per_symbol_s"]["delta"] is None
    assert rows["per_symbol_s"]["now"] == 60.2
    # and the reverse: no strategy line now, one in the baseline
    rows2 = {r["field"]: r for r in cp.diff(b, n)["strategy"]}
    assert rows2["per_symbol_s"]["now"] is None and rows2["per_symbol_s"]["delta"] is None


def test_json_carries_strategy_field(tmp_path, capsys):
    log = write(tmp_path / "investyo.log", sample_cycle(strategy_phases=STRATEGY_PHASES))
    assert cp.main(["--log", str(log), "--last", "1", "--json"]) == 0
    (c,) = json.loads(capsys.readouterr().out)["cycles"]
    assert c["strategy"]["feeds.fmp_earnings_s"] == 6.25 and c["strategy"]["symbols"] == 260
    log2 = write(tmp_path / "investyo2.log", sample_cycle())
    assert cp.main(["--log", str(log2), "--last", "1", "--json"]) == 0
    (c2,) = json.loads(capsys.readouterr().out)["cycles"]
    assert c2["strategy"] == {}


# ---------------------------------------------------------------------------
# --fmp: attribute FMP ledger requests to step windows
# ---------------------------------------------------------------------------
import sqlite3  # noqa: E402
from collections import Counter  # noqa: E402
from datetime import datetime, timezone  # noqa: E402

LEDGER_SCHEMA = """
CREATE TABLE requests (
    ts REAL NOT NULL, pid INTEGER, label TEXT, job_id TEXT, path TEXT,
    bytes INTEGER, content_length INTEGER, status INTEGER, kind TEXT,
    symbol TEXT, from_date TEXT, to_date TEXT, caller TEXT, elapsed_ms REAL
);
"""
FMP_DAY = "2026-12-04"  # December: America/New_York is UTC-5, so 10:00:00 ET = 15:00:00 UTC


def et(hms: str) -> float:
    """Epoch seconds for FMP_DAY at hh:mm:ss ET, computed with a fixed UTC-5 offset (December)."""
    h, m, s = (int(x) for x in hms.split(":"))
    return datetime(2026, 12, 4, h + 5, m, s, tzinfo=timezone.utc).timestamp()


def fmp_cycle() -> list:
    """data(0-20) | macro 10 + processing 15 nested in run_pipeline 30 | execution 10 | end 10:01:30."""
    d = FMP_DAY
    return [
        L(f"{d} 10:00:00", "INFO", "OrchestratorDaemon", WAKE),
        step(f"{d} 10:00:20", "data", "20.0"),
        step(f"{d} 10:00:40", "macro_volatility", "10.0"),
        step(f"{d} 10:01:00", "processing", "15.0"),
        step(f"{d} 10:01:00", "run_pipeline", "30.0"),
        step(f"{d} 10:01:20", "execution", "10.0"),
        L(f"{d} 10:01:30", "INFO", "OrchestratorDaemon", END),
    ]


NO_LABEL_SCHEMA = ("CREATE TABLE requests (ts REAL NOT NULL, path TEXT, bytes INTEGER, "
                   "caller TEXT, elapsed_ms REAL)")


def make_ledger(path: Path, rows, drop_columns: bool = False, no_label: bool = False) -> Path:
    """rows: (ts, path, bytes, caller, elapsed_ms[, label]); label defaults to 'daemon'."""
    conn = sqlite3.connect(str(path))
    conn.executescript("CREATE TABLE requests (ts REAL NOT NULL, path TEXT, bytes INTEGER)"
                       if drop_columns else (NO_LABEL_SCHEMA if no_label else LEDGER_SCHEMA))
    for row in rows:
        ts, p, b, caller, el = row[:5]
        label = row[5] if len(row) > 5 else "daemon"
        if drop_columns:
            conn.execute("INSERT INTO requests(ts, path, bytes) VALUES (?,?,?)", (ts, p, b))
        elif no_label:
            conn.execute("INSERT INTO requests(ts, path, bytes, caller, elapsed_ms) VALUES (?,?,?,?,?)",
                         (ts, p, b, caller, el))
        else:
            conn.execute("INSERT INTO requests(ts, path, bytes, caller, elapsed_ms, label) "
                         "VALUES (?,?,?,?,?,?)", (ts, p, b, caller, el, label))
    conn.commit()
    conn.close()
    return path


FMP_ROWS = [
    (et("09:59:00"), "quote", 10, "x:before", 1.0),  # before the cycle: excluded
    (et("10:00:10"), "historical-price-eod/full?symbol=A", 100, "data.fmp_client:fetch_bars", 20.0),  # data
    (et("10:00:12"), "aftermarket-quote", 50, "data.fmp_client:fetch_quote", None),  # data
    (et("10:00:35"), "quote", 10, "m:macro", 5.0),  # macro_volatility (nested)
    (et("10:00:43"), "profile", 20, "p:profile", 7.0),  # run_pipeline only (gap 10:00:41..10:00:45)
    (et("10:00:50"), "aftermarket-quote", 60, "p:proc", 9.0),  # processing (nested)
    (et("10:01:05"), "quote", 5, "b:between", 2.0),  # between steps
    (et("10:01:15"), "aftermarket-quote", 40, "e:exec", 11.0),  # execution
    (et("10:01:25"), "quote", 5, "b:between2", 2.0),  # between steps (after execution)
    (et("10:02:30"), "quote", 10, "x:after", 1.0),  # after the cycle: excluded
]


def fmp_json(tmp_path, capsys, rows=FMP_ROWS):
    log = write(tmp_path / "investyo.log", fmp_cycle())
    led = make_ledger(tmp_path / "ledger.db", rows)
    assert cp.main(["--log", str(log), "--fmp-ledger", str(led), "--json"]) == 0
    return json.loads(capsys.readouterr().out)


def path_counts(f):
    out = Counter()
    for s in f["steps"] + [f["between_steps"]]:
        for p in s["top_paths"]:
            out[p["path"]] += p["count"]
    return out


def test_fmp_attribution_nested_vs_container_vs_between(tmp_path, capsys):
    (c,) = fmp_json(tmp_path, capsys)["cycles"]
    f = c["fmp"]
    got = {s["key"]: s["requests"] for s in f["steps"]}
    assert got == {"data#1": 2, "macro_volatility#1": 1, "processing#1": 1,
                   "run_pipeline#1": 1, "execution#1": 1}
    assert f["between_steps"]["requests"] == 2
    assert f["total_requests"] == 8 and f["attributed_requests"] == 6
    assert f["attributed_share_pct"] == 75.0


def test_fmp_counts_sum_to_total_and_each_request_once(tmp_path, capsys):
    (c,) = fmp_json(tmp_path, capsys)["cycles"]
    f = c["fmp"]
    assert sum(s["requests"] for s in f["steps"]) + f["between_steps"]["requests"] == f["total_requests"]
    assert sum(s["bytes"] for s in f["steps"]) + f["between_steps"]["bytes"] == f["total_bytes"] == 290


def test_fmp_counts_all_paths_including_aftermarket_quote(tmp_path, capsys):
    (c,) = fmp_json(tmp_path, capsys)["cycles"]
    paths = path_counts(c["fmp"])
    assert paths["aftermarket-quote"] == 3
    assert paths["historical-price-eod/full"] == 1  # query string stripped
    assert sum(paths.values()) == c["fmp"]["total_requests"]


def test_fmp_per_step_stats(tmp_path, capsys):
    (c,) = fmp_json(tmp_path, capsys)["cycles"]
    steps = {s["key"]: s for s in c["fmp"]["steps"]}
    d = steps["data#1"]
    assert d["median_gap_s"] == 2.0 and d["seconds_per_request"] == 10.0
    assert d["median_elapsed_ms"] == 20.0  # the NULL elapsed row is ignored
    assert {x["caller"] for x in d["top_callers"]} == {"data.fmp_client:fetch_bars",
                                                      "data.fmp_client:fetch_quote"}  # full caller
    one = steps["processing#1"]
    assert one["requests"] == 1 and one["median_gap_s"] is None and one["seconds_per_request"] == 15.0


def test_fmp_step_with_no_requests_is_zero_without_derived_numbers(tmp_path, capsys):
    rows = [r for r in FMP_ROWS if not (et("10:01:10") <= r[0] < et("10:01:21"))]
    (c,) = fmp_json(tmp_path, capsys, rows=rows)["cycles"]
    ex = {s["key"]: s for s in c["fmp"]["steps"]}["execution#1"]
    assert ex["requests"] == 0 and ex["bytes"] == 0
    assert ex["median_gap_s"] is None and ex["seconds_per_request"] is None
    assert ex["median_elapsed_ms"] is None and ex["top_paths"] == []


def test_fmp_timezone_et_to_utc_december(tmp_path, capsys):
    # 10:00:10 ET is 15:00:10 UTC in December; a request stamped 10:00:10 UTC is five hours early
    hit = (datetime(2026, 12, 4, 15, 0, 10, tzinfo=timezone.utc).timestamp(), "hit", 1, "a:b", 1.0)
    miss = (datetime(2026, 12, 4, 10, 0, 10, tzinfo=timezone.utc).timestamp(), "miss", 1, "a:b", 1.0)
    (c,) = fmp_json(tmp_path, capsys, rows=[hit, miss])["cycles"]
    assert c["fmp"]["total_requests"] == 1
    assert {s["key"]: s["requests"] for s in c["fmp"]["steps"]}["data#1"] == 1


def test_fmp_window_includes_one_second_tail_and_excludes_end(tmp_path, capsys):
    # data ends 10:00:20 -> window [10:00:00, 10:00:21): 10:00:20.9 is in, 10:00:21.0 is in no step
    rows = [(et("10:00:20") + 0.9, "a", 1, "m:f", None), (et("10:00:21"), "b", 1, "m:f", None)]
    (c,) = fmp_json(tmp_path, capsys, rows=rows)["cycles"]
    assert {s["key"]: s["requests"] for s in c["fmp"]["steps"]}["data#1"] == 1
    assert c["fmp"]["between_steps"]["requests"] == 1


def test_fmp_text_output_and_json_shape(tmp_path, capsys):
    log = write(tmp_path / "investyo.log", fmp_cycle())
    led = make_ledger(tmp_path / "ledger.db", FMP_ROWS)
    assert cp.main(["--log", str(log), "--fmp-ledger", str(led)]) == 0  # --fmp-ledger implies --fmp
    out = capsys.readouterr().out
    assert "fmp requests: 8 total" in out and "75.0%" in out and "1-second log resolution" in out
    assert "aftermarket-quote 1" in out and "(between steps)" in out and "unavailable" not in out
    assert cp.main(["--log", str(log), "--fmp-ledger", str(led), "--json"]) == 0
    (c,) = json.loads(capsys.readouterr().out)["cycles"]
    assert set(c["fmp"]) == {"ledger", "window_resolution_s", "label", "label_column_missing",
                             "malformed_rows", "other_processes", "total_requests", "total_bytes",
                             "total_bytes_null_rows", "attributed_requests", "attributed_share_pct",
                             "steps", "between_steps"}
    assert set(c["fmp"]["steps"][0]) == {"key", "nested_in", "seconds", "requests", "bytes", "bytes_null_rows", "top_paths",
                                         "top_callers", "median_gap_s", "seconds_per_request",
                                         "median_elapsed_ms"}


def test_fmp_missing_ledger_is_unavailable_and_rest_intact(tmp_path, capsys):
    log = write(tmp_path / "investyo.log", fmp_cycle())
    assert cp.main(["--log", str(log), "--fmp-ledger", str(tmp_path / "nope.db")]) == 0
    out = capsys.readouterr().out
    assert "fmp attribution unavailable: ledger file not found" in out
    assert "== cycle 40d43540" in out and "run_pipeline#1" in out and "fmp requests:" not in out
    assert cp.main(["--log", str(log), "--fmp-ledger", str(tmp_path / "nope.db"), "--json"]) == 0
    (c,) = json.loads(capsys.readouterr().out)["cycles"]
    assert set(c["fmp"]) == {"unavailable"} and c["steps"]


def test_fmp_unreadable_db_and_missing_columns_unavailable(tmp_path, capsys):
    log = write(tmp_path / "investyo.log", fmp_cycle())
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"this is not a sqlite database" * 50)
    assert cp.main(["--log", str(log), "--fmp-ledger", str(junk)]) == 0
    assert "fmp attribution unavailable:" in capsys.readouterr().out
    empty = tmp_path / "empty.db"
    sqlite3.connect(str(empty)).close()
    assert cp.main(["--log", str(log), "--fmp-ledger", str(empty)]) == 0
    assert "unavailable: ledger has no 'requests' table" in capsys.readouterr().out
    short = make_ledger(tmp_path / "short.db", [(et("10:00:10"), "q", 1, None, None)], drop_columns=True)
    assert cp.main(["--log", str(log), "--fmp-ledger", str(short)]) == 0
    assert "lacks column(s): caller, elapsed_ms" in capsys.readouterr().out


def test_fmp_ledger_never_written(tmp_path, capsys):
    led = make_ledger(tmp_path / "ledger.db", FMP_ROWS)
    before, mtime = led.read_bytes(), led.stat().st_mtime_ns
    log = write(tmp_path / "investyo.log", fmp_cycle())
    assert cp.main(["--log", str(log), "--fmp-ledger", str(led)]) == 0
    capsys.readouterr()
    assert led.read_bytes() == before and led.stat().st_mtime_ns == mtime
    # a WAL reader may legitimately touch -shm, so only the main db file is checked


def test_fmp_reads_uncheckpointed_wal_rows(tmp_path, capsys):
    led = tmp_path / "ledger.db"
    writer = sqlite3.connect(str(led))
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.executescript(LEDGER_SCHEMA)
    writer.commit()
    for ts, pth, b, caller, el in FMP_ROWS:
        writer.execute("INSERT INTO requests(ts, path, bytes, caller, elapsed_ms, label) VALUES (?,?,?,?,?,?)",
                       (ts, pth, b, caller, el, "daemon"))
    writer.commit()  # rows live only in the -wal file; the writer stays open
    try:
        assert (tmp_path / "ledger.db-wal").stat().st_size > 0
        log = write(tmp_path / "investyo.log", fmp_cycle())
        assert cp.main(["--log", str(log), "--fmp-ledger", str(led), "--json"]) == 0
        (c,) = json.loads(capsys.readouterr().out)["cycles"]
        assert c["fmp"]["total_requests"] == 8 and c["fmp"]["attributed_requests"] == 6
    finally:
        writer.close()


def test_fmp_ledger_path_with_query_characters(tmp_path, capsys):
    odd = tmp_path / "odd?dir#x"
    odd.mkdir()
    led = make_ledger(odd / "ledger.db", FMP_ROWS)
    log = write(tmp_path / "investyo.log", fmp_cycle())
    assert cp.main(["--log", str(log), "--fmp-ledger", str(led), "--json"]) == 0
    (c,) = json.loads(capsys.readouterr().out)["cycles"]
    assert c["fmp"]["total_requests"] == 8


def test_fmp_label_filter_excludes_other_processes(tmp_path, capsys):
    rows = list(FMP_ROWS) + [
        (et("10:00:11"), "quote", 7, "s:script", 1.0, "script:backfill"),  # inside the data window
        (et("10:00:36"), "quote", 3, "u:api", 1.0, "uvicorn:pilots"),
        (et("10:00:37"), "quote", 3, "u:api", 1.0, "uvicorn:pilots"),
    ]
    log = write(tmp_path / "investyo.log", fmp_cycle())
    led = make_ledger(tmp_path / "ledger.db", rows)
    assert cp.main(["--log", str(log), "--fmp-ledger", str(led), "--json"]) == 0
    (c,) = json.loads(capsys.readouterr().out)["cycles"]
    f = c["fmp"]
    assert {s["key"]: s["requests"] for s in f["steps"]}["data#1"] == 2  # script row not counted
    assert f["total_requests"] == 8
    assert f["other_processes"]["requests"] == 3 and f["other_processes"]["bytes"] == 13
    assert f["other_processes"]["by_label"] == [{"label": "uvicorn:pilots", "count": 2},
                                                {"label": "script:backfill", "count": 1}]
    assert cp.main(["--log", str(log), "--fmp-ledger", str(led)]) == 0
    out = capsys.readouterr().out
    assert "other processes: 3 req, 13 B, by label: uvicorn:pilots 2, script:backfill 1" in out
    # --fmp-label all restores attributing every row
    assert cp.main(["--log", str(log), "--fmp-ledger", str(led), "--fmp-label", "all", "--json"]) == 0
    (c2,) = json.loads(capsys.readouterr().out)["cycles"]
    assert c2["fmp"]["total_requests"] == 11 and c2["fmp"]["other_processes"]["requests"] == 0
    # a specific other label
    assert cp.main(["--log", str(log), "--fmp-ledger", str(led), "--fmp-label", "uvicorn:pilots",
                    "--json"]) == 0
    (c3,) = json.loads(capsys.readouterr().out)["cycles"]
    assert c3["fmp"]["total_requests"] == 2


def test_fmp_missing_label_column_falls_back_and_says_so(tmp_path, capsys):
    log = write(tmp_path / "investyo.log", fmp_cycle())
    led = make_ledger(tmp_path / "ledger.db", FMP_ROWS, no_label=True)
    assert cp.main(["--log", str(log), "--fmp-ledger", str(led)]) == 0
    out = capsys.readouterr().out
    assert "fmp requests: 8 total" in out and "no 'label' column" in out


def test_fmp_null_bytes_are_unmeasured_not_zero(tmp_path, capsys):
    rows = [r for r in FMP_ROWS if r[1] != "aftermarket-quote" or r[0] != et("10:00:12")]
    rows.append((et("10:00:12"), "aftermarket-quote", None, "data.fmp_client:fetch_quote", None))
    log = write(tmp_path / "investyo.log", fmp_cycle())
    led = make_ledger(tmp_path / "ledger.db", rows)
    assert cp.main(["--log", str(log), "--fmp-ledger", str(led), "--json"]) == 0
    (c,) = json.loads(capsys.readouterr().out)["cycles"]
    f = c["fmp"]
    d = {s["key"]: s for s in f["steps"]}["data#1"]
    assert d["requests"] == 2 and d["bytes"] == 100 and d["bytes_null_rows"] == 1
    assert f["total_bytes"] == 240 and f["total_bytes_null_rows"] == 1
    assert cp.main(["--log", str(log), "--fmp-ledger", str(led)]) == 0
    out = capsys.readouterr().out
    assert "100 B (1 rows unmeasured)" in out and "240 B (1 rows unmeasured)" in out


def test_fmp_malformed_rows_are_skipped_and_counted(tmp_path, capsys):
    log = write(tmp_path / "investyo.log", fmp_cycle())
    led = make_ledger(tmp_path / "ledger.db", FMP_ROWS)
    conn = sqlite3.connect(str(led))
    conn.execute("INSERT INTO requests(ts, path, bytes, caller, elapsed_ms, label) VALUES (?,?,?,?,?,?)",
                 (et("10:00:13"), "quote", "not-a-number", "a:b", None, "daemon"))
    conn.execute("INSERT INTO requests(ts, path, bytes, caller, elapsed_ms, label) VALUES (?,?,?,?,?,?)",
                 (et("10:00:14"), "quote", 5, "a:b", "slow", "daemon"))
    conn.commit()
    conn.close()
    assert cp.main(["--log", str(log), "--fmp-ledger", str(led), "--json"]) == 0
    (c,) = json.loads(capsys.readouterr().out)["cycles"]
    assert c["fmp"]["malformed_rows"] == 2 and c["fmp"]["total_requests"] == 8
    assert cp.main(["--log", str(log), "--fmp-ledger", str(led)]) == 0
    assert "malformed ledger rows skipped: 2" in capsys.readouterr().out


def test_output_without_fmp_has_no_fmp_trace(tmp_path, capsys):
    log = write(tmp_path / "investyo.log", fmp_cycle())
    assert cp.main(["--log", str(log)]) == 0
    assert "fmp" not in capsys.readouterr().out.replace(str(tmp_path), "").lower()
    assert cp.main(["--log", str(log), "--json"]) == 0
    (c,) = json.loads(capsys.readouterr().out)["cycles"]
    assert "fmp" not in c


def test_fmp_baseline_diff(tmp_path, capsys):
    base = [ln.replace(FMP_DAY, "2026-12-03").replace(RUN_ID, "bbbbbbbb-1111-1111-1111-111111111111")
            for ln in fmp_cycle()]
    log = write(tmp_path / "investyo.log", base + fmp_cycle())  # baseline (12-03) first, then now (12-04)
    day_before = 86400.0
    rows = list(FMP_ROWS) + [(et("10:00:10") - day_before, "quote", 1, "a:b", 3.0)]  # one data request in base
    led = make_ledger(tmp_path / "ledger.db", rows)
    args = ["--log", str(log), "--fmp-ledger", str(led), "--last", "1", "--baseline", "bbbbbbbb"]
    assert cp.main(args + ["--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    (dd,) = out["diffs"]
    row = {r["key"]: r for r in dd["fmp"]}["data#1"]
    assert row["base_requests"] == 1 and row["now_requests"] == 2 and row["delta_requests"] == 1
    assert row["delta_s_per_req"] == round(10.0 - 20.0, 3)
    assert out["baseline"]["fmp"]["steps"]
    assert cp.main(args) == 0
    assert "fmp requests per step (base -> now)" in capsys.readouterr().out
