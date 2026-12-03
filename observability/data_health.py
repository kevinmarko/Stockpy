"""
observability/data_health.py
============================
Read-only data-health report for the latest daemon cycle, for the operator and
the ``rh-*`` agents::

    python -m observability.data_health [--json]

It answers "what did the last cycle run without?":

* FMP endpoints skipped for plan entitlement (HTTP 402/403/entitlement body):
  ``OUTPUT_DIR/fmp_plan_skips.json`` (written by ``data/fmp_client.py`` when an
  endpoint is latched; entries are matched to the running daemon by pid and
  start time from ``daemon.json``), plus the latch's ERROR lines in the daemon
  log since the daemon started (a latch is logged once per process, so it is
  not repeated inside each cycle).
* FMP cooldowns/retries/404s/auth failures, stale or undated quotes at the
  paper broker (rejected, or filled at yfinance's price by the opt-in
  fallback), FRED/macro fallbacks, the orchestrator's dead-lettered or
  partially kept macro / fundamentals / technical-pricing sub-fetches, EDGAR
  and GDELT throttles or cooldowns, and yfinance fallbacks: the daemon log
  lines of the latest cycle, matched by the documented rule table
  :data:`LOG_RULES` (at most one rule per feed per line).
* Whether that cycle finished: no end line is ``aborted`` (degraded) when a
  failure / shutdown / restart line or ``progress.json`` state ``failed``
  follows the start, ``possibly_still_running`` (unknown) when
  ``progress.json`` says ``running``, else ``unfinished_unknown`` (unknown).
* Whether that cycle ran on synthetic data (the CRITICAL ``SYNTHETIC DATA:``
  line from ``pipeline/synthetic_gate.py``).
* The macro kill switch from ``state_snapshot.json``: ``MacroEconomicDTO.
  killSwitch`` is forced True when ``data_unavailable`` is set, so a False
  reading proves FRED data was available for that snapshot's cycle; a True
  reading is ambiguous unless the log shows a FRED fallback or a failed macro
  sub-fetch (then the note says it is not a stress reading).
* Dead-lettered symbols (``dead_letter.json``) and the age of the key output
  files (``execution_queue.json``, ``state_snapshot.json``, ``dead_letter.json``).
  ``execution_queue.json`` only counts in ``DAEMON_AGENTIC_QUEUE_MODE=primary``;
  with ``ORCHESTRATOR_EXTENDED_HOURS_ONLY`` staleness is measured in
  04:00-20:00 ET weekday window time.

Status words: ``degraded`` (evidence found), ``no_degradation_logged`` (the
source was read and showed nothing; this is not a health guarantee) and
``unknown`` (the source is missing or unreadable, or can't be attributed).
Output files can also be ``not_expected`` (the daemon is not configured to
rewrite it) or ``informational`` (old by wall clock only); neither counts. The
overall verdict is ``degraded`` > ``unknown`` > ``no_degradation_detected``;
it is never "healthy" by default.

Log format and time zone: lines follow ``alerting.setup_logging``'s
``%(asctime)s  %(levelname)-8s  %(name)s — %(message)s``, parsed with
``shared/observability_telemetry.py::parse_log_lines``. ``asctime`` is the
machine's LOCAL time with no offset (that helper labels it UTC; here it is
re-read as local), so the report converts it with the local zone rules.
Limits: the log has no pid or run id, so a script writing to the same file
during the cycle window is indistinguishable from the daemon; a cycle window is
"from the last ``Initiating concurrent data fetching`` line to the next
``Master Orchestration finished successfully.`` line (or end of file)".

It never writes anything and never touches the network.
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

DEGRADED = "degraded"
NO_DEGRADATION_LOGGED = "no_degradation_logged"
UNKNOWN = "unknown"
# Output-file statuses that never count toward the overall verdict; the age is
# still reported with them.
NOT_EXPECTED = "not_expected"    # the daemon is not configured to rewrite this file
INFORMATIONAL = "informational"  # old by wall clock, but cycles were gated off-hours

CYCLE_START_RE = re.compile(r"Initiating concurrent data fetching for (\d+) tickers")
CYCLE_END_MARKER = "Master Orchestration finished successfully."
#: Lines after a cycle start (with no end marker) proving the cycle will never
#: finish: the daemon recorded the run FAILED (desktop/daemon_runtime.py), the
#: standalone CLI exited on a fatal error (main_orchestrator.py), or the daemon
#: shut down / restarted (the process that ran the cycle is gone).
CYCLE_ABORT_RES: Tuple[re.Pattern, ...] = (
    re.compile(r"\bRun \S+ FAILED\b"),
    re.compile(r"Fatal pipeline error"),
    re.compile(r"OrchestratorDaemon shutdown complete"),
    re.compile(r"OrchestratorDaemon started\b"),
)
_ET_ZONE = "America/New_York"
LOG_FILES = ("investyo.log.1", "investyo.log")  # oldest first
STALE_FACTOR = 2.0  # a file older than 2x the daemon interval is "stale"
_SAMPLE_LEN = 220
_MAX_KEYS = 25


@dataclass(frozen=True)
class LogRule:
    """One log pattern that means a feed was unavailable or degraded."""
    feed: str
    kind: str
    pattern: re.Pattern
    logger_prefix: Optional[str] = None  # match only this logger name (prefix)


def _r(feed: str, kind: str, pattern: str, logger_prefix: Optional[str] = None) -> LogRule:
    return LogRule(feed, kind, re.compile(pattern), logger_prefix)


#: The rule table. A named group ``key`` (endpoint, symbol, status) is collected.
#: Sources: data/fmp_client.py, data/sentiment_sources.py (FMP news, GDELT),
#: data/edgar_fundamentals.py, data/market_data.py, data_engine.py,
#: macro_engine.py, execution/fmp_paper_broker.py, pipeline/synthetic_gate.py.
LOG_RULES: Tuple[LogRule, ...] = (
    _r("fmp", "plan_skip_latched",
       r"FMP endpoint '(?P<key>[^']+)' is not available on this account's plan", "data.fmp_client"),
    _r("fmp", "plan_skip_call", r"FMP endpoint '(?P<key>[^']+)' is out of plan; request skipped"),
    _r("fmp", "plan_refused", r"FMP endpoint '(?P<key>[^']+)' returned HTTP 40[23]"),
    _r("fmp", "auth_rejected", r"FMP_API_KEY rejected|FMP rejected the API key"),
    _r("fmp", "cooldown", r"FMP cooldown (active|is open)"),
    _r("fmp", "http_retry", r"FMP HTTP (?P<key>\d{3}) on '"),
    _r("fmp", "http_404", r"FMP returned HTTP 404 for '(?P<key>[^']+)'"),
    _r("fmp", "billing_402", r"HTTP 402 \(not a plan restriction\)"),
    # data/fmp_usage.py: the EOD runaway cap (once per process per ET day) and
    # a bulk job's refusal or partial admission.
    _r("fmp", "eod_runaway_cap", r"FMP EOD runaway cap: '(?P<key>[^']+)'", "data.fmp_usage"),
    _r("fmp", "bulk_job_refused", r"FMP job '(?P<key>[^']+)'.*(?:Refused|Partial):", "data.fmp_usage"),
    _r("fmp", "http_400", r"FMP returned HTTP 400 \(bad request\) for '(?P<key>[^']+)'"),
    # execution/fmp_paper_broker.py: a fill refused on a stale or undated FMP
    # quote ("rejecting X: quote is Ns old (max Ms)" / "quote has no timestamp"),
    # and a fill priced off yfinance because FMP's quote was stale
    # (_fresh_fallback_price, PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED): that line
    # is counted for BOTH fmp (the quote was stale) and yfinance_fallback (the
    # fallback was used). Kept loose on wording; the logger name is fixed.
    _r("fmp", "stale_quote_rejected",
       r"rejecting (?P<key>[^\s:]+):.*\b(?:quote|stale|timestamp)\b", "FMPPaperBroker"),
    _r("fmp", "stale_quote_filled_via_yfinance",
       r"FMP\b.*? for (?P<key>[^\s;]+); filling at yfinance", "FMPPaperBroker"),
    # data_engine sub-fetches in main_orchestrator.py::fetch_all_data_async
    # (each bounded by DATA_FETCH_TASK_TIMEOUT_SECONDS; a failure or timeout
    # dead-letters the whole batch, or keeps part of it with
    # DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT). ``key`` is "timed out" when it was a timeout.
    _r("fred_macro", "macro_fetch_failed",
       r"\bMacro data fetch failed\b(?:.*?(?P<key>timed out))?"),
    _r("fred_macro", "fred_fetch_error", r"Error fetching economic data from FRED"),
    _r("fred_macro", "sahm_fallback", r"Failed to calculate Sahm Rule from FRED|"
                                      r"FRED API is not active\. Using default Sahm"),
    _r("fred_macro", "fred_not_initialized", r"FRED API not initialized|FRED Initialization Failed"),
    _r("fred_macro", "fabricated_macro_values", r"fetch_macro_raw is returning fabricated"),
    _r("fred_macro", "macro_history_error", r"Error fetching macro history from FRED"),
    _r("edgar", "cooldown", r"EDGAR cooldown (active|is open)"),
    _r("edgar", "http_error", r"HTTP (?P<key>\d{3}) for https://\S*sec\.gov",
       "data.edgar_fundamentals"),
    _r("edgar", "fetch_failed", r"Failed to fetch (facts for CIK|SEC tickers)",
       "data.edgar_fundamentals"),
    _r("gdelt", "cooldown", r"GDELT cooldown (active|is open)"),
    _r("gdelt", "http_429", r"GDELT (returned )?HTTP 429"),
    _r("gdelt", "budget_exhausted", r"GDELTSource\.fetch\((?P<key>[^)]*)\): wall-clock budget reached"),
    _r("yfinance_fallback", "provider_chain_fallback",
       r"CompositeProvider: (quote|bars|fundamentals|dividends) provider (?P<key>\S+) "
       r"(raised for|returned nothing for)"),
    _r("yfinance_fallback", "fundamentals_yfinance_info",
       r"falling back to raw yfinance \.info"),
    _r("yfinance_fallback", "yfinance_info_empty", r"yfinance \.info fallback also returned nothing"),
    _r("yfinance_fallback", "yfinance_provider_failed",
       r"YFinanceProvider\.\w+\((?P<key>[^)]*)\) failed"),
    _r("yfinance_fallback", "paper_fill_at_yfinance_price",
       r"FMP\b.*? for (?P<key>[^\s;]+); filling at yfinance", "FMPPaperBroker"),
    _r("yfinance_fallback", "paper_fill_fallback_unusable",
       r"FMP\b.*? for (?P<key>[^\s;]+); yfinance(?:'s last trade\b|\s+has no trade)", "FMPPaperBroker"),
    _r("yfinance_fallback", "paper_fill_fallback_failed",
       r"yfinance fallback for (?P<key>\S+) failed", "FMPPaperBroker"),
    _r("fundamentals", "fetch_failed",
       r"\bFundamentals data fetch failed\b(?:.*?(?P<key>timed out))?"),
    _r("fundamentals", "partial_batch_kept",
       r"\bFundamentals fetch timed out(?=.*\bkeep)(?:.*?(?P<key>\d+/\d+))?"),
    _r("fundamentals", "partial_batch_discarded",
       r"\bFundamentals fetch timed out(?=.*\bdiscard)(?:.*?(?P<key>\d+/\d+))?"),
    _r("technical_bars", "fetch_failed",
       r"\bTechnical pricing data fetch failed\b(?:.*?(?P<key>timed out))?"),
    _r("technical_bars", "partial_batch_kept",
       r"\bTechnical pricing fetch timed out(?=.*\bkeep)(?:.*?(?P<key>\d+/\d+))?"),
    _r("technical_bars", "partial_batch_discarded",
       r"\bTechnical pricing fetch timed out(?=.*\bdiscard)(?:.*?(?P<key>\d+/\d+))?"),
    _r("technical_bars", "kept_batch_required_symbols_no_data",
       r"\bTechnical pricing: required symbol\(s\) (?P<key>.+?) finished with no data"),
    _r("synthetic", "synthetic_cycle", r"^SYNTHETIC DATA:"),
    _r("synthetic", "synthetic_writer_skip", r"not written: synthetic-data cycle"),
)

FEEDS = ("fmp", "fred_macro", "edgar", "gdelt", "yfinance_fallback", "fundamentals",
         "technical_bars")


@dataclass
class Line:
    ts: Optional[datetime]  # aware UTC
    level: str
    logger_name: str
    message: str
    source: str = ""  # log file the line came from



# --------------------------------------------------------------------------
# Log reading
# --------------------------------------------------------------------------

def _to_utc(naive_or_aware: Optional[datetime], log_tz: Optional[tzinfo]) -> Optional[datetime]:
    if naive_or_aware is None:
        return None
    naive = naive_or_aware.replace(tzinfo=None)
    local = naive.replace(tzinfo=log_tz) if log_tz is not None else naive.astimezone()
    return local.astimezone(timezone.utc)


def parse_lines(raw_lines: Iterable[str], log_tz: Optional[tzinfo] = None,
                source: str = "") -> List[Line]:
    """Parse raw log lines; continuation lines (no timestamp) are dropped."""
    from shared.observability_telemetry import parse_log_lines
    out: List[Line] = []
    for e in parse_log_lines(raw_lines):
        if not e.parsed:
            continue
        out.append(Line(_to_utc(e.timestamp, log_tz), e.level, e.logger_name, e.message, source))
    return out


def read_log(log_dir: Optional[Path], log_tz: Optional[tzinfo] = None) -> Tuple[List[Line], List[str]]:
    """Parsed lines of ``investyo.log.1`` then ``investyo.log`` and the names read."""
    if log_dir is None:
        return [], []
    lines: List[Line] = []
    read: List[str] = []
    for name in LOG_FILES:
        try:
            with (log_dir / name).open("r", encoding="utf-8", errors="replace") as fh:
                raw = fh.readlines()
        except OSError:
            continue
        lines.extend(parse_lines(raw, log_tz, source=name))
        read.append(name)
    return lines, read


def earliest_ts(lines: Sequence[Line]) -> Optional[datetime]:
    """Timestamp of the oldest retained parsed line, or None."""
    return next((ln.ts for ln in lines if ln.ts is not None), None)


def find_latest_cycle(lines: Sequence[Line]) -> Optional[Dict[str, Any]]:
    """Index window and metadata of the last cycle start in ``lines``, or None."""
    start = None
    for i in range(len(lines) - 1, -1, -1):
        if CYCLE_START_RE.search(lines[i].message):
            start = i
            break
    if start is None:
        return None
    end = None
    for j in range(start + 1, len(lines)):
        if CYCLE_END_MARKER in lines[j].message:
            end = j
            break
    m = CYCLE_START_RE.search(lines[start].message)
    return {
        "start_index": start,
        "end_index": end if end is not None else len(lines) - 1,
        "started_at": lines[start].ts.isoformat() if lines[start].ts else None,
        "finished": end is not None,
        "finished_at": (lines[end].ts.isoformat() if end is not None and lines[end].ts else None),
        "n_tickers": int(m.group(1)) if m else None,
        "source_file": lines[start].source or None,
    }


def cycle_staleness(cycle: Dict[str, Any], *, now: datetime, interval_seconds: Any,
                    log_files: Sequence[str]) -> Tuple[Optional[float], List[str]]:
    """``(age_seconds, reasons)``; a non-empty ``reasons`` means the cycle found
    may not be the daemon's latest one."""
    started = _parse_iso(cycle.get("started_at"))
    age = (now - started).total_seconds() if started else None
    reasons: List[str] = []
    try:
        interval = float(interval_seconds)
    except (TypeError, ValueError):
        interval = 0.0
    if age is None:
        reasons.append("cycle start time unparseable")
    elif interval > 0 and age > STALE_FACTOR * interval:
        reasons.append(f"started {age / 3600:.1f}h ago, more than {STALE_FACTOR:g}x the "
                       f"daemon interval ({interval:.0f}s)")
    current = LOG_FILES[-1]
    if current not in log_files:
        reasons.append(f"{current} is missing; only rotated logs were read")
    elif cycle.get("source_file") and cycle["source_file"] != current:
        reasons.append(f"found only in {cycle['source_file']}: {current} has no cycle start line "
                       "(rotation mid-cycle, or a newer start was not logged)")
    return age, reasons


