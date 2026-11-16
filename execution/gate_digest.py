"""Read-only digest of why the execution queue's intents were (or were not) gated.

``python -m execution.gate_digest [--json] [--queue PATH] [--output-dir DIR]``
summarizes ``OUTPUT_DIR/execution_queue.json`` (the queue
``execution/compose.py`` writes): per intent the symbol, side, target
notional, ``gate_allowed`` / ``allow_place``, and every ``gate_reasons`` entry
parsed into its check name, observed value and threshold, plus a count of
intents blocked per check.

``--history [--days N]`` instead streams ``OUTPUT_DIR/risk_gate_blocks.jsonl``
(``PreTradeRiskGate._append_block_log``) and counts blocks per check per
America/New_York day over the last ``N`` days (default 7).

Honesty contract (CONSTRAINT #4 / #6)
-------------------------------------
* Reads only. Never writes a file, never touches a broker, never re-runs the
  gate -- it reports what the queue builder already recorded.
* A reason is parsed by an explicit pattern for the check's own message
  format in ``execution/risk_gate.py``. A reason no pattern matches keeps
  ``observed``/``threshold`` ``None`` and ``parsed=False``; no number is
  guessed out of free text.
* A missing, unreadable, corrupt or wrongly-shaped queue (or block log) is an
  explicit ``status="unavailable"`` result with a reason and exit code 2,
  never a crash and never an empty "all clear".
* ``PreTradeRiskGate.run_all`` stops at the first failing check, so each
  blocked intent normally carries one reason: checks after it were not
  evaluated, and their absence is not a pass.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

try:  # stdlib since 3.9; guarded so a broken tz database degrades, not crashes
    from zoneinfo import ZoneInfo

    _ET: Any = ZoneInfo("America/New_York")
    _DAY_TZ = "America/New_York"
except Exception:  # pragma: no cover - platform without tz data
    _ET = timezone.utc
    _DAY_TZ = "UTC"

QUEUE_FILENAME = "execution_queue.json"
BLOCK_LOG_FILENAME = "risk_gate_blocks.jsonl"

EXIT_OK = 0
EXIT_UNAVAILABLE = 2

STATUS_OK = "ok"
STATUS_UNAVAILABLE = "unavailable"

#: Shown with every queue digest: why one reason per blocked intent is normal.
FIRST_FAILURE_NOTE = (
    "PreTradeRiskGate.run_all stops at the first failing check: checks after it were "
    "not evaluated for that intent, so their absence is not a pass."
)
HISTORY_SCOPE_NOTE = (
    "risk_gate_blocks.jsonl records every PreTradeRiskGate block from any caller "
    "(the queue builder and the paper broker path alike), not only queue intents."
)

_NUM = r"-?[0-9][0-9,]*(?:\.[0-9]+)?"


def _num(text: Optional[str]) -> Optional[float]:
    """Parse a number captured by ``_NUM`` (commas allowed); None if not finite."""
    if text is None:
        return None
    try:
        value = float(text.replace(",", ""))
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _safe_float(value: Any) -> Optional[float]:
    """A finite float from a JSON value, else None (never 0.0 for missing)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


@dataclass
class ParsedReason:
    """One ``gate_reasons`` entry, split into its parts where the text has them."""

    raw: str
    check: str
    message: str
    parsed: bool = False
    observed: Optional[float] = None
    threshold: Optional[float] = None
    comparator: Optional[str] = None
    unit: Optional[str] = None
    fields: Dict[str, Any] = field(default_factory=dict)


# Each parser takes the message (the text after "<check>: ") and fills the
# ParsedReason in place, returning True when its pattern matched. Patterns
# mirror the f-strings in execution/risk_gate.py; keep them in step.
_Parser = Callable[[str, ParsedReason], bool]


def _p_hmm_regime(msg: str, out: ParsedReason) -> bool:
    m = re.search(rf"HMM risk-off=({_NUM}) > block threshold ({_NUM})", msg)
    if not m:
        return False
    out.observed, out.threshold = _num(m.group(1)), _num(m.group(2))
    out.comparator, out.unit = ">", "probability"
    out.fields = {"metric": "hmm_risk_off_probability"}
    return True


