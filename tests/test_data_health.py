"""Tests for observability/data_health.py.

Fixture ``OUTPUT_DIR`` files and a fixture daemon log under ``tmp_path``; no
network, no DB. Honesty cases: missing log / files, an unfinished cycle, a
synthetic cycle, a stale dead-letter report, a plan-skip record from another
process, an on-demand daemon (no staleness threshold). The overall verdict is
never "healthy" and is ``unknown`` whenever a source is missing.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from observability import data_health as dh

UTC = timezone.utc
NOW = datetime(2026, 11, 16, 17, 40, tzinfo=UTC)
DAEMON_START = "2026-11-16T12:29:06+00:00"


def _line(ts: str, level: str, name: str, msg: str) -> str:
    return f"{ts}  {level:<8}  {name} — {msg}\n"


PRE_CYCLE = [
    _line("2026-11-16 13:29:28", "ERROR", "data.fmp_client",
          "FMP endpoint 'income-statement-ttm' is not available on this account's plan (HTTP 402). "
          "It is now skipped for the rest of this process"),
    # A previous cycle, fully finished.
    _line("2026-11-16 16:29:08", "INFO", "QuantTelemetry", "Initiating concurrent data fetching for 30 tickers..."),
    _line("2026-11-16 16:30:00", "WARNING", "data.sentiment_sources", "GDELT cooldown active for another 200s"),
    _line("2026-11-16 16:34:03", "INFO", "QuantTelemetry", "✅ Master Orchestration finished successfully."),
]

CYCLE = [
    _line("2026-11-16 17:29:08", "INFO", "QuantTelemetry", "Initiating concurrent data fetching for 37 tickers..."),
    _line("2026-11-16 17:29:30", "INFO", "data.sentiment_sources",
          "FMPNewsSource.fetch(XOM) unavailable: FMP endpoint 'news/stock' is out of plan; request skipped."),
    _line("2026-11-16 17:29:31", "INFO", "data.sentiment_sources",
          "FMPNewsSource.fetch(WFC) unavailable: FMP endpoint 'news/stock' is out of plan; request skipped."),
    _line("2026-11-16 17:30:00", "WARNING", "data.fmp_feeds_market",
          "fetch_economics_calendar failed: FMP returned HTTP 404 for 'economic-calendar'."),
    _line("2026-11-16 17:30:01", "WARNING", "FMPPaperBroker", "FMPPaperBroker: rejecting ET: quote is 2671118s old (max 900s)"),
    _line("2026-11-16 17:30:02", "ERROR", "Data_Engine", "Error fetching economic data from FRED: syntax error"),
    _line("2026-11-16 17:30:03", "WARNING", "data.edgar_fundamentals",
          "EDGAR cooldown active for another 250s after 3 consecutive failed requests (429/5xx)"),
    _line("2026-11-16 17:30:04", "WARNING", "data.sentiment_sources",
          "GDELTSource.fetch(AAPL): abandoning the remaining windows after 0 of them -- GDELT cooldown is open; request skipped."),
    _line("2026-11-16 17:30:05", "WARNING", "data.market_data",
          "CompositeProvider: primary fundamentals provider (fmp) returned nothing for DIV; falling back to raw yfinance .info."),
    "Traceback continuation line without a timestamp\n",
    _line("2026-11-16 17:34:03", "INFO", "QuantTelemetry", "✅ Master Orchestration finished successfully."),
    # After the cycle end: must not be counted for the cycle.
    _line("2026-11-16 17:50:00", "WARNING", "data.edgar_fundamentals", "EDGAR cooldown active for another 9s"),
]

CLEAN_CYCLE = [
    _line("2026-11-16 17:29:08", "INFO", "QuantTelemetry", "Initiating concurrent data fetching for 37 tickers..."),
    _line("2026-11-16 17:30:00", "INFO", "QuantTelemetry", "Routing data through Macro Engine..."),
    _line("2026-11-16 17:34:03", "INFO", "QuantTelemetry", "✅ Master Orchestration finished successfully."),
]


def _write(p: Path, obj) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(obj if isinstance(obj, str) else json.dumps(obj), encoding="utf-8")


def _set_mtime(p: Path, when: datetime) -> None:
    ts = when.timestamp()
    os.utime(p, (ts, ts))


def _make_output(out: Path, *, dead_entries=(), dl_generated="2026-11-16T17:33:05+00:00",
                 kill_switch=False, interval=3600, file_time=datetime(2026, 11, 16, 17, 34, tzinfo=UTC),
                 skips=None):
    _write(out / "daemon.json", {"pid": 3061, "state": "started", "interval_seconds": interval,
                                 "started_at": DAEMON_START, "stopped_at": None})
    _write(out / "execution_queue.json", {"generated_at": "2026-11-16T17:34:02+00:00", "intents": []})
    _write(out / "state_snapshot.json", {"timestamp": "2026-11-16T17:34:03+00:00",
                                         "macro_kill_switch": kill_switch})
    _write(out / "dead_letter.json", {"run_id": dl_generated, "generated_at": dl_generated,
                                      "entries": list(dead_entries)})
    for name in ("execution_queue.json", "state_snapshot.json", "dead_letter.json"):
        _set_mtime(out / name, file_time)
    if skips is not None:
        _write(out / "fmp_plan_skips.json", skips)


def _report(tmp_path, log_lines, *, queue_mode="primary", extended_hours_only=True, now=NOW, **kw):
    out = tmp_path / "output"
    logs = tmp_path / "logs"
    if log_lines is not None:
        _write(logs / "investyo.log", "".join(log_lines))
    if not (out / "daemon.json").exists():
        _make_output(out, **kw)
    return dh.build_report(output_dir=out, log_dir=logs, now=now, log_tz=UTC,
                           queue_mode=queue_mode, extended_hours_only=extended_hours_only)


def test_degraded_cycle_reports_each_feed(tmp_path):
    r = _report(tmp_path, PRE_CYCLE + CYCLE)
    assert r["overall"] == "degraded"
    c = r["latest_cycle"]
    assert c["status"] == "found" and c["n_tickers"] == 37 and c["finished"] is True
    assert c["started_at"] == "2026-11-16T17:29:08+00:00"
    f = r["feeds"]
    fmp = f["fmp"]["events_latest_cycle"]
    assert fmp["plan_skip_call"]["count"] == 2 and fmp["plan_skip_call"]["keys"] == ["news/stock"]
    assert fmp["http_404"]["keys"] == ["economic-calendar"]
    assert fmp["stale_quote_rejected"]["keys"] == ["ET"]
    assert f["fred_macro"]["status"] == "degraded"
    assert f["edgar"]["events_latest_cycle"]["cooldown"]["count"] == 1  # post-cycle line not counted
    assert f["gdelt"]["events_latest_cycle"]["cooldown"]["count"] == 1  # previous cycle not counted
    assert f["yfinance_fallback"]["events_latest_cycle"]["fundamentals_yfinance_info"]["count"] == 1
    # The latch was logged once, before this cycle: found via the daemon-lifetime scan.
    lt = f["fmp"]["plan_skips_logged_since_daemon_start"]
    assert lt["status"] == "degraded" and lt["endpoints"] == ["income-statement-ttm"]
    assert r["synthetic"]["status"] == "not_synthetic_per_log"


def test_clean_cycle_is_never_called_healthy(tmp_path):
    r = _report(tmp_path, CLEAN_CYCLE, skips={"schema_version": 1, "endpoints": {}})
    assert r["overall"] == "no_degradation_detected"
    assert "healthy" not in json.dumps(r).lower()
    for feed in dh.FEEDS:
        assert r["feeds"][feed]["status"] == "no_degradation_logged"
    assert r["dead_letter"]["status"] == "no_degradation_logged"
    assert r["output_files"]["execution_queue.json"]["stale"] is False


def test_missing_everything_is_unknown(tmp_path):
    # primary: the daemon should be writing execution_queue.json, so its absence
    # is unknown (off/shadow make it not_expected; see the missing-queue tests).
    r = dh.build_report(output_dir=tmp_path / "none", log_dir=tmp_path / "nolog", now=NOW, log_tz=UTC,
                        queue_mode="primary")
    assert r["overall"] == "unknown"
    assert r["daemon"]["status"] == "unknown"
    assert r["latest_cycle"]["status"] == "unknown"
    assert "not found" in r["latest_cycle"]["reason"]
    assert r["synthetic"]["status"] == "unknown"
    for feed in dh.FEEDS:
        assert r["feeds"][feed]["status"] == "unknown"
    assert r["dead_letter"]["status"] == "unknown"
    assert all(f["status"] == "unknown" and f["exists"] is False for f in r["output_files"].values())
    assert r["feeds"]["fmp"]["plan_skips_persisted"]["status"] == "unknown"
    assert r["feeds"]["fred_macro"]["snapshot_macro_kill_switch"]["value"] is None
    dh.format_report(r)  # text rendering never crashes on the empty report


def test_fmp_usage_is_reported_and_never_changes_the_feed_status(tmp_path, monkeypatch):
    from data import fmp_usage
    from settings import settings

    # Meter off (the test baseline): reported as unknown, with the reason.
    r = dh.build_report(output_dir=tmp_path / "none", log_dir=tmp_path / "nolog", now=NOW, log_tz=UTC)
    assert r["feeds"]["fmp"]["usage"]["status"] == "unknown"
    # Meter on with a ledger and an anchor: the usage block, as an upper bound.
    monkeypatch.setattr(settings, "FMP_USAGE_METER_ENABLED", True)
    monkeypatch.setattr(fmp_usage, "_maybe_housekeep", lambda: None)
    monkeypatch.setattr(fmp_usage, "_clock", lambda: datetime.fromisoformat("2026-12-02T12:00:00-05:00").timestamp())
    fmp_usage.record("quote", nbytes=2 * fmp_usage.MB)
    fmp_usage.record_anchor(1000, "2026-12-01T10:15-05:00")
    r = dh.build_report(output_dir=tmp_path / "none", log_dir=tmp_path / "nolog", now=NOW, log_tz=UTC)
    usage = r["feeds"]["fmp"]["usage"]
    assert usage["status"] == "ok" and usage["plan"]["base_mb"] == settings.FMP_PLAN_30D_LIMIT_MB
    assert r["feeds"]["fmp"]["status"] == "unknown"  # unchanged by the usage block
    assert any("data usage (30 days, upper bound)" in line for line in dh.format_report(r))


def test_log_without_a_cycle_is_unknown(tmp_path):
    r = _report(tmp_path, [_line("2026-11-16 17:00:00", "INFO", "x", "nothing")],
                skips={"schema_version": 1, "endpoints": {}})
    assert r["latest_cycle"]["status"] == "unknown"
    assert r["overall"] == "unknown"


def test_unfinished_cycle_is_flagged(tmp_path):
    r = _report(tmp_path, CYCLE[:4])
    c = r["latest_cycle"]
    assert c["finished"] is False and c["finished_at"] is None and "note" in c


def test_synthetic_cycle_is_degraded(tmp_path):
    lines = [
        _line("2026-11-16 17:29:08", "INFO", "QuantTelemetry", "Initiating concurrent data fetching for 3 tickers..."),
        _line("2026-11-16 17:29:09", "CRITICAL", "ProductionPipeline",
              "SYNTHETIC DATA: the cycle's data engine is MockDataEngine. This cycle still computes"),
        _line("2026-11-16 17:31:00", "INFO", "QuantTelemetry",
              "dead_letter.json not written: synthetic-data cycle (0 symbol(s) dead-lettered"),
        _line("2026-11-16 17:34:03", "INFO", "QuantTelemetry", "✅ Master Orchestration finished successfully."),
    ]
    r = _report(tmp_path, lines, skips={"schema_version": 1, "endpoints": {}},
                dl_generated="2026-11-16T16:33:05+00:00")
    assert r["synthetic"]["status"] == "synthetic"
    assert r["overall"] == "degraded"
    # The empty dead-letter file predates the cycle: not evidence of a clean cycle.
    assert r["dead_letter"]["covers_latest_cycle"] is False
    assert r["dead_letter"]["status"] == "unknown"


def test_dead_letter_entries_are_degraded(tmp_path):
    r = _report(tmp_path, CLEAN_CYCLE, dead_entries=[
        {"symbol": "XYZ", "stage": "edge_ratio", "error": "boom", "timestamp": "t"}])
    dl = r["dead_letter"]
    assert dl["status"] == "degraded" and dl["entries"][0]["symbol"] == "XYZ"


def test_plan_skip_record_matched_to_running_daemon(tmp_path):
    skips = {"schema_version": 1, "endpoints": {
        "batch-quote": {"reason": "HTTP 402", "pid": 3061,
                        "first_latched_at": "2026-11-16T14:32:56+00:00",
                        "last_latched_at": "2026-11-16T14:32:56+00:00"},
        # same pid but latched before this daemon started: pid reuse, not this process
        "news/stock": {"reason": "HTTP 402", "pid": 3061,
                       "last_latched_at": "2026-11-13T16:19:58+00:00"},
        "form-13f": {"reason": "HTTP 403", "pid": 999,
                     "last_latched_at": "2026-11-16T15:00:00+00:00"},
    }}
    r = _report(tmp_path, CLEAN_CYCLE, skips=skips)
    p = r["feeds"]["fmp"]["plan_skips_persisted"]
    assert [x["endpoint"] for x in p["current_daemon_process"]] == ["batch-quote"]
    assert {x["endpoint"] for x in p["other_or_earlier_processes"]} == {"news/stock", "form-13f"}
    assert r["feeds"]["fmp"]["status"] == "degraded"


def test_plan_skip_record_from_other_processes_only_is_not_degraded(tmp_path):
    skips = {"schema_version": 1, "endpoints": {
        "form-13f": {"reason": "HTTP 403", "pid": 999, "last_latched_at": "2026-11-16T15:00:00+00:00"}}}
    r = _report(tmp_path, CLEAN_CYCLE, skips=skips)
    assert r["feeds"]["fmp"]["plan_skips_persisted"]["status"] == "no_degradation_logged"
    assert r["feeds"]["fmp"]["status"] == "no_degradation_logged"


def test_missing_plan_skip_record_with_full_log_is_judged_on_the_log(tmp_path):
    r = _report(tmp_path, [_line("2026-11-16 12:00:00", "INFO", "x", "start")] + CLEAN_CYCLE)
    assert r["feeds"]["fmp"]["plan_skips_persisted"]["status"] == "unknown"
    # the log covers the daemon start, so the feed is judged on it; the record's
    # absence is still reported
    assert r["feeds"]["fmp"]["status"] == "no_degradation_logged"


def test_missing_plan_skip_record_and_partial_log_is_unknown(tmp_path):
    r = _report(tmp_path, CLEAN_CYCLE)  # no record, log starts after the daemon start
    assert r["feeds"]["fmp"]["status"] == "unknown"
    assert r["overall"] == "unknown"


def test_stale_files_and_on_demand_daemon(tmp_path):
    old = datetime(2026, 11, 16, 9, 0, tzinfo=UTC)
    r = _report(tmp_path, CLEAN_CYCLE, file_time=old, skips={"schema_version": 1, "endpoints": {}})
    q = r["output_files"]["execution_queue.json"]
    assert q["stale"] is True and q["status"] == "degraded"
    assert q["stale_after_seconds"] == 7200
    assert r["overall"] == "degraded"

    tmp2 = tmp_path / "ondemand"
    r2 = _report(tmp2, CLEAN_CYCLE, interval=0, skips={"schema_version": 1, "endpoints": {}})
    q2 = r2["output_files"]["state_snapshot.json"]
    assert q2["stale"] is None and q2["status"] == "unknown"
    assert q2["embedded_timestamp"] == "2026-11-16T17:34:03+00:00"


def test_kill_switch_true_is_ambiguous(tmp_path):
    r = _report(tmp_path, CLEAN_CYCLE, kill_switch=True)
    note = r["feeds"]["fred_macro"]["snapshot_macro_kill_switch"]["note"]
    assert note.startswith("True: either")


def test_log_timestamps_are_local_time(tmp_path):
    lines = [_line("2026-11-16 12:29:08", "INFO", "QuantTelemetry",
                   "Initiating concurrent data fetching for 1 tickers...")]
    parsed = dh.parse_lines(lines, ZoneInfo("America/New_York"))
    assert parsed[0].ts == datetime(2026, 11, 16, 17, 29, 8, tzinfo=UTC)


def test_rule_table_logger_filter():
    lines = dh.parse_lines([_line("2026-11-16 17:00:00", "WARNING", "some.other",
                                  "FMPPaperBroker: rejecting ET: quote is 5s old")], UTC)
    assert dh.match_rules(lines) == {}


def test_cli_json_and_text(tmp_path, monkeypatch, capsys):
    out = tmp_path / "output"
    _make_output(out, skips={"schema_version": 1, "endpoints": {}})
    _write(tmp_path / "logs" / "investyo.log", "".join(PRE_CYCLE + CYCLE))
    real = dh.build_report
    monkeypatch.setattr(dh, "build_report", lambda **kw: real(
        output_dir=out, log_dir=tmp_path / "logs", now=NOW, log_tz=UTC))
    assert dh.main(["--json"]) == 0
    assert json.loads(capsys.readouterr().out)["overall"] == "degraded"
    assert dh.main([]) == 0
    text = capsys.readouterr().out
    assert text.startswith("Data health: DEGRADED")
    assert "news/stock" in text and "income-statement-ttm" in text


def test_cli_failure_is_unknown(monkeypatch, capsys):
    def _boom(**kw):
        raise RuntimeError("disk gone")
    monkeypatch.setattr(dh, "build_report", _boom)
    assert dh.main(["--json"]) == 1
    assert json.loads(capsys.readouterr().out)["overall"] == "unknown"


@pytest.mark.parametrize("bad", ["{not json", json.dumps({"entries": "nope"})])
def test_malformed_dead_letter_is_unknown(tmp_path, bad):
    out = tmp_path / "output"
    _make_output(out)
    _write(out / "dead_letter.json", bad)
    r = dh.build_report(output_dir=out, log_dir=tmp_path / "nolog", now=NOW, log_tz=UTC)
    assert r["dead_letter"]["status"] == "unknown"


# ---------------------------------------------------------------------------
# Audit follow-ups: log coverage (F2), cycle age (F3), per-pid latches (F4)
# ---------------------------------------------------------------------------

EARLY = [_line("2026-11-16 12:00:00", "INFO", "InvestYo.orchestrator_daemon", "Starting daemon")]
EMPTY_SKIPS = {"schema_version": 2, "endpoints": {}}


def test_lifetime_scan_without_coverage_of_daemon_start_is_unknown(tmp_path):
    # The retained log starts at 17:29, after the daemon started at 12:29: a latch
    # logged in between may have been rotated away.
    r = _report(tmp_path, CLEAN_CYCLE, skips=EMPTY_SKIPS)
    lt = r["feeds"]["fmp"]["plan_skips_logged_since_daemon_start"]
    assert lt["status"] == "unknown" and lt["covers_daemon_start"] is False
    assert "partial coverage" in lt["reason"]
    assert lt["earliest_retained_log_line"] == "2026-11-16T17:29:08+00:00"


def test_lifetime_scan_with_coverage_and_no_latch_is_no_degradation(tmp_path):
    r = _report(tmp_path, EARLY + CLEAN_CYCLE, skips=EMPTY_SKIPS)
    lt = r["feeds"]["fmp"]["plan_skips_logged_since_daemon_start"]
    assert lt["status"] == "no_degradation_logged" and lt["covers_daemon_start"] is True
    assert r["overall"] == "no_degradation_detected"


def test_latch_found_without_full_coverage_is_still_degraded(tmp_path):
    r = _report(tmp_path, PRE_CYCLE + CYCLE)
    lt = r["feeds"]["fmp"]["plan_skips_logged_since_daemon_start"]
    assert lt["covers_daemon_start"] is False and lt["status"] == "degraded"


def test_cycle_age_is_reported(tmp_path):
    r = _report(tmp_path, EARLY + CLEAN_CYCLE, skips=EMPTY_SKIPS)
    c = r["latest_cycle"]
    assert c["age_seconds"] == (NOW - datetime(2026, 11, 16, 17, 29, 8, tzinfo=UTC)).total_seconds()
    assert c["possibly_not_latest"] is False and c["possibly_not_latest_reasons"] == []
    assert c["source_file"] == "investyo.log"


def test_old_cycle_is_flagged_possibly_not_latest(tmp_path):
    old = [
        _line("2026-11-16 12:00:00", "INFO", "x", "start"),
        _line("2026-11-16 12:10:00", "INFO", "QuantTelemetry", "Initiating concurrent data fetching for 5 tickers..."),
        _line("2026-11-16 12:15:00", "INFO", "QuantTelemetry", "✅ Master Orchestration finished successfully."),
    ]
    r = _report(tmp_path, old, skips=EMPTY_SKIPS)
    c = r["latest_cycle"]
    assert c["possibly_not_latest"] is True
    assert "more than 2x the daemon interval" in c["possibly_not_latest_reasons"][0]
    assert r["overall"] == "unknown"  # never "no_degradation_detected" on a possibly-old window
    assert "POSSIBLY NOT THE LATEST CYCLE" in "\n".join(dh.format_report(r))


def test_cycle_only_in_rotated_file_is_flagged(tmp_path):
    out, logs = tmp_path / "output", tmp_path / "logs"
    _make_output(out, skips=EMPTY_SKIPS)
    _write(logs / "investyo.log.1", "".join(EARLY + CLEAN_CYCLE))
    _write(logs / "investyo.log", _line("2026-11-16 17:35:00", "INFO", "x", "after rotation"))
    r = dh.build_report(output_dir=out, log_dir=logs, now=NOW, log_tz=UTC)
    c = r["latest_cycle"]
    assert c["source_file"] == "investyo.log.1"
    assert c["possibly_not_latest"] is True
    assert "found only in investyo.log.1" in c["possibly_not_latest_reasons"][0]


def test_missing_current_log_is_flagged(tmp_path):
    out, logs = tmp_path / "output", tmp_path / "logs"
    _make_output(out, skips=EMPTY_SKIPS)
    _write(logs / "investyo.log.1", "".join(EARLY + CLEAN_CYCLE))
    r = dh.build_report(output_dir=out, log_dir=logs, now=NOW, log_tz=UTC)
    assert any("investyo.log is missing" in x
               for x in r["latest_cycle"]["possibly_not_latest_reasons"])


def test_unknown_interval_does_not_flag_age(tmp_path):
    r = _report(tmp_path, EARLY + CLEAN_CYCLE, interval=0, skips=EMPTY_SKIPS)
    assert r["latest_cycle"]["possibly_not_latest"] is False


def test_v2_latches_split_daemon_and_script_for_the_same_endpoint(tmp_path):
    skips = {"schema_version": 2, "endpoints": {"news/stock": {"latches": [
        {"pid": 3061, "reason": "HTTP 402", "first_latched_at": "2026-11-16T13:00:00+00:00",
         "last_latched_at": "2026-11-16T13:00:00+00:00"},
        {"pid": 777, "reason": "HTTP 402", "first_latched_at": "2026-11-16T14:00:00+00:00",
         "last_latched_at": "2026-11-16T14:00:00+00:00"},
    ]}}}
    r = _report(tmp_path, EARLY + CLEAN_CYCLE, skips=skips)
    p = r["feeds"]["fmp"]["plan_skips_persisted"]
    assert [(x["endpoint"], x["pid"]) for x in p["current_daemon_process"]] == [("news/stock", 3061)]
    assert [(x["endpoint"], x["pid"]) for x in p["other_or_earlier_processes"]] == [("news/stock", 777)]
    assert p["status"] == "degraded"


# ---------------------------------------------------------------------------
# Audit follow-ups (2026-11-17): sub-fetch failures, unfinished cycles, stale
# quotes incl. the yfinance fill fallback, unattributable plan-skip latches,
# file staleness vs queue mode and the extended-hours window.
# ---------------------------------------------------------------------------

def _cycle_with(*extra, end=True):
    out = [_line("2026-11-16 17:29:08", "INFO", "QuantTelemetry",
                 "Initiating concurrent data fetching for 37 tickers...")]
    out += list(extra)
    if end:
        out.append(_line("2026-11-16 17:34:03", "INFO", "QuantTelemetry",
                         "✅ Master Orchestration finished successfully."))
    return EARLY + out


SUBFETCH_TIMEOUTS = [
    _line("2026-11-16 17:31:08", "WARNING", "QuantTelemetry",
          "Macro data fetch failed (dead-letter): timed out after 120.0s "
          "(settings.DATA_FETCH_TASK_TIMEOUT_SECONDS)"),
    _line("2026-11-16 17:31:08", "WARNING", "QuantTelemetry",
          "Fundamentals data fetch failed (dead-letter): timed out after 120.0s "
          "(settings.DATA_FETCH_TASK_TIMEOUT_SECONDS)"),
    _line("2026-11-16 17:31:08", "WARNING", "QuantTelemetry",
          "Fundamentals fetch timed out; keeping the 30/37 symbols that finished before the "
          "deadline (DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT)."),
    _line("2026-11-16 17:31:09", "WARNING", "QuantTelemetry",
          "Technical pricing data fetch failed (dead-letter): boom"),
    _line("2026-11-16 17:31:09", "WARNING", "QuantTelemetry",
          "Technical pricing fetch timed out with 10/40 symbols finished (25% < "
          "DATA_FETCH_PARTIAL_MIN_COVERAGE 80%); discarding the partial batch."),
]


def test_subfetch_failures_are_degraded_per_feed(tmp_path):
    r = _report(tmp_path, _cycle_with(*SUBFETCH_TIMEOUTS), skips=EMPTY_SKIPS, kill_switch=True)
    assert r["overall"] == "degraded"
    f = r["feeds"]
    macro = f["fred_macro"]["events_latest_cycle"]["macro_fetch_failed"]
    assert f["fred_macro"]["status"] == "degraded" and macro["keys"] == ["timed out"]
    fund = f["fundamentals"]["events_latest_cycle"]
    assert f["fundamentals"]["status"] == "degraded"
    assert fund["fetch_failed"]["keys"] == ["timed out"]
    assert fund["partial_batch_kept"]["keys"] == ["30/37"]
    tech = f["technical_bars"]["events_latest_cycle"]
    assert tech["fetch_failed"]["count"] == 1 and tech["fetch_failed"]["keys"] == []
    assert tech["partial_batch_discarded"]["keys"] == ["10/40"]
    # The forced kill switch must not read as a real stress reading.
    ks = f["fred_macro"]["snapshot_macro_kill_switch"]
    assert ks["macro_fetch_failed_latest_cycle"] is True
    assert "macro sub-fetch failed" in ks["note"] and "NOT a market-stress reading" in ks["note"]
    text = "\n".join(dh.format_report(r))
    assert "macro_fetch_failed: 1x" in text and "fundamentals: degraded" in text


def test_partial_batch_variants():
    lines = dh.parse_lines([
        _line("2026-11-16 17:31:00", "WARNING", "QuantTelemetry",
              "Technical pricing fetch timed out with 38/40 symbols finished, but required symbol(s) "
              "SPY did not finish; discarding the partial batch."),
        _line("2026-11-16 17:31:01", "WARNING", "QuantTelemetry",
              "Technical pricing: required symbol(s) XOM, KO finished with no data; they drop out of "
              "this cycle exactly as in a complete fetch."),
    ], UTC)
    ev = dh.match_rules(lines)["technical_bars"]
    assert ev["partial_batch_discarded"]["keys"] == ["38/40"]
    assert ev["kept_batch_required_symbols_no_data"]["keys"] == ["XOM, KO"]


def test_kill_switch_false_with_macro_fetch_failure_says_snapshot_is_older(tmp_path):
    r = _report(tmp_path, _cycle_with(SUBFETCH_TIMEOUTS[0]), skips=EMPTY_SKIPS, kill_switch=False)
    assert r["feeds"]["fred_macro"]["snapshot_macro_kill_switch"]["note"].startswith(
        "False, but the latest cycle's macro sub-fetch failed")


def test_clean_cycle_has_new_feeds_clean(tmp_path):
    r = _report(tmp_path, EARLY + CLEAN_CYCLE, skips=EMPTY_SKIPS)
    assert r["overall"] == "no_degradation_detected"
    assert r["feeds"]["fundamentals"]["status"] == "no_degradation_logged"
    assert r["feeds"]["technical_bars"]["status"] == "no_degradation_logged"
    assert r["latest_cycle"]["outcome"] == "finished"


@pytest.mark.parametrize("tail", [
    _line("2026-11-16 17:31:00", "ERROR", "OrchestratorDaemon",
          "Run 4f2a FAILED (PipelineFatalError): Asynchronous data gathering crashed"),
    _line("2026-11-16 17:31:00", "CRITICAL", "OrchestratorDaemon",
          "Run 4f2a FAILED (unexpected exception): boom"),
    _line("2026-11-16 17:31:00", "INFO", "OrchestratorDaemon",
          "OrchestratorDaemon started: engines warm, data_engine=DataEngine, interval_seconds=3600"),
])
def test_aborted_cycle_is_degraded(tmp_path, tail):
    r = _report(tmp_path, _cycle_with(tail, end=False), skips=EMPTY_SKIPS)
    c = r["latest_cycle"]
    assert c["finished"] is False and c["outcome"] == "aborted"
    assert c["outcome_status"] == "degraded"
    assert r["overall"] == "degraded"
    assert "ABORTED" in "\n".join(dh.format_report(r))


def test_unfinished_cycle_without_evidence_is_unknown_not_clean(tmp_path):
    r = _report(tmp_path, _cycle_with(end=False), skips=EMPTY_SKIPS)
    c = r["latest_cycle"]
    assert c["outcome"] == "unfinished_unknown" and c["outcome_status"] == "unknown"
    assert r["overall"] == "unknown"  # was "no_degradation_detected" before


def test_cycle_still_running_per_progress_json(tmp_path):
    out = tmp_path / "output"
    _make_output(out, skips=EMPTY_SKIPS)
    _write(out / "progress.json", {"state": "running", "stage": "ForecastingStep",
                                   "started_at": "2026-11-16T17:29:00+00:00",
                                   "updated_at": "2026-11-16T17:35:00+00:00"})
    r = _report(tmp_path, _cycle_with(end=False))
    c = r["latest_cycle"]
    assert c["outcome"] == "possibly_still_running" and "ForecastingStep" in c["note"]
    assert r["overall"] == "unknown"


def test_progress_json_failed_is_aborted_and_old_progress_is_ignored(tmp_path):
    out = tmp_path / "output"
    _make_output(out, skips=EMPTY_SKIPS)
    _write(out / "progress.json", {"state": "failed", "updated_at": "2026-11-16T17:33:00+00:00"})
    assert _report(tmp_path, _cycle_with(end=False))["latest_cycle"]["outcome"] == "aborted"
    # A progress.json from the previous cycle says nothing about this one.
    _write(out / "progress.json", {"state": "running", "updated_at": "2026-11-16T16:33:00+00:00"})
    assert _report(tmp_path, _cycle_with(end=False))["latest_cycle"]["outcome"] == "unfinished_unknown"


BROKER_LINES = [
    _line("2026-11-16 17:31:00", "WARNING", "FMPPaperBroker",
          "FMPPaperBroker: rejecting ET: quote has no timestamp"),
    _line("2026-11-16 17:31:01", "WARNING", "FMPPaperBroker",
          "FMPPaperBroker: FMP quote is 2671118s old (max 900s) for XOM; filling at yfinance's "
          "last 1-minute trade 110.5 (42s old) (PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED)"),
    _line("2026-11-16 17:31:02", "WARNING", "FMPPaperBroker",
          "FMPPaperBroker: FMP quote has no timestamp for WFC; yfinance has no trade today either"),
    _line("2026-11-16 17:31:03", "WARNING", "FMPPaperBroker",
          "FMPPaperBroker: FMP quote is 999s old (max 900s) for KO; yfinance's last trade is "
          "1200s old too (max 900s)"),
    _line("2026-11-16 17:31:04", "WARNING", "FMPPaperBroker",
          "FMPPaperBroker: yfinance fallback for PEP failed: HTTP 500"),
]


def test_stale_quote_variants_and_yfinance_fill_fallback(tmp_path):
    r = _report(tmp_path, _cycle_with(*BROKER_LINES), skips=EMPTY_SKIPS)
    fmp = r["feeds"]["fmp"]["events_latest_cycle"]
    assert fmp["stale_quote_rejected"]["keys"] == ["ET"]
    assert fmp["stale_quote_filled_via_yfinance"]["keys"] == ["XOM"]
    assert r["feeds"]["fmp"]["status"] == "degraded"
    yf = r["feeds"]["yfinance_fallback"]["events_latest_cycle"]
    assert yf["paper_fill_at_yfinance_price"]["keys"] == ["XOM"]  # same line, both feeds
    assert yf["paper_fill_fallback_unusable"]["keys"] == ["WFC", "KO"]
    assert yf["paper_fill_fallback_failed"]["keys"] == ["PEP"]
    assert r["feeds"]["yfinance_fallback"]["status"] == "degraded"


def test_one_rule_per_feed_per_line():
    lines = dh.parse_lines([BROKER_LINES[1]], UTC)
    ev = dh.match_rules(lines)
    assert set(ev) == {"fmp", "yfinance_fallback"}
    assert sum(k["count"] for k in ev["fmp"].values()) == 1
    assert sum(k["count"] for k in ev["yfinance_fallback"].values()) == 1


LATCHES = {"schema_version": 2, "endpoints": {"news/stock": {"latches": [
    {"pid": 3061, "reason": "HTTP 402", "last_latched_at": "2026-11-16T13:00:00+00:00"}]}}}


@pytest.mark.parametrize("daemon_json", [None, "{broken", {"state": "started", "interval_seconds": 3600},
                                         {"pid": 3061, "interval_seconds": 3600}])
def test_unattributable_plan_skip_latches_are_unknown(tmp_path, daemon_json):
    out = tmp_path / "output"
    _make_output(out, skips=LATCHES)
    if daemon_json is None:
        (out / "daemon.json").unlink()
    else:
        _write(out / "daemon.json", daemon_json)
    r = dh.build_report(output_dir=out, log_dir=tmp_path / "logs", now=NOW, log_tz=UTC,
                        queue_mode="primary", extended_hours_only=True)
    p = r["feeds"]["fmp"]["plan_skips_persisted"]
    assert p["status"] == "unknown" and "cannot be attributed" in p["reason"]
    assert [x["endpoint"] for x in p["unattributed"]] == ["news/stock"]
    assert p["current_daemon_process"] == [] and p["other_or_earlier_processes"] == []
    assert "unattributed" in "\n".join(dh.format_report(r))


def test_empty_plan_skip_record_without_daemon_json_is_unknown(tmp_path):
    out = tmp_path / "output"
    _make_output(out, skips=EMPTY_SKIPS)
    (out / "daemon.json").unlink()
    p = dh.plan_skips_record(out, dh.daemon_info(out))
    assert p["status"] == "unknown" and "cannot be tied" in p["reason"]


@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_queue_file_not_expected_outside_primary_mode(tmp_path, mode):
    old = datetime(2026, 11, 16, 9, 0, tzinfo=UTC)
    r = _report(tmp_path, EARLY + CLEAN_CYCLE, skips=EMPTY_SKIPS, queue_mode=mode)
    q = r["output_files"]["execution_queue.json"]
    assert q["status"] == "not_expected" and mode in q["reason"] and q["queue_mode"] == mode
    assert r["overall"] == "no_degradation_detected"
    # Stale, but still not counted; its age is still reported.
    r2 = _report(tmp_path / "stale", EARLY + CLEAN_CYCLE, skips=EMPTY_SKIPS, queue_mode=mode,
                 file_time=old)
    q2 = r2["output_files"]["execution_queue.json"]
    assert q2["status"] == "not_expected" and q2["stale"] is True and q2["age_seconds"] > 0
    assert r2["output_files"]["state_snapshot.json"]["status"] == "degraded"


def test_unreadable_queue_mode_is_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(dh, "_settings_value", lambda name: None)
    out = tmp_path / "output"
    _make_output(out, skips=EMPTY_SKIPS)
    r = dh.build_report(output_dir=out, log_dir=tmp_path / "logs", now=NOW, log_tz=UTC)
    q = r["output_files"]["execution_queue.json"]
    assert q["status"] == "unknown" and "could not be read" in q["reason"]


def _report_without_queue_file(tmp_path, mode):
    out = tmp_path / "output"
    _make_output(out, skips=EMPTY_SKIPS)
    (out / "execution_queue.json").unlink()
    logs = tmp_path / "logs"
    _write(logs / "investyo.log", "".join(EARLY + CLEAN_CYCLE))
    return dh.build_report(output_dir=out, log_dir=logs, now=NOW, log_tz=UTC,
                           queue_mode=mode, extended_hours_only=True)


@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_missing_queue_file_outside_primary_mode_does_not_drag_overall(tmp_path, mode):
    r = _report_without_queue_file(tmp_path, mode)
    q = r["output_files"]["execution_queue.json"]
    assert q["exists"] is False and q["status"] == "not_expected"
    assert "file not found" in q["reason"] and mode in q["reason"]
    assert r["overall"] == "no_degradation_detected"
    text = "\n".join(dh.format_report(r))
    assert "execution_queue.json: not_expected (file not found" in text


def test_missing_queue_file_in_primary_mode_is_unknown(tmp_path):
    r = _report_without_queue_file(tmp_path, "primary")
    q = r["output_files"]["execution_queue.json"]
    assert q["exists"] is False and q["status"] == "unknown" and q["reason"] == "file not found"
    assert r["overall"] == "unknown"
    assert "execution_queue.json: unknown (file not found)" in "\n".join(dh.format_report(r))


def test_missing_queue_file_with_unreadable_queue_mode_is_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(dh, "_settings_value", lambda name: None)
    out = tmp_path / "output"
    _make_output(out, skips=EMPTY_SKIPS)
    (out / "execution_queue.json").unlink()
    r = dh.build_report(output_dir=out, log_dir=tmp_path / "logs", now=NOW, log_tz=UTC)
    q = r["output_files"]["execution_queue.json"]
    assert q["status"] == "unknown" and "could not be read" in q["reason"]
    assert r["overall"] == "unknown"


def test_file_age_missing_not_expected_file():
    r = dh.file_age(Path("/nonexistent/x.json"), NOW, interval_seconds=3600, expected=False,
                    not_expected_reason="mode off")
    assert r == {"exists": False, "status": "not_expected", "reason": "file not found; mode off"}
    r2 = dh.file_age(Path("/nonexistent/x.json"), NOW, interval_seconds=3600)
    assert r2 == {"exists": False, "status": "unknown", "reason": "file not found"}


# Friday 2026-11-20; Saturday 2026-11-21 12:00 ET = 17:00 UTC.
SAT_NOON = datetime(2026, 11, 21, 17, 0, tzinfo=UTC)


def test_off_hours_wall_clock_staleness_is_informational(tmp_path):
    fri_1930_et = datetime(2026, 11, 21, 0, 30, tzinfo=UTC)  # Fri 19:30 ET
    r = _report(tmp_path, EARLY + CLEAN_CYCLE, skips=EMPTY_SKIPS, now=SAT_NOON,
                file_time=fri_1930_et)
    for name in ("execution_queue.json", "state_snapshot.json", "dead_letter.json"):
        f = r["output_files"][name]
        assert f["stale_wall_clock"] is True and f["stale"] is False
        assert f["status"] == "informational" and "wall clock" in f["reason"]
        assert f["extended_hours_seconds_since_write"] == 1800
    assert r["inside_extended_hours_window"] is False


def test_file_stale_during_the_window_is_degraded_even_off_hours(tmp_path):
    fri_10_et = datetime(2026, 11, 20, 15, 0, tzinfo=UTC)
    r = _report(tmp_path, EARLY + CLEAN_CYCLE, skips=EMPTY_SKIPS, now=SAT_NOON, file_time=fri_10_et)
    q = r["output_files"]["execution_queue.json"]
    assert q["status"] == "degraded" and q["extended_hours_seconds_since_write"] == 10 * 3600


def test_without_extended_hours_gate_wall_clock_counts(tmp_path):
    fri_1930_et = datetime(2026, 11, 21, 0, 30, tzinfo=UTC)
    r = _report(tmp_path, EARLY + CLEAN_CYCLE, skips=EMPTY_SKIPS, now=SAT_NOON,
                file_time=fri_1930_et, extended_hours_only=False)
    assert r["output_files"]["state_snapshot.json"]["status"] == "degraded"


def test_extended_hours_seconds_between():
    # Fri 03:00 ET -> Mon 05:00 ET: Fri 16h + Mon 1h, weekend excluded.
    start = datetime(2026, 11, 20, 8, 0, tzinfo=UTC)
    end = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    assert dh.extended_hours_seconds_between(start, end) == 17 * 3600
    assert dh.extended_hours_seconds_between(end, start) == 0.0