def match_rules(lines: Sequence[Line], rules: Sequence[LogRule] = LOG_RULES) -> Dict[str, Dict[str, Any]]:
    """``{feed: {kind: {count, keys, first_at, last_at, sample}}}`` for matching lines.

    At most one rule per feed per line (the first in table order), so a line
    counts once per feed, but one line can count for two feeds (a paper fill
    priced off yfinance: FMP's quote was stale AND the fallback was used).
    """
    out: Dict[str, Dict[str, Any]] = {}
    for ln in lines:
        matched_feeds: set = set()
        for rule in rules:
            if rule.feed in matched_feeds:
                continue
            if rule.logger_prefix and not ln.logger_name.startswith(rule.logger_prefix):
                continue
            m = rule.pattern.search(ln.message)
            if not m:
                continue
            ev = out.setdefault(rule.feed, {}).setdefault(rule.kind, {
                "count": 0, "keys": [], "first_at": None, "last_at": None, "sample": None})
            ev["count"] += 1
            key = m.groupdict().get("key")
            if key and key not in ev["keys"] and len(ev["keys"]) < _MAX_KEYS:
                ev["keys"].append(key)
            ts = ln.ts.isoformat() if ln.ts else None
            ev["first_at"] = ev["first_at"] or ts
            ev["last_at"] = ts
            if ev["sample"] is None:
                ev["sample"] = ln.message[:_SAMPLE_LEN]
            matched_feeds.add(rule.feed)
    return out