def _p_portfolio_heat(msg: str, out: ParsedReason) -> bool:
    m = re.search(rf"portfolio heat ({_NUM})% > limit ({_NUM})%", msg)
    if not m:
        return False
    out.observed, out.threshold = _num(m.group(1)), _num(m.group(2))
    out.comparator, out.unit = ">", "%"
    out.fields = {"metric": "portfolio_heat_pct"}
    return True


def _p_max_position_size(msg: str, out: ParsedReason) -> bool:
    m = re.search(rf"notional \$({_NUM}) > max \$({_NUM})", msg)
    if not m:
        return False
    out.observed, out.threshold = _num(m.group(1)), _num(m.group(2))
    out.comparator, out.unit = ">", "$"
    out.fields = {"metric": "order_notional"}
    eq = re.search(rf"of \$({_NUM}) equity", msg)
    if eq:
        out.fields["equity"] = _num(eq.group(1))
    return True


def _p_max_correlation(msg: str, out: ParsedReason) -> bool:
    m = re.search(rf"\|r\|=({_NUM}) > threshold ({_NUM})", msg)
    if m:
        out.observed, out.threshold = _num(m.group(1)), _num(m.group(2))
        out.comparator, out.unit = ">", "|r|"
        out.fields = {"metric": "abs_correlation"}
        pair = re.match(r"\s*(\S+)\s*↔\s*(\S+):", msg)
        if pair:
            out.fields["pair"] = [pair.group(1), pair.group(2)]
        return True
    if "correlation is NaN" in msg:
        # Fail-closed block on a degenerate series: there is no observed value.
        out.fields = {"metric": "abs_correlation", "observed_unavailable": "correlation is NaN"}
        return True
    return False


def _p_daily_loss_limit(msg: str, out: ParsedReason) -> bool:
    m = re.search(rf"intraday P&L ({_NUM})% < limit ({_NUM})%", msg)
    if not m:
        return False
    out.observed, out.threshold = _num(m.group(1)), _num(m.group(2))
    out.comparator, out.unit = "<", "%"
    out.fields = {"metric": "intraday_pnl_pct"}
    return True


def _p_macro_kill_switch(msg: str, out: ParsedReason) -> bool:
    # The kill switch is a composite verdict (dto_models.MacroEconomicDTO.killSwitch);
    # its message names no single threshold, so none is reported.
    m = re.search(r"macro data unavailable, failing closed; regime=([^)]+)\)", msg)
    if m:
        # Fail-closed trip: the DTO's VIX/Sahm were placeholders, and the gate
        # deliberately leaves them out; the regime is the fail-closed label.
        out.fields = {"regime": m.group(1).strip(), "macro_data_unavailable": True,
                      "observed_unavailable": "macro data unavailable"}
        return True
    m = re.search(
        rf"regime=([^,)]+?),\s*vix=({_NUM})(?:,?\s*sahm=({_NUM}))?(;\s*inputs measured)?\)", msg)
    if not m:
        return False
    out.fields = {"regime": m.group(1).strip(), "vix": _num(m.group(2))}
    if m.group(3) is not None:
        out.fields["sahm"] = _num(m.group(3))
    # Only the "; inputs measured" marker (risk_gate.py, 2026-11) proves the
    # numbers are real readings. Older wording, or a macro object without
    # data_unavailable, may carry substituted defaults (VIX 15.0, Sahm 0.0).
    out.fields["values_may_be_defaults"] = m.group(4) is None
    return True


def _p_stress_scenario(msg: str, out: ParsedReason) -> bool:
    if "macro data unavailable" in msg:
        # Fail-closed block: the VIX reading was a substituted default, so
        # there is no observed value to report.
        out.fields = {"metric": "vix", "observed_unavailable": "macro data unavailable"}
        return True
    m = re.search(rf"VIX=({_NUM}) > ({_NUM})", msg)
    if not m:
        return False
    out.observed, out.threshold = _num(m.group(1)), _num(m.group(2))
    out.comparator, out.unit = ">", "VIX"
    out.fields = {"metric": "vix"}
    return True


def _p_market_hours(msg: str, out: ParsedReason) -> bool:
    m = re.search(r"market closed: (\d{1,2}:\d{2}) ET is outside RTH \(([^)]*)\)", msg)
    if not m:
        return False
    out.fields = {"now_et": m.group(1), "session_et": m.group(2)}
    return True