# --------------------------------------------------------------------------
# Files
# --------------------------------------------------------------------------

def _read_json(path: Path) -> Tuple[Optional[Any], Optional[str]]:
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except FileNotFoundError:
        return None, "file not found"
    except (OSError, ValueError) as exc:
        return None, f"unreadable: {type(exc).__name__}"


def _parse_iso(v: Any) -> Optional[datetime]:
    if not v:
        return None
    try:
        dt = datetime.fromisoformat(str(v))
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def daemon_info(output_dir: Path) -> Dict[str, Any]:
    d, err = _read_json(output_dir / "daemon.json")
    if not isinstance(d, dict):
        return {"status": UNKNOWN, "reason": f"daemon.json {err or 'not an object'}"}
    return {"status": str(d.get("state") or UNKNOWN), "pid": d.get("pid"),
            "started_at": d.get("started_at"), "stopped_at": d.get("stopped_at"),
            "interval_seconds": d.get("interval_seconds"), "source": "daemon.json"}


def extended_hours_seconds_between(start: datetime, end: datetime) -> float:
    """Seconds of ``[start, end]`` inside the 04:00-20:00 ET weekday window.

    The same window as ``shared/market_hours.py::is_extended_hours`` (which
    gates the daemon's automatic cycles when ORCHESTRATOR_EXTENDED_HOURS_ONLY
    is on; it has no holiday calendar, so neither does this).
    """
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    if end <= start:
        return 0.0
    et = ZoneInfo(_ET_ZONE)
    day = start.astimezone(et).date()
    last = end.astimezone(et).date()
    total = 0.0
    for _ in range(4000):  # ~11 years; far past any staleness threshold
        if day > last:
            break
        if day.weekday() < 5:
            lo = max(start, datetime(day.year, day.month, day.day, 4, tzinfo=et))
            hi = min(end, datetime(day.year, day.month, day.day, 20, tzinfo=et))
            if hi > lo:
                total += (hi - lo).total_seconds()
        day += timedelta(days=1)
    return total


def file_age(path: Path, now: datetime, *, interval_seconds: Any,
             embedded_key: Optional[str] = None, expected: bool = True,
             not_expected_reason: Optional[str] = None,
             extended_hours_only: Optional[bool] = None) -> Dict[str, Any]:
    """mtime age, embedded timestamp and a staleness verdict vs 2x the daemon interval.

    ``expected=False``: the daemon is not configured to rewrite this file, so
    its age is reported with status ``not_expected`` and never counts.
    ``extended_hours_only=True``: the daemon's automatic cycles only run in the
    04:00-20:00 ET weekday window, so staleness is judged on the window time
    elapsed since the write; a file old only by wall clock is ``informational``.
    """
    try:
        st = path.stat()
    except OSError:
        if not expected:
            # Never written is the normal state of a file the daemon is not
            # configured to rewrite: it must not drag the overall verdict.
            return {"exists": False, "status": NOT_EXPECTED,
                    "reason": "file not found; " + (
                        not_expected_reason
                        or "the daemon is not configured to rewrite this file")}
        return {"exists": False, "status": UNKNOWN, "reason": "file not found"}
    mtime = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
    out: Dict[str, Any] = {"exists": True, "mtime": mtime.isoformat(),
                           "age_seconds": (now - mtime).total_seconds()}
    if embedded_key:
        d, err = _read_json(path)
        ts = _parse_iso(d.get(embedded_key)) if isinstance(d, dict) else None
        out["embedded_timestamp"] = ts.isoformat() if ts else None
        if ts is None:
            out["embedded_timestamp_reason"] = err or f"no parseable '{embedded_key}'"
    if not expected:
        out["status"] = NOT_EXPECTED
        out["reason"] = not_expected_reason or "the daemon is not configured to rewrite this file"
    try:
        interval = float(interval_seconds)
    except (TypeError, ValueError):
        interval = 0.0
    if interval <= 0:
        out["stale"] = None
        if expected:
            out["status"] = UNKNOWN
            out["reason"] = "daemon interval unknown or 0 (on-demand); no staleness threshold"
        return out
    limit = STALE_FACTOR * interval
    out["stale_after_seconds"] = limit
    wall_stale = out["age_seconds"] > limit
    out["stale_wall_clock"] = wall_stale
    if extended_hours_only:
        open_s = extended_hours_seconds_between(mtime, now)
        out["extended_hours_seconds_since_write"] = open_s
        stale = open_s > limit
    else:
        stale = wall_stale
    out["stale"] = stale
    if not expected:
        return out
    if stale:
        out["status"] = DEGRADED
    elif wall_stale:
        out["status"] = INFORMATIONAL
        out["reason"] = ("older than the threshold by wall clock only: automatic cycles are "
                         "skipped outside the 04:00-20:00 ET weekday window "
                         "(ORCHESTRATOR_EXTENDED_HOURS_ONLY), and less than the threshold of "
                         "window time has passed since the write")
    else:
        out["status"] = NO_DEGRADATION_LOGGED
    return out