def _p_max_order_rate(msg: str, out: ParsedReason) -> bool:
    m = re.search(rf"({_NUM}) orders in past ({_NUM}) s ≥ limit ({_NUM})", msg)
    if not m:
        return False
    out.observed, out.threshold = _num(m.group(1)), _num(m.group(3))
    out.comparator, out.unit = ">=", "orders"
    out.fields = {"metric": "orders_in_window", "window_s": _num(m.group(2))}
    return True


def _p_minimum_validation(msg: str, out: ParsedReason) -> bool:
    m = re.search(r"strategy '([^']*)' (has no validation report|is deployable=False)", msg)
    if not m:
        return False
    out.fields = {"strategy_id": m.group(1), "state": m.group(2)}
    return True


def _p_halt(msg: str, out: ParsedReason) -> bool:
    m = re.search(r"(HARD_HALT|SOFT_HALT) active", msg)
    if not m:
        return False
    out.fields = {"halt_state": m.group(1)}
    return True


_PARSERS: Dict[str, _Parser] = {
    "hmm_regime": _p_hmm_regime,
    "portfolio_heat": _p_portfolio_heat,
    "max_position_size": _p_max_position_size,
    "max_correlation": _p_max_correlation,
    "daily_loss_limit": _p_daily_loss_limit,
    "macro_kill_switch": _p_macro_kill_switch,
    "stress_scenario": _p_stress_scenario,
    "market_hours": _p_market_hours,
    "max_order_rate": _p_max_order_rate,
    "minimum_validation": _p_minimum_validation,
    "kill_switch_halt": _p_halt,
    "dynamic_circuit_breaker": _p_halt,  # historic log rows; check since archived
}

_CHECK_PREFIX = re.compile(r"^([a-z][a-z0-9_]*):\s*(.*)$", re.DOTALL)
_BARE_TOKEN = re.compile(r"^[a-z][a-z0-9_]*$")


def parse_reason(reason: Any, check: Optional[str] = None) -> ParsedReason:
    """Split one gate reason into check / observed / threshold.

    ``reason`` is a queue ``gate_reasons`` entry (``"<check>: <message>"``, or a
    bare token such as ``notional_cap_unset``). When ``check`` is given (a
    ``risk_gate_blocks.jsonl`` row carries it separately) ``reason`` is the
    message alone. Never raises.
    """
    raw = "" if reason is None else str(reason)
    text = raw.strip()
    if check:
        name, message = str(check), text
    else:
        m = _CHECK_PREFIX.match(text)
        if m:
            name, message = m.group(1), m.group(2)
        elif _BARE_TOKEN.match(text):
            name, message = text, ""
        else:
            name, message = "unrecognized", text
    out = ParsedReason(raw=raw, check=name, message=message)
    if name == "notional_cap_unset":
        # queue_builder appends this bare token in live mode with no cap set.
        out.parsed = True
        out.fields = {"detail": "live mode with no per-order notional cap configured"}
        return out
    if name == "gate_error":
        out.parsed = True
        out.fields = {"detail": "the gate raised; the intent failed closed"}
        return out
    parser = _PARSERS.get(name)
    if parser is not None:
        try:
            out.parsed = bool(parser(message, out))
        except Exception:  # a parser bug must not hide the raw reason
            out.parsed = False
        if not out.parsed:
            out.observed = out.threshold = None
            out.comparator = out.unit = None
            out.fields = {}
    return out


# ── queue digest ────────────────────────────────────────────────────────────


def _output_dir(output_dir: Optional[Any]) -> Path:
    if output_dir is not None:
        return Path(output_dir)
    from settings import settings

    return Path(settings.OUTPUT_DIR)