def plan_skips_record(output_dir: Path, daemon: Dict[str, Any]) -> Dict[str, Any]:
    """Persisted FMP plan skips, split into the running daemon's and others'."""
    from data.fmp_client import FMP_PLAN_SKIPS_FILENAME
    d, err = _read_json(output_dir / FMP_PLAN_SKIPS_FILENAME)
    if not isinstance(d, dict) or not isinstance(d.get("endpoints"), dict):
        return {"status": UNKNOWN, "reason": (
            f"{FMP_PLAN_SKIPS_FILENAME} {err or 'malformed'} (written by data/fmp_client.py "
            "when an endpoint is first latched; a daemon started on older code never writes it)")}
    pid, started = daemon.get("pid"), _parse_iso(daemon.get("started_at"))
    attributable = pid is not None and started is not None
    current, other = [], []
    for path, e in sorted(d["endpoints"].items()):
        if not isinstance(e, dict):
            continue
        # v2: {"latches": [{pid, reason, first_latched_at, last_latched_at}, ...]}
        # (one per pid); v1: one flat entry with a single pid.
        latches = e.get("latches") if isinstance(e.get("latches"), list) else [e]
        for la in latches:
            if not isinstance(la, dict):
                continue
            row = {"endpoint": path, "reason": la.get("reason"), "pid": la.get("pid"),
                   "last_latched_at": la.get("last_latched_at")}
            latched = _parse_iso(la.get("last_latched_at"))
            same = (pid is not None and la.get("pid") == pid and started is not None
                    and latched is not None and latched >= started)
            (current if same else other).append(row)
    out = {"status": DEGRADED if current else NO_DEGRADATION_LOGGED,
           "current_daemon_process": current, "other_or_earlier_processes": other,
           "updated_at": d.get("updated_at"), "source": FMP_PLAN_SKIPS_FILENAME}
    if not attributable:
        # Without the daemon's pid and start time no latch can be tied to the
        # running daemon, so "none of them is ours" would be a guess.
        out["status"] = UNKNOWN
        out["unattributed"] = other
        out["other_or_earlier_processes"] = []
        why = daemon.get("reason") or "daemon.json has no pid or started_at"
        out["reason"] = (f"{len(other)} recorded latch(es) cannot be attributed to the running "
                         f"daemon ({why})" if other else
                         f"no latch recorded, but the record cannot be tied to the running daemon "
                         f"({why})")
    return out


def unfinished_cycle_outcome(after_start: Sequence[Line], progress: Any,
                             cycle_started: Optional[datetime]) -> Tuple[str, str, str]:
    """``(outcome, status, reason)`` for a cycle with no end line.

    ``aborted`` (degraded) when the log or ``progress.json`` shows it failed;
    ``possibly_still_running`` (unknown) when ``progress.json`` says it is
    running; else ``unfinished_unknown`` (unknown). Never clean.
    """
    for ln in after_start:
        for rx in CYCLE_ABORT_RES:
            if rx.search(ln.message):
                at = ln.ts.isoformat() if ln.ts else "unknown time"
                return ("aborted", DEGRADED,
                        f"logged after the cycle start at {at}: {ln.message[:_SAMPLE_LEN]}")
    if isinstance(progress, dict) and cycle_started is not None:
        state = str(progress.get("state") or "")
        updated = _parse_iso(progress.get("updated_at"))
        if updated is not None and updated >= cycle_started:
            if state == "failed":
                return ("aborted", DEGRADED,
                        f"progress.json state 'failed' (updated {updated.isoformat()})")
            if state == "running":
                return ("possibly_still_running", UNKNOWN,
                        f"progress.json state 'running' (stage {progress.get('stage')!r}, updated "
                        f"{updated.isoformat()}); a daemon killed mid-cycle also leaves 'running' "
                        "behind")
            return ("unfinished_unknown", UNKNOWN,
                    f"progress.json state {state!r} but no '{CYCLE_END_MARKER}' line was logged")
    return ("unfinished_unknown", UNKNOWN,
            f"no '{CYCLE_END_MARKER}' line and no failure line after the start, and "
            "progress.json does not cover this cycle: it failed without a log line, is still "
            "running, or ended another way")


def dead_letter(output_dir: Path, cycle_started: Optional[datetime]) -> Dict[str, Any]:
    d, err = _read_json(output_dir / "dead_letter.json")
    if not isinstance(d, dict) or not isinstance(d.get("entries"), list):
        return {"status": UNKNOWN, "reason": f"dead_letter.json {err or 'malformed'}"}
    gen = _parse_iso(d.get("generated_at"))
    entries = [e for e in d["entries"] if isinstance(e, dict)]
    out = {"generated_at": gen.isoformat() if gen else None, "n_entries": len(entries),
           "entries": [{"symbol": e.get("symbol"), "stage": e.get("stage"),
                        "error": str(e.get("error") or "")[:_SAMPLE_LEN]} for e in entries]}
    if gen is None or cycle_started is None:
        out["covers_latest_cycle"] = None
    else:
        out["covers_latest_cycle"] = gen >= cycle_started
    if entries:
        out["status"] = DEGRADED
    elif out["covers_latest_cycle"]:
        out["status"] = NO_DEGRADATION_LOGGED
    else:
        out["status"] = UNKNOWN
        out["reason"] = ("empty report, but not written during the latest cycle (synthetic or "
                         "failed cycle, or no cycle found in the log)")
    return out


# --------------------------------------------------------------------------
# Assembly
# --------------------------------------------------------------------------

def _feed_status(events: Optional[Dict[str, Any]], window_ok: bool) -> str:
    if events:
        return DEGRADED
    return NO_DEGRADATION_LOGGED if window_ok else UNKNOWN


def _settings_value(name: str) -> Any:
    try:
        from settings import settings
        return getattr(settings, name)
    except Exception:  # noqa: BLE001 -- reported as unknown by the caller
        return None


def build_report(*, output_dir: Path, log_dir: Optional[Path], now: Optional[datetime] = None,
                 log_tz: Optional[tzinfo] = None, queue_mode: Optional[str] = None,
                 extended_hours_only: Optional[bool] = None) -> Dict[str, Any]:
    """The report. ``queue_mode`` / ``extended_hours_only`` default to this
    process's ``settings.DAEMON_AGENTIC_QUEUE_MODE`` /
    ``settings.ORCHESTRATOR_EXTENDED_HOURS_ONLY`` (runtime flags store applied);
    a daemon started before a later flag change may still run on the old value."""
    now = now or datetime.now(timezone.utc)
    if queue_mode is None:
        qm = _settings_value("DAEMON_AGENTIC_QUEUE_MODE")
        queue_mode = str(qm).strip().lower() if qm is not None else None
    if extended_hours_only is None:
        eh = _settings_value("ORCHESTRATOR_EXTENDED_HOURS_ONLY")
        extended_hours_only = bool(eh) if eh is not None else None
    daemon = daemon_info(output_dir)
    lines, log_files = read_log(log_dir, log_tz)
    cycle = find_latest_cycle(lines)
    window_ok = cycle is not None
    if cycle is None:
        cycle_report: Dict[str, Any] = {
            "status": UNKNOWN,
            "reason": ("daemon log not found" if not log_files
                       else "no 'Initiating concurrent data fetching' line in the retained log"),
            "log_files_read": log_files}
        events: Dict[str, Dict[str, Any]] = {}
    else:
        window = lines[cycle["start_index"]:cycle["end_index"] + 1]
        events = match_rules(window)
        cycle_report = {k: v for k, v in cycle.items() if not k.endswith("_index")}
        cycle_report["status"] = "found"
        cycle_report["log_files_read"] = log_files
        age, stale_reasons = cycle_staleness(cycle, now=now,
                                             interval_seconds=daemon.get("interval_seconds"),
                                             log_files=log_files)
        cycle_report["age_seconds"] = age
        cycle_report["possibly_not_latest"] = bool(stale_reasons)
        cycle_report["possibly_not_latest_reasons"] = stale_reasons
    cycle_started = _parse_iso(cycle["started_at"]) if cycle else None
    if cycle is not None:
        if cycle["finished"]:
            cycle_report["outcome"], cycle_report["outcome_status"] = "finished", NO_DEGRADATION_LOGGED
        else:
            progress, _ = _read_json(output_dir / "progress.json")
            outcome, o_status, o_reason = unfinished_cycle_outcome(
                lines[cycle["start_index"] + 1:], progress, cycle_started)
            cycle_report["outcome"] = outcome
            cycle_report["outcome_status"] = o_status
            cycle_report["note"] = o_reason

    # Synthetic gate.
    syn = events.get("synthetic")
    synthetic = {"status": ("synthetic" if syn else "not_synthetic_per_log" if window_ok else UNKNOWN),
                 "events": syn or {}}

    # Feeds.
    feeds: Dict[str, Any] = {}
    for feed in FEEDS:
        feeds[feed] = {"status": _feed_status(events.get(feed), window_ok),
                       "events_latest_cycle": events.get(feed) or {}}

    # FMP plan skips over the daemon's lifetime (latched once per process).
    started = _parse_iso(daemon.get("started_at"))
    if started is not None and log_files:
        life = [ln for ln in lines if ln.ts is not None and ln.ts >= started]
        latched = match_rules(life, [r for r in LOG_RULES if r.kind == "plan_skip_latched"])
        first = earliest_ts(lines)
        covers = first is not None and first <= started
        if latched:
            life_status = DEGRADED  # evidence found, whatever the coverage
        elif covers:
            life_status = NO_DEGRADATION_LOGGED
        else:
            life_status = UNKNOWN
        lifetime = {"status": life_status,
                    "since": started.isoformat(),
                    "earliest_retained_log_line": first.isoformat() if first else None,
                    "covers_daemon_start": covers,
                    "endpoints": (latched.get("fmp", {}).get("plan_skip_latched", {}).get("keys", [])),
                    "note": "log lines of the latch since daemon start; the log has no pid"}
        if not covers:
            lifetime["reason"] = ("partial coverage: the retained log starts after the daemon "
                                  "started, so a latch logged before then may be missing")
    else:
        lifetime = {"status": UNKNOWN,
                    "reason": "daemon start time or daemon log unavailable"}
    persisted = plan_skips_record(output_dir, daemon)
    fmp = feeds["fmp"]
    # FMP 30-day data usage (data/fmp_usage.py): informational, an upper bound;
    # it never changes the feed status (usage is not degradation).
    try:
        from data.fmp_usage import usage_report

        fmp["usage"] = usage_report()
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        fmp["usage"] = {"status": UNKNOWN, "reason": f"usage meter unreadable ({exc})"}
    fmp["plan_skips_persisted"] = persisted
    fmp["plan_skips_logged_since_daemon_start"] = lifetime
    if DEGRADED in (persisted["status"], lifetime["status"]):
        fmp["status"] = DEGRADED
    elif persisted["status"] == UNKNOWN and lifetime["status"] == UNKNOWN:
        # Plan skips are latched (and logged) once per process, so the cycle
        # window alone cannot show them; with neither source readable the
        # FMP verdict is unknown, not clean.
        fmp["status"] = UNKNOWN
        fmp["reason"] = "neither fmp_plan_skips.json nor a log covering the daemon start is available"

    # Macro kill switch from the snapshot.
    snap, snap_err = _read_json(output_dir / "state_snapshot.json")
    ks = snap.get("macro_kill_switch") if isinstance(snap, dict) else None
    snap_ts = _parse_iso(snap.get("timestamp")) if isinstance(snap, dict) else None
    macro_events = events.get("fred_macro") or {}
    macro_fetch = macro_events.get("macro_fetch_failed")
    same_cycle = (snap_ts is not None and cycle_started is not None and snap_ts >= cycle_started)
    timing = ("" if same_cycle else
              "; the snapshot may not be from that cycle (its timestamp is "
              f"{snap_ts.isoformat() if snap_ts else 'unknown'})")
    if ks is True and macro_fetch:
        ks_note = ("True, and the latest cycle's macro sub-fetch failed ("
                   f"{macro_fetch['sample']}): the macro inputs were missing, so data_unavailable "
                   "forced the kill switch; this is NOT a market-stress reading" + timing)
    elif ks is True and macro_events:
        ks_note = ("True, and the latest cycle logged FRED/macro failures ("
                   f"{', '.join(sorted(macro_events))}): most likely the forced data_unavailable "
                   "kill switch, not a market-stress reading" + timing)
    elif ks is False and macro_fetch:
        ks_note = ("False, but the latest cycle's macro sub-fetch failed: this snapshot predates "
                   "that cycle or was not rewritten by it" + timing)
    elif ks is False:
        ks_note = ("False: MacroEconomicDTO.data_unavailable was not set for this snapshot's cycle "
                   "(killSwitch is forced True when it is)")
    elif ks is True:
        ks_note = ("True: either a real stress reading or data_unavailable; see the FRED log "
                   "events to tell which")
    else:
        ks_note = f"unavailable ({snap_err or 'no macro_kill_switch field'})"
    feeds["fred_macro"]["snapshot_macro_kill_switch"] = {
        "value": ks, "note": ks_note, "macro_fetch_failed_latest_cycle": bool(macro_fetch),
        "snapshot_timestamp": snap.get("timestamp") if isinstance(snap, dict) else None}

    interval = daemon.get("interval_seconds")
    try:
        from shared.market_hours import is_extended_hours
        in_window: Optional[bool] = is_extended_hours(now)
    except Exception:  # noqa: BLE001 -- informational only
        in_window = None
    # The daemon writes the real execution_queue.json only in primary queue
    # mode (shadow writes OUTPUT_DIR/shadow/execution_queue.json; off writes none).
    if queue_mode == "primary":
        q_expected, q_reason = True, None
    elif queue_mode in ("off", "shadow"):
        q_expected = False
        q_reason = (f"DAEMON_AGENTIC_QUEUE_MODE={queue_mode}: the daemon does not write this file"
                    + (" (shadow mode writes shadow/execution_queue.json)"
                       if queue_mode == "shadow" else ""))
    else:
        q_expected, q_reason = False, None
    eh = {"interval_seconds": interval, "extended_hours_only": extended_hours_only}
    files = {
        "execution_queue.json": file_age(output_dir / "execution_queue.json", now,
                                         embedded_key="generated_at", expected=q_expected,
                                         not_expected_reason=q_reason, **eh),
        "state_snapshot.json": file_age(output_dir / "state_snapshot.json", now,
                                        embedded_key="timestamp", **eh),
        "dead_letter.json": file_age(output_dir / "dead_letter.json", now,
                                     embedded_key="generated_at", **eh),
    }
    files["execution_queue.json"]["queue_mode"] = queue_mode
    if queue_mode not in ("off", "shadow", "primary"):
        # Can't tell whether the daemon should be writing it: unknown, not clean.
        files["execution_queue.json"]["status"] = UNKNOWN
        files["execution_queue.json"]["reason"] = (
            "DAEMON_AGENTIC_QUEUE_MODE could not be read; cannot tell whether the daemon "
            "should be rewriting this file")

    dl = dead_letter(output_dir, cycle_started)

    syn_status = {"synthetic": DEGRADED, UNKNOWN: UNKNOWN}.get(synthetic["status"],
                                                               NO_DEGRADATION_LOGGED)
    statuses = [syn_status] + [f["status"] for f in feeds.values()] + [dl["status"]]
    if cycle_report.get("possibly_not_latest"):
        statuses.append(UNKNOWN)  # the window read may not be the daemon's latest cycle
    if cycle_report.get("outcome_status"):
        # An aborted cycle is degraded; one still running (or that ended with
        # no end line) is unknown: its window is incomplete, so "nothing
        # logged" proves nothing.
        statuses.append(cycle_report["outcome_status"])
    statuses += [f["status"] for f in files.values()
                 if f["status"] not in (NOT_EXPECTED, INFORMATIONAL)]
    overall = (DEGRADED if DEGRADED in statuses else UNKNOWN if UNKNOWN in statuses
               else "no_degradation_detected")
    return {
        "generated_at": now.isoformat(),
        "overall": overall,
        "status_words": {
            DEGRADED: "evidence of an unavailable or degraded input",
            NO_DEGRADATION_LOGGED: "source read, nothing found (not a health guarantee)",
            UNKNOWN: "source missing or unreadable",
            NOT_EXPECTED: "output file the daemon is not configured to rewrite (age only)",
            INFORMATIONAL: "output file old by wall clock only, outside the cycle window",
        },
        "daemon": daemon,
        "latest_cycle": cycle_report,
        "synthetic": synthetic,
        "feeds": feeds,
        "dead_letter": dl,
        "output_files": files,
        "inside_extended_hours_window": in_window,
        "extended_hours_only": extended_hours_only,
        "limits": [
            ("Log lines carry no pid or run id; another process logging to the same file in "
             "the cycle window is counted too."),
            ("No log line is not proof of health: some conditions are logged once per process "
             "(FMP latch, cooldown openings)."),
            ("Outside the 04:00-20:00 ET weekday window automatic cycles are skipped "
             "(ORCHESTRATOR_EXTENDED_HOURS_ONLY), so file staleness counts window time only; "
             "the window has no holiday calendar."),
        ],
    }