def _unavailable(reason: str, **extra: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {"status": STATUS_UNAVAILABLE, "reason": reason}
    out.update(extra)
    return out


def _bool_or_none(value: Any) -> Optional[bool]:
    return value if isinstance(value, bool) else None


def _digest_intent(raw: Dict[str, Any]) -> Dict[str, Any]:
    reasons_raw = raw.get("gate_reasons")
    reasons_valid = isinstance(reasons_raw, list)
    reasons = [asdict(parse_reason(r)) for r in (reasons_raw if reasons_valid else [])]
    return {
        "symbol": str(raw.get("symbol") or "").upper() or None,
        "side": (str(raw["side"]) if raw.get("side") is not None else None),
        "action": (str(raw["action"]) if raw.get("action") is not None else None),
        "target_notional": _safe_float(raw.get("target_notional")),
        "qty": _safe_float(raw.get("qty")),
        "gate_allowed": _bool_or_none(raw.get("gate_allowed")),
        "allow_place": _bool_or_none(raw.get("allow_place")),
        "gate_reasons_valid": reasons_valid,
        "reasons": reasons,
    }


def digest_queue(queue_path: Path, *, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Digest one queue file. Never raises; an unusable file is ``unavailable``."""
    now = now or datetime.now(timezone.utc)
    path = Path(queue_path)
    if not path.exists():
        return _unavailable(f"queue file not found: {path}", queue_path=str(path))
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return _unavailable(f"queue file unreadable or not valid JSON: {path} ({exc})",
                            queue_path=str(path))
    if not isinstance(payload, dict):
        return _unavailable(f"queue file is not a JSON object: {path}", queue_path=str(path))
    intents_raw = payload.get("intents")
    if not isinstance(intents_raw, list):
        return _unavailable(f"queue file has no 'intents' list: {path}", queue_path=str(path))

    intents: List[Dict[str, Any]] = []
    n_malformed = 0
    for item in intents_raw:
        if not isinstance(item, dict):
            n_malformed += 1
            continue
        intents.append(_digest_intent(item))

    blocked = [i for i in intents if i["gate_allowed"] is False]
    by_check: Counter = Counter()
    unparsed_by_check: Counter = Counter()
    for intent in blocked:
        # Count each check once per intent, even if a reason repeats.
        for name in {r["check"] for r in intent["reasons"]}:
            by_check[name] += 1
        for r in intent["reasons"]:
            if not r["parsed"]:
                unparsed_by_check[r["check"]] += 1

    generated_at = payload.get("generated_at")
    age_minutes: Optional[float] = None
    if isinstance(generated_at, str):
        try:
            gen = datetime.fromisoformat(generated_at.replace("Z", "+00:00"))
            if gen.tzinfo is None:
                gen = gen.replace(tzinfo=timezone.utc)
            age_minutes = round((now - gen).total_seconds() / 60.0, 1)
        except ValueError:
            age_minutes = None

    summary = {
        "n_intents": len(intents),
        "n_malformed_intents": n_malformed,
        "n_gate_allowed": sum(1 for i in intents if i["gate_allowed"] is True),
        "n_gate_blocked": len(blocked),
        "n_gate_unknown": sum(1 for i in intents if i["gate_allowed"] is None),
        "n_allow_place": sum(1 for i in intents if i["allow_place"] is True),
        # Passed the gate but still not placeable (e.g. mode=review, or the
        # kill switch / notional cap): the reason is the queue mode, not a check.
        "n_gate_passed_not_placeable": sum(
            1 for i in intents if i["gate_allowed"] is True and i["allow_place"] is not True
        ),
        "n_blocked_without_reason": sum(1 for i in blocked if not i["reasons"]),
        "blocked_by_check": dict(sorted(by_check.items(), key=lambda kv: (-kv[1], kv[0]))),
        "unparsed_reasons_by_check": dict(sorted(unparsed_by_check.items())),
    }
    return {
        "status": STATUS_OK,
        "reason": None,
        "queue_path": str(path),
        "generated_at": generated_at if isinstance(generated_at, str) else None,
        "queue_age_minutes": age_minutes,
        "mode": payload.get("mode") if isinstance(payload.get("mode"), str) else None,
        "kill_switch_active": _bool_or_none(payload.get("kill_switch_active")),
        "max_notional_per_order": _safe_float(payload.get("max_notional_per_order")),
        "deferred_account_checks": (
            [str(c) for c in payload["deferred_account_checks"]]
            if isinstance(payload.get("deferred_account_checks"), list) else None
        ),
        "account_checks_owner": (
            payload["account_checks_owner"]
            if isinstance(payload.get("account_checks_owner"), str) else None
        ),
        "note": FIRST_FAILURE_NOTE,
        "summary": summary,
        "intents": intents,
    }


# ── block-log history ───────────────────────────────────────────────────────


def _parse_ts(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo is not None else ts.replace(tzinfo=timezone.utc)


def _iter_lines(path: Path) -> Iterable[str]:
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            yield line


def digest_history(log_path: Path, *, days: int = 7,
                   now: Optional[datetime] = None) -> Dict[str, Any]:
    """Block counts per check per ET day over the last ``days`` days.

    Streams the file line by line (it can hold tens of thousands of rows).
    Corrupt lines and rows without a usable timestamp are counted, not dropped
    silently. Never raises.
    """
    now = now or datetime.now(timezone.utc)
    path = Path(log_path)
    if days < 1:
        return _unavailable(f"--days must be >= 1 (got {days})", log_path=str(path))
    if not path.exists():
        return _unavailable(f"block log not found: {path}", log_path=str(path))
    cutoff = now - timedelta(days=days)

    per_day: Dict[str, Counter] = defaultdict(Counter)
    totals: Counter = Counter()
    n_lines = n_corrupt = n_bad_ts = n_in_window = n_blank = 0
    n_before_window = n_future = 0
    try:
        for line in _iter_lines(path):
            if not line.strip():
                n_blank += 1
                continue
            n_lines += 1
            try:
                row = json.loads(line)
            except ValueError:
                n_corrupt += 1
                continue
            if not isinstance(row, dict):
                n_corrupt += 1
                continue
            ts = _parse_ts(row.get("ts"))
            if ts is None:
                n_bad_ts += 1
                continue
            if ts < cutoff:
                n_before_window += 1
                continue
            if ts > now + timedelta(minutes=5):
                # Future-dated (clock skew or a bad writer): counted, not binned.
                n_future += 1
                continue
            n_in_window += 1
            check = str(row.get("check") or "") or parse_reason(row.get("reason")).check
            day = ts.astimezone(_ET).date().isoformat()
            per_day[day][check] += 1
            totals[check] += 1
    except OSError as exc:
        return _unavailable(f"block log unreadable: {path} ({exc})", log_path=str(path))

    return {
        "status": STATUS_OK,
        "reason": None,
        "log_path": str(path),
        "days": days,
        "day_tz": _DAY_TZ,
        "window_start": cutoff.isoformat(),
        "window_end": now.isoformat(),
        "note": HISTORY_SCOPE_NOTE,
        "n_lines": n_lines,
        "n_in_window": n_in_window,
        "n_corrupt_lines": n_corrupt,
        "n_bad_timestamp": n_bad_ts,
        "n_before_window": n_before_window,
        "n_future_dated": n_future,
        "totals_by_check": dict(sorted(totals.items(), key=lambda kv: (-kv[1], kv[0]))),
        "by_day": {day: dict(sorted(c.items())) for day, c in sorted(per_day.items())},
    }


# ── rendering / CLI ─────────────────────────────────────────────────────────


def _fmt(value: Optional[float], unit: Optional[str]) -> str:
    if value is None:
        return "n/a"
    if unit == "$":
        return f"${value:,.2f}"
    if unit == "%":
        return f"{value:g}%"
    if unit == "probability":
        return f"{value:.3f}"
    return f"{value:g}"


def _render_reason(r: Dict[str, Any]) -> str:
    if not r["parsed"]:
        return f"{r['check']}: (unparsed) {r['message'] or r['raw']}"
    if r["observed"] is not None and r["threshold"] is not None:
        return (f"{r['check']}: observed {_fmt(r['observed'], r['unit'])} "
                f"{r['comparator']} threshold {_fmt(r['threshold'], r['unit'])}")
    extras = ", ".join(f"{k}={v}" for k, v in r["fields"].items())
    return f"{r['check']}: {extras}" if extras else r["check"]


def render_queue_text(d: Dict[str, Any]) -> str:
    if d.get("status") != STATUS_OK:
        return f"GATE DIGEST UNAVAILABLE: {d.get('reason')}"
    s = d["summary"]
    lines = [
        f"Execution queue: {d['queue_path']}",
        f"  generated_at={d['generated_at'] or 'n/a'}  age_min={d['queue_age_minutes']}"
        f"  mode={d['mode'] or 'n/a'}  kill_switch_active={d['kill_switch_active']}",
        f"  intents={s['n_intents']}  gate_allowed={s['n_gate_allowed']}"
        f"  gate_blocked={s['n_gate_blocked']}  gate_unknown={s['n_gate_unknown']}"
        f"  allow_place={s['n_allow_place']}  malformed={s['n_malformed_intents']}",
    ]
    deferred = d.get("deferred_account_checks")
    if deferred:
        owner = d.get("account_checks_owner") or "owner not recorded"
        lines.append(f"  account checks not yet run (deferred to {owner}): "
                     + ", ".join(deferred)
                     + " -- gate_allowed=True does not mean these passed")
    elif deferred is None:
        lines.append("  deferred_account_checks not recorded in this queue: which checks ran is unknown")
    if s["n_gate_passed_not_placeable"]:
        lines.append(f"  {s['n_gate_passed_not_placeable']} passed the gate but are not placeable "
                     f"(queue mode={d['mode'] or 'n/a'})")
    lines.append("")
    for i in d["intents"]:
        notional = _fmt(i["target_notional"], "$")
        lines.append(f"- {i['symbol'] or '?'} {i['side'] or '?'} notional={notional} "
                     f"gate_allowed={i['gate_allowed']} allow_place={i['allow_place']}")
        if not i["gate_reasons_valid"]:
            lines.append("    gate_reasons missing or not a list")
        for r in i["reasons"]:
            lines.append(f"    {_render_reason(r)}")
    lines.append("")
    if s["blocked_by_check"]:
        lines.append("Blocked intents by check:")
        for name, n in s["blocked_by_check"].items():
            lines.append(f"  {name}: {n}")
    else:
        lines.append("Blocked intents by check: none")
    if s["n_blocked_without_reason"]:
        lines.append(f"  {s['n_blocked_without_reason']} blocked intent(s) carry no reason")
    lines.append(f"Note: {d['note']}")
    return "\n".join(lines)


def render_history_text(d: Dict[str, Any]) -> str:
    if d.get("status") != STATUS_OK:
        return f"GATE HISTORY UNAVAILABLE: {d.get('reason')}"
    lines = [
        f"Risk-gate blocks: {d['log_path']} (last {d['days']} day(s), days in {d['day_tz']})",
        f"  rows in window={d['n_in_window']}  corrupt lines={d['n_corrupt_lines']}"
        f"  bad timestamps={d['n_bad_timestamp']}  before window={d['n_before_window']}"
        f"  future-dated={d['n_future_dated']}",
    ]
    if not d["by_day"]:
        lines.append("  no blocks in the window")
    for day, checks in d["by_day"].items():
        lines.append(f"  {day}: " + ", ".join(f"{k}={v}" for k, v in
                                              sorted(checks.items(), key=lambda kv: -kv[1])))
    if d["totals_by_check"]:
        lines.append("Totals: " + ", ".join(f"{k}={v}" for k, v in d["totals_by_check"].items()))
    lines.append(f"Note: {d['note']}")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m execution.gate_digest",
        description="Digest the execution queue's risk-gate verdicts (read-only).",
    )
    ap.add_argument("--json", action="store_true", help="print machine-readable JSON")
    ap.add_argument("--queue", help=f"queue path (default: $OUTPUT_DIR/{QUEUE_FILENAME})")
    ap.add_argument("--output-dir", help="override $OUTPUT_DIR")
    ap.add_argument("--history", action="store_true",
                    help=f"count blocks per check per day from $OUTPUT_DIR/{BLOCK_LOG_FILENAME}")
    ap.add_argument("--days", type=int, default=7, help="history window in days (default 7)")
    args = ap.parse_args(argv)

    try:
        out_dir = _output_dir(args.output_dir)
        if args.history:
            result = digest_history(out_dir / BLOCK_LOG_FILENAME, days=args.days)
            text = render_history_text
        else:
            queue_path = Path(args.queue) if args.queue else out_dir / QUEUE_FILENAME
            result = digest_queue(queue_path)
            text = render_queue_text
    except Exception as exc:  # fail closed: an honest "unavailable", never a traceback
        result, text = _unavailable(f"gate digest failed: {exc}"), render_queue_text

    if args.json:
        print(json.dumps(result, indent=2, default=str))
    else:
        print(text(result))
    return EXIT_OK if result.get("status") == STATUS_OK else EXIT_UNAVAILABLE


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