# --------------------------------------------------------------------------
# Text output
# --------------------------------------------------------------------------

def _age(sec: Any) -> str:
    try:
        s = float(sec)
    except (TypeError, ValueError):
        return "n/a"
    return f"{s / 3600:.1f}h" if s >= 3600 else f"{s / 60:.0f}m"


def format_report(r: Dict[str, Any]) -> List[str]:
    lines = [f"Data health: {r['overall'].upper()}  (generated {r['generated_at']})"]
    d = r["daemon"]
    lines.append(f"  Daemon: {d.get('status')} pid={d.get('pid')} started {d.get('started_at')} "
                 f"interval {d.get('interval_seconds')}s" if "pid" in d
                 else f"  Daemon: unknown ({d.get('reason')})")
    c = r["latest_cycle"]
    if c["status"] == "found":
        lines.append(f"  Latest cycle: started {c['started_at']} ({_age(c.get('age_seconds'))} ago), "
                     f"{c['n_tickers']} tickers, "
                     f"finished {c['finished_at'] if c['finished'] else 'NOT LOGGED'}")
        if not c["finished"]:
            lines.append(f"    {str(c.get('outcome')).upper()}: {c.get('note')}")
        for why in c.get("possibly_not_latest_reasons") or []:
            lines.append(f"    POSSIBLY NOT THE LATEST CYCLE: {why}")
    else:
        lines.append(f"  Latest cycle: unknown ({c.get('reason')})")
    lines.append(f"  Synthetic data: {r['synthetic']['status']}")
    for feed, f in r["feeds"].items():
        lines.append(f"  {feed}: {f['status']}")
        for kind, ev in f["events_latest_cycle"].items():
            keys = f" [{', '.join(ev['keys'][:8])}{', ...' if len(ev['keys']) > 8 else ''}]" if ev["keys"] else ""
            lines.append(f"    {kind}: {ev['count']}x{keys}")
        if feed == "fmp":
            p, lt = f["plan_skips_persisted"], f["plan_skips_logged_since_daemon_start"]
            if p["status"] == UNKNOWN:
                lines.append(f"    plan skips (persisted): unknown ({p['reason']})")
                if p.get("unattributed"):
                    lines.append("    plan skips (persisted, unattributed): "
                                 + ", ".join(x["endpoint"] for x in p["unattributed"]))
            else:
                cur = ", ".join(x["endpoint"] for x in p["current_daemon_process"]) or "none"
                lines.append(f"    plan skips (persisted, running daemon): {cur}")
            usage = f.get("usage") or {}
            if usage.get("status") == "ok":
                plan = usage.get("plan") or {}
                used = usage.get("used_mb")
                lines.append(
                    "    data usage (30 days, upper bound): "
                    + ("unknown (" + str(usage.get("used_reason")) + ")" if used is None
                       else f"<= {used:.0f} MB of {plan.get('limit_in_force_mb', 0):.0f} MB in force")
                    + (f"; boost until {plan.get('boost_until')}" if plan.get("boost_active") else ""))
            else:
                lines.append(f"    data usage: unknown ({usage.get('reason')})")
            if lt["status"] == UNKNOWN:
                lines.append(f"    plan skips (log since daemon start): unknown ({lt['reason']})")
            else:
                lines.append("    plan skips (log since daemon start): "
                             + (", ".join(lt["endpoints"]) or "none"))
        if feed == "fred_macro":
            lines.append(f"    snapshot macro_kill_switch: {f['snapshot_macro_kill_switch']['note']}")
    dl = r["dead_letter"]
    if dl["status"] == UNKNOWN and "n_entries" not in dl:
        lines.append(f"  Dead letter: unknown ({dl.get('reason')})")
    else:
        syms = ", ".join(f"{e['symbol']}@{e['stage']}" for e in dl["entries"]) or "none"
        lines.append(f"  Dead letter: {dl['status']} ({dl['n_entries']} entries: {syms}; "
                     f"generated {dl['generated_at']})")
    for name, f in r["output_files"].items():
        if not f.get("exists"):
            lines.append(f"  {name}: {f.get('status', UNKNOWN)} ({f.get('reason')})")
            continue
        stale = {True: "STALE", False: "fresh", None: "staleness unknown"}[f.get("stale")]
        lines.append(f"  {name}: {f['status']}, age {_age(f['age_seconds'])} ({stale})"
                     + (f", embedded ts {f.get('embedded_timestamp')}" if "embedded_timestamp" in f else "")
                     + (f" -- {f['reason']}" if f.get("reason") else ""))
    if r["inside_extended_hours_window"] is False:
        lines.append("  Note: outside the 04:00-20:00 ET weekday window; automatic cycles are skipped.")
    return lines


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only data-health report for the latest daemon cycle.")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        from settings import settings
        report = build_report(output_dir=Path(settings.OUTPUT_DIR),
                              log_dir=Path(settings.LOCAL_DATA_ROOT) / "logs")
    except Exception as exc:  # noqa: BLE001 -- say so, never a fabricated report
        err = {"overall": UNKNOWN, "reason": f"{type(exc).__name__}: {exc}"}
        print(json.dumps(err, indent=2) if args.json else f"Data health: UNKNOWN ({err['reason']})")
        return 1
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        for line in format_report(report):
            print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
