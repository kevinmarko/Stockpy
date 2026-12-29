"""
scripts/lab_sleeve_build.py
===========================
The paper lab's nightly sleeve builder (phase 2, PR 1 of plan
``.claude/lab_sleeves_c1_implementation_plan.md``). It runs as a stage of the
nightly ``scripts/lab_scheduler.py`` pass (operator answer 7, 2026-11-27) and
as this CLI. **It places no order and touches no paper account's cash.**

Each pass, in order:

1. **Eligibility** (``execution/lab_eligibility.py``): each live group whose
   frozen backtest read exists and whose start is due is decided once, write-once,
   on the gate only (operator answer 1).
2. **Targets**, for every trading sleeve, on signal nights: the backtest's own
   schedule builder (``validation/lab_books.py``, ``lab_price_books.py``,
   ``lab_quality.py``, through ``scripts/lab_backtest.py``'s universe functions)
   run on FMP bars from the study's registered data start to the last finished
   session, with the next NYSE session appended to the calendar **with no
   prices**, so the last bar's month or week counts as complete and its fill day
   is known. The target book for that fill day is written once to
   ``OUTPUT_DIR/lab_sleeves/targets/<group>/<arm>/<signal_day>.json``. Earlier
   targets are re-derived in the same run; a difference is logged to
   ``targets/drift.jsonl`` and pushed, never rewritten.
3. **Universe snapshots**: each signal day's point-in-time universe
   (``select_universe`` on FMP as-traded bars, operator answer 2), write-once to
   ``OUTPUT_DIR/lab_sleeves/universe/lab_universe_<signal_day>.json`` in
   ``scripts/build_lab_universe.py``'s snapshot format. The 2026-12-31 one is
   copied into ``docs/experiments/`` by an agent docs PR.
4. **Replay twin and marks**, nightly once a sleeve has started:
   ``lab_books.simulate_book`` over the sleeve's own frozen targets (net of
   ``TieredCostModel`` costs, adjusted closes) gives the replay's daily net
   return; the sleeve's lab-ledger positions valued at the session's as-traded
   close give its live NAV. Both are written once per (sleeve, session) to the
   lab database (``execution/lab_sleeve_store.py``). A mark is taken only before
   the next session opens, so the positions are the session's closing book.
5. **Safety stops** (C1 PR 2, ``execution/lab_safety_stops.py``): for every
   started sleeve, the three stops on the last finished session, one
   ``lab_stop_evaluations`` row each, and one ``lab_sleeve_pauses`` row plus one
   high-priority push when a stop trips (hold positions, stop orders, keep
   marking; never a verdict). A session with no mark is "not current", so the
   sleeve does not trade until a pass marks it.

Inputs are the scheduler's write-once snapshots, ``lab_studies/lab_candidates.txt``
and ``lab_studies/lab_exclusions.txt``, so the sleeves' universe is the reads'.
Bars come from the FMP bar store only (``data/eod_bar_store.py`` through
``scripts/lab_backtest.py::load_bars``, PR 2b): one admitted job tops the store up,
then an offline read. An incomplete manifest builds nothing ("no targets built;
retried next pass"), and every target and universe record carries the store's
``manifest_sha`` and ``epoch_sha``, so a later drift push can be traced to a
re-adjustment. The snapshots under ``LOCAL_DATA_ROOT/lab_caches/scheduler`` share
the reads' names. L7's dated events cache is pruned to the newest few, never the one
L7's coverage record names (a pending ``--freeze`` reads it; it also gets a ``.keep``
mark, so a run on another ``OUTPUT_DIR`` keeps it too), and not at all with
``--run --output-dir`` and no ``--cache-dir``, though the mark is still written
(never on a dry run). Every scheduler pass but a dry run writes marks (at the coverage
freeze, at pass start and before pruning); this builder alone (``--run``) marks L7 only
when it reaches L7's rows. Nothing here fetches anything until a sleeve trades,
except L7's pre-report EPS estimates (FMP ``/earnings`` for every candidate),
snapshotted on every pass from merge (operator decision 4(d), 2026-11-30). Those
rows are not downloaded again every night: ``l7_events_store.json`` keeps each name's
last rows, and only a name with a report ahead, just past or awaiting its actual, an
unknown next date, or past its per-name age cap is fetched
(``validation/lab_events.py::l7_refetch_reason``; study file note of 2026-12-03). No
L7 or L8 target is built on a night when a member's vendor fetch failed.

``--rehearse YYYY-MM-DD`` builds every C1 arm's target for that signal day into a
scratch folder (default ``LOCAL_DATA_ROOT/lab_caches/rehearsal/<date>``),
ignoring eligibility, and writes nothing under ``OUTPUT_DIR/lab_sleeves``. Its
bars go to its own cache (default ``LOCAL_DATA_ROOT/lab_caches/rehearsal_cache``),
never the scheduler's, and it refuses a signal day that is not a finished ET
session (lr030, ``docs/known_issues/lab_live_review_fixes_2026_11.md``).

Usage::

    python scripts/lab_sleeve_build.py --status
    python scripts/lab_sleeve_build.py --run [--dry-run]
    python scripts/lab_sleeve_build.py --rehearse 2026-11-30 [--out DIR] [--skip-l3] [--with-l7-l8]
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

import sqlite3
from zoneinfo import ZoneInfo

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from execution import lab_eligibility as le  # noqa: E402
from execution import lab_files  # noqa: E402
from scripts import lab_backtest as bt  # noqa: E402
from scripts import lab_guards  # noqa: E402

logger = logging.getLogger("lab_sleeve_build")

_ET = ZoneInfo("America/New_York")

#: The dated ``l7_events_<pinned>.pkl`` caches pile up one per night (batch review 17 br006).
#: Fixed housekeeping constants, shared with every group's dated caches (``lab_files.prune_dated_caches``).
L7_EVENT_CACHE_KEEP = lab_files.DATED_CACHE_KEEP
L7_EVENT_CACHE_MAX_AGE_DAYS = lab_files.DATED_CACHE_MAX_AGE_DAYS


def prune_l7_event_caches(cache_dir: Path, current_end: str, *, protect: Iterable[str] = ()) -> List[str]:
    """``lab_files.prune_dated_caches`` for ``l7_events_<date>.pkl``. ``protect`` = dates still
    needed, such as the end L7's coverage record names. Returns the names removed."""
    return lab_files.prune_dated_caches(cache_dir, "l7_events", current_end, protect=protect,
                                        keep=L7_EVENT_CACHE_KEEP, max_age_days=L7_EVENT_CACHE_MAX_AGE_DAYS)


#: The L7 rows reuse store (batch review 17 br006 follow-up, 2026-12-03): one undated JSON file beside the
#: dated pickles, so :func:`prune_l7_event_caches` (exact ``l7_events_<date>.pkl`` pattern) never touches it.
L7_STORE_NAME = "l7_events_store.json"
L7_STORE_KIND = "fmp_earnings_rows_store"
L7_STORE_VERSION = 1
#: An entry this many days older than the pinned session is dropped when the store is written: a name still
#: requested is refetched by its 7-13 day age cap long before, so only names that left the candidates go.
L7_STORE_MAX_AGE_DAYS = 60


def read_l7_store(path: Path) -> Dict[str, Dict[str, Any]]:
    """``{SYMBOL: {"fetched_on": "YYYY-MM-DD", "rows": [...]}}`` from the reuse store, or ``{}`` when
    it is missing, unreadable or of another kind or version. It is a cache, never a record: a bad
    file only means a full fetch, and never raises."""
    try:
        path = Path(path)
        if not path.exists():
            return {}
        payload = lab_files.read_json(path)
        if (not isinstance(payload, dict) or payload.get("kind") != L7_STORE_KIND
                or payload.get("version") != L7_STORE_VERSION or not isinstance(payload.get("items"), dict)):
            logger.warning("L7 rows store %s is not a version-%s %s file; fetching in full", path, L7_STORE_VERSION,
                           L7_STORE_KIND)
            return {}
        return {str(k): v for k, v in payload["items"].items()
                if isinstance(v, dict) and isinstance(v.get("fetched_on"), str) and isinstance(v.get("rows"), list)
                and all(isinstance(r, dict) for r in v["rows"])}
    except Exception as exc:  # noqa: BLE001 -- a cache problem is a full fetch
        logger.warning("L7 rows store %s unreadable (%s); fetching in full", path, exc)
        return {}


def write_l7_store(path: Path, items: Mapping[str, Mapping[str, Any]]) -> bool:
    """Write the reuse store atomically. False (logged, nothing raised) when it cannot be written:
    the next pass then simply fetches more."""
    try:
        text = lab_files.to_json({"kind": L7_STORE_KIND, "version": L7_STORE_VERSION, "items": dict(items)})
        lab_files.replace_atomic(Path(path), text + "\n")
        return True
    except Exception as exc:  # noqa: BLE001 -- never stops the pass
        logger.warning("L7 rows store %s not written (%s)", path, exc)
        return False


#: NYSE's regular open, a fixed exchange constant (not a tunable): a mark is
#: taken only before the next session opens, so the lab's positions (it trades
#: only in regular hours) are still the closing book of the marked session.
REGULAR_OPEN_ET = time(9, 30)

BUILDER_VERSION = 1
SLEEVES_DIRNAME = le.SLEEVES_DIRNAME
TARGETS_DIRNAME = "targets"
UNIVERSE_DIRNAME = "universe"
DRIFT_FILE = "drift.jsonl"
CALENDAR_SYMBOL = bt.CALENDAR_SYMBOL

#: Schedule families: (the study whose data start and bars cache it shares, the
#: scheduler's bars-cache family name).
FAMILIES: Dict[str, Tuple[str, str]] = {
    "price": ("l5", "from2005"),
    "l1": ("l1", "from2005"),
    "l3": ("l3", "from2009"),
    "l7": ("l7", "from2004"),
    "l8": ("l8", "from2009"),
}


@dataclass(frozen=True)
class ArmSpec:
    family: str
    key: str          # the schedule key in the family's result
    cadence: str      # monthly | weekly | quarterly | event (L7: any session its book changes)


#: Every arm C1 can trade. L1's random control is the price family's monthly
#: random book (the same draw, on the same point-in-time universe of each day).
ARMS: Dict[str, ArmSpec] = {
    "lab/l1_momentum/raw": ArmSpec("l1", "raw", "monthly"),
    "lab/l1_momentum/managed": ArmSpec("l1", "managed", "monthly"),
    "lab/l3_quality/multifactor": ArmSpec("l3", "multifactor", "quarterly"),
    "lab/l3_quality/quality": ArmSpec("l3", "quality", "quarterly"),
    "lab/l5_short_term_reversal/losers": ArmSpec("price", "losers", "weekly"),
    "lab/l6_low_volatility/low_vol": ArmSpec("price", "low_vol", "monthly"),
    "lab/control/equal_weight": ArmSpec("price", "equal_weight", "monthly"),
    "lab/control/random": ArmSpec("price", "random", "monthly"),
    "lab/l7_earnings_drift/all_reporters": ArmSpec("l7", "all_reporters", "event"),
    "lab/l7_earnings_drift/top_surprise": ArmSpec("l7", "top_surprise", "event"),
    "lab/l8_value/cheap": ArmSpec("l8", "cheap", "quarterly"),
}
#: The event cadence (``execution/lab_sleeves.py::EVENT_CADENCE``).
EVENT_CADENCE = "event"
#: Pre-event EPS estimates the paper leg of L7 reads (l7_earnings_drift.md,
#: "Honest data gaps": the paper leg uses the live estimate known before each
#: report), one file per symbol under OUTPUT_DIR/lab_sleeves/.
ESTIMATES_DIRNAME = "l7_estimates"

#: L1's managed arm: its target waits for the signal day's own VIX print when the crash filter can bind.
MANAGED_SLEEVE_ID = "lab/l1_momentum/managed"

# --- L4 (ETF trend vs 60/40; operator OK 2026-11-30), appended so the entries
# above stay untouched. Its family trades its own ten ETFs
# (validation/lab_etf_trend.py), from bars in the scheduler's l4 ETF cache.
FAMILIES["l4"] = ("l4", "l4_etf")
ARMS["lab/l4_etf_trend/sixty_forty"] = ArmSpec("l4", "sixty_forty", "monthly")
ARMS["lab/l4_etf_trend/trend"] = ArmSpec("l4", "trend", "monthly")
# --- end L4

# --- L2 (ML ranker; operator OK 2026-11-30), appended so the entries above stay
# untouched. Its family refits the walk-forward models from the from2009 bars
# (validation/lab_ml_ranker.py), the same function the read runs.
FAMILIES["l2"] = ("l2", "from2009")
ARMS["lab/l2_ml_ranker/blend"] = ArmSpec("l2", "blend", "monthly")
ARMS["lab/l2_ml_ranker/gbm"] = ArmSpec("l2", "gbm", "monthly")
# --- end L2

# --- L17 (losers kept until they recover; registered 2026-12-23). In the price family, so on the bars
# and universe its backtest and its control (L5's losers) use. Its book depends on its own past, so the
# family's bars must start where the read's do (2005-01-01).
ARMS["lab/l17_low_turnover_reversal/patient_losers"] = ArmSpec("price", "patient_losers", "weekly")
# --- end L17

Schedule = Dict[pd.Timestamp, Dict[str, float]]


class FetchIncomplete(RuntimeError):
    """A member's vendor fetch failed (``None``), as distinct from the vendor's
    real empty answer. No target is built from a partial fetch (operator
    decision 4(a), 2026-11-30; review lr007/lr023): the family is retried on
    the next pass."""
#: L3's extra inputs for the names ever in its universe: (EDGAR facts, fundamentals rows, sector map).
L3Loader = Callable[[Sequence[str]], Tuple[Dict[str, pd.DataFrame], Dict[str, pd.DataFrame], Dict[str, str]]]
#: L7's FMP /earnings rows for the names ever in its universe (pre-event estimates applied for paper).
L7Loader = Callable[[Sequence[str]], Dict[str, Optional[List[Dict[str, Any]]]]]
#: L8's inputs: (trimmed EDGAR facts, sector map).
L8Loader = Callable[[Sequence[str]], Tuple[Dict[str, Any], Dict[str, str]]]


# ---------------------------------------------------------------------------
# The schedules: the backtest's own builders (pure; no network, no files)
# ---------------------------------------------------------------------------

def family_schedules(family: str, data: Dict[str, Any], exclusions: Iterable[str], exclusions_sha: Optional[str],
                     cost_model: Any, *, extra_sessions: Sequence[Any] = (), vix: Optional[pd.Series] = None,
                     l3_loader: Optional[L3Loader] = None, l7_loader: Optional[L7Loader] = None,
                     l8_loader: Optional[L8Loader] = None, l2_loader: Optional[L3Loader] = None,
                     l2_params: Any = None) -> Dict[str, Any]:
    """One family's schedules (fill day -> target weights), its calendar, its
    universe and each signal day's ``UniverseResult``, built by the same
    functions ``scripts/lab_backtest.py`` uses for the frozen reads."""
    from validation import lab_books, lab_patient_reversal, lab_price_books, lab_quality

    results: Dict[pd.Timestamp, Any] = {}
    extras: Dict[str, Any] = {}
    if family == "l1":
        u = bt.l1_universe(data, exclusions, exclusions_sha, extra_sessions=extra_sessions, results_out=results)
        cal = u["calendar"]
        raw = data["raw_close"]
        built = lab_books.build_l1_books(
            data["adj_close"].reindex(cal), u["universe"], raw[CALENDAR_SYMBOL].reindex(cal), vix, cost_model,
            sleeve_cash=bt.SLEEVE_CASH, trade_prices=raw.reindex(cal))
        schedules = {"raw": built["schedules"]["raw"], "managed": built["schedules"]["managed"]}
        extras["exposure_log"] = built["exposure_log"]
        # The crash filter's inputs, for the same-day VIX check (lr019).
        extras["spy_close"] = raw[CALENDAR_SYMBOL].reindex(cal)
        extras["vix"] = vix
    elif family == "price":
        u = bt.price_universe(data, exclusions, exclusions_sha, extra_sessions=extra_sessions, results_out=results)
        cal = u["calendar"]
        closes = data["adj_close"].reindex(cal)
        l17 = lab_patient_reversal.l17_schedules(closes, u["universe"])
        schedules = {
            **{arm: l17[arm] for arm in lab_patient_reversal.ARMS},  # L5's losers and L17's patient_losers
            "low_vol": lab_price_books.l6_schedules(closes, u["universe"])["low_vol"],
            "equal_weight": lab_price_books.equal_weight_schedule(cal, u["universe"]),
            "random": lab_price_books.random_schedule(cal, u["universe"]),
        }
    elif family == "l3":
        if l3_loader is None:
            raise ValueError("the l3 family needs its EDGAR facts, fundamentals and sectors (l3_loader)")
        u = bt.l3_universe(data, exclusions, exclusions_sha, extra_sessions=extra_sessions, results_out=results)
        cal = u["calendar"]
        facts, fundamentals, sector_of = l3_loader(u["members"])
        built = lab_quality.build_l3_books(
            data["adj_close"].reindex(cal), data["raw_close"].reindex(cal), u["universe"], facts, fundamentals,
            sector_of, cost_model, sleeve_cash=bt.SLEEVE_CASH, min_start=pd.Timestamp(bt.L3_STUDY_START),
            coverage_only=True)
        schedules = {"quality": built["schedules"]["quality"], "multifactor": built["schedules"]["multifactor"]}
    elif family == "l7":
        from validation import lab_events

        if l7_loader is None:
            raise ValueError("the l7 family needs its earnings rows (l7_loader)")
        u = bt.price_universe(data, exclusions, exclusions_sha, extra_sessions=extra_sessions, results_out=results)
        cal = u["calendar"]
        inp = bt.l7_event_inputs(data, u, l7_loader(u["members"]))
        built = lab_events.l7_schedules(inp["event_set"].usable, data["raw_close"].reindex(cal),
                                        data["adj_close"].reindex(cal), u["universe"])
        schedules = dict(built["schedules"])
        extras["events_by_year"] = built["events_by_year"]
    elif family == "l8":
        from validation import lab_value

        if l8_loader is None:
            raise ValueError("the l8 family needs its EDGAR facts and sectors (l8_loader)")
        u = bt.l8_universe(data, exclusions, exclusions_sha, extra_sessions=extra_sessions, results_out=results)
        cal = u["calendar"]
        facts, sector_of = l8_loader(u["members"])
        built = lab_value.l8_schedules(data["raw_close"].reindex(cal), data["adj_close"].reindex(cal),
                                       u["universe"], facts, sector_of)
        schedules = {"cheap": built["schedules"]["cheap"]}
        extras["selection_log"] = built["log"]
    elif family == "l4":
        from validation import lab_etf_trend

        # L4 has no stock universe: the study file's ten ETFs, SPY's calendar.
        cal = bt.lab_calendar(data, extra_sessions)
        sch = lab_etf_trend.l4_schedules(data["adj_close"].reindex(index=cal, columns=list(lab_etf_trend.L4_ETFS)))
        schedules = {"trend": sch["trend"], "sixty_forty": sch["sixty_forty"]}
        u = {"universe": {}, "diagnostics": []}
        extras["rebalance_log"] = sch["log"]
    elif family == "l2":
        from validation import lab_ml_ranker

        if l2_loader is None:
            raise ValueError("the l2 family needs its EDGAR ratio frames, fundamentals and sectors (l2_loader)")
        u = bt.l2_universe(data, exclusions, exclusions_sha, extra_sessions=extra_sessions, results_out=results)
        cal = u["calendar"]
        frames, fundamentals, sector_of = l2_loader(u["members"])
        # Fail closed (l2_ml_ranker.md item 12): a partial fetch or a failed fit
        # raises, so no target is built from it; the pass retries.
        problems = bt.l2_input_problems(u, data, frames, fundamentals, sector_of)
        if problems:
            raise lab_ml_ranker.L2DataError("; ".join(problems))
        built = lab_ml_ranker.build_l2_books(
            data["adj_close"].reindex(cal), data["raw_close"].reindex(cal), u["universe"], fundamentals,
            {k: v for k, v in frames.items() if v is not None}, sector_of, cost_model,
            sleeve_cash=bt.SLEEVE_CASH, params=l2_params or lab_ml_ranker.L2Params(), schedules_only=True)
        schedules = {"blend": built["schedules"]["blend"], "gbm": built["schedules"]["gbm"]}
        extras["l2_fits"] = built["fits"]
        extras["l2_model_strings"] = built["model_strings"]
    else:
        raise ValueError(f"unknown family {family!r}")
    return {"family": family, "calendar": cal, "universe": u["universe"], "diagnostics": u["diagnostics"],
            "results": results, "schedules": schedules, "extras": extras}


def signal_day_of(calendar: pd.DatetimeIndex, fill_day: pd.Timestamp) -> pd.Timestamp:
    """The session before ``fill_day`` (``exec_lag`` = 1)."""
    i = calendar.get_loc(pd.Timestamp(fill_day))
    if i == 0:
        raise ValueError("a fill day needs a session before it")
    return pd.Timestamp(calendar[i - 1])


#: lr020: the share of a signal day's universe and held names that may lack a bar on the
#: pinned session (a halt or a delisting) before the pass holds the family's targets and retries.
#: Above it the vendor's day is incomplete, and a name with no last bar would be ranked on a stale
#: close. A fixed builder constant (lab_README dated note of 2026-11-30), not a setting.
STALE_LAST_BAR_MAX_FRAC: float = 0.02


def stale_last_bars(data: Mapping[str, Any], names: Iterable[str], end: date) -> List[str]:
    """The names with no finite adjusted AND as-traded close on ``end``, sorted."""
    day = pd.Timestamp(end)
    out = []
    for n in sorted({str(x) for x in names}):
        ok = True
        for col in ("adj_close", "raw_close"):
            frame = data.get(col)
            if not isinstance(frame, pd.DataFrame) or n not in frame.columns or day not in frame.index:
                ok = False
                break
            v = frame.at[day, n]
            try:
                ok = math.isfinite(float(v))
            except (TypeError, ValueError):
                ok = False
            if not ok:
                break
        if not ok:
            out.append(n)
    return out


def universe_date_for(universe: Mapping[pd.Timestamp, Sequence[str]], signal_day: pd.Timestamp) -> Optional[pd.Timestamp]:
    """The universe a signal day ranks on: its own (monthly, quarterly) or the
    latest one before it (L5's weeks, ``lab_price_books.universe_asof``)."""
    dates = [pd.Timestamp(d) for d in universe if pd.Timestamp(d) <= pd.Timestamp(signal_day)]
    return max(dates) if dates else None


def _clean_weights(weights: Mapping[str, float]) -> Dict[str, float]:
    out = {}
    for s, w in sorted(weights.items()):
        w = float(w)
        if not math.isfinite(w):
            raise ValueError(f"non-finite target weight for {s}")
        out[str(s)] = w
    return out


def target_record(sleeve_id: str, signal_day: pd.Timestamp, fill_day: pd.Timestamp,
                  weights: Mapping[str, float], fam: Mapping[str, Any], *, data_end: str,
                  universe_sha: Optional[str]) -> Dict[str, Any]:
    group, arm = sleeve_id.split("/")[1], sleeve_id.split("/")[2]
    w = _clean_weights(weights)
    rec: Dict[str, Any] = {
        "sleeve_id": sleeve_id, "group": group, "arm": arm,
        "signal_day": signal_day.date().isoformat(), "fill_day": fill_day.date().isoformat(),
        "weights": w, "n_names": len(w), "invested": float(sum(w.values())),
        "cadence": ARMS[sleeve_id].cadence, "family": fam["family"],
        "bars_end": data_end, "builder_version": BUILDER_VERSION,
        "rule": "the backtest's own schedule builder (lab_README evidence source (d): one code path)",
        # PR 2b: the bar store state the target was built on.
        "manifest_sha": fam.get("manifest_sha"), "epoch_sha": fam.get("epoch_sha"),
    }
    ud = universe_date_for(fam["universe"], signal_day)
    rec["universe_date"] = ud.date().isoformat() if ud is not None else None
    rec["universe_symbols_sha256"] = universe_sha
    if sleeve_id == MANAGED_SLEEVE_ID:
        row = next((e for e in fam["extras"].get("exposure_log", [])
                    if e.get("signal_day") == rec["signal_day"]), None)
        rec["exposure_log"] = row
    return rec


def _paper_start() -> Optional[date]:
    from execution import paper_lab_ledger

    return paper_lab_ledger.start_date()


def estimates_path(output_dir: Path, symbol: str) -> Path:
    return sleeves_dir(output_dir) / ESTIMATES_DIRNAME / f"{symbol}.json"


def record_pre_event_estimates(output_dir: Path, rows_by_symbol: Mapping[str, Optional[Sequence[Mapping[str, Any]]]],
                               pinned_end: date, *, now_utc: datetime) -> int:
    """Snapshot each not-yet-reported event's EPS estimate into the symbol's
    estimates file. An event's entry may be updated on later nights while its
    report is still ahead, and is never touched once its date has come, so what
    the paper leg reads is the estimate as it stood before the report.

    "Still ahead" (review lr004/lr028, the L7 note's dated amendment of
    2026-11-30, later) means all three: ``event_date`` is after ``pinned_end``
    (the last finished session) AND after the pass's own ET calendar date (a
    pass during or after the report day never writes, whatever ``pinned_end``
    lags), AND FMP's row has no EPS actual yet (a row that already carries the
    actual is post-report data). Returns the number of entries written. A null
    estimate is never stored."""
    today_et = now_utc.astimezone(_ET).date()
    n = 0
    for sym, rows in sorted(rows_by_symbol.items()):
        if not rows:
            continue
        path = estimates_path(output_dir, sym)
        try:
            book = lab_files.read_json(path) if path.exists() else {}
        except Exception as exc:  # noqa: BLE001 -- an unreadable file is never overwritten
            logger.warning("lab sleeves: %s unreadable (%s); not updated", path, exc)
            continue
        changed = False
        for r in rows:
            d = str(r.get("event_date") or "")[:10]
            est = r.get("eps_estimated")
            try:
                ok_date = date.fromisoformat(d) > max(pinned_end, today_et)
            except ValueError:
                continue
            if not ok_date or est is None or r.get("eps_actual") is not None:
                continue
            try:
                v = float(est)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(v):
                continue
            prev = book.get(d)
            if prev is None or prev.get("eps_estimated") != v:
                book[d] = {"eps_estimated": v, "seen_on": pinned_end.isoformat(),
                           "seen_on_et": today_et.isoformat(), "at": now_utc.isoformat()}
                changed = True
                n += 1
        if changed:
            lab_files.replace_atomic(path, lab_files.to_json(book) + "\n")
    return n


def apply_pre_event_estimates(output_dir: Path, rows_by_symbol: Mapping[str, Optional[Sequence[Mapping[str, Any]]]],
                              *, paper_start: Optional[date]) -> Dict[str, Optional[List[Dict[str, Any]]]]:
    """The rows with each event dated on or after ``paper_start`` given the
    estimate snapshotted before its date; an event with no snapshot gets a
    null estimate, so it is not usable in either arm (never FMP's possibly
    revised value). Events before ``paper_start`` (the warm-up the trailing
    window and open positions need) keep FMP's rows, as in the backtest.
    Without a readable ``paper_start`` every event is treated as paper."""
    out: Dict[str, Optional[List[Dict[str, Any]]]] = {}
    for sym, rows in rows_by_symbol.items():
        if rows is None:
            out[sym] = None
            continue
        try:
            book = lab_files.read_json(estimates_path(output_dir, sym)) if estimates_path(output_dir, sym).exists() else {}
        except Exception:  # noqa: BLE001 -- unreadable: no snapshot (fail closed)
            book = {}
        new_rows = []
        for r in rows:
            r2 = dict(r)
            d = str(r.get("event_date") or "")[:10]
            try:
                paper = paper_start is None or date.fromisoformat(d) >= paper_start
            except ValueError:
                paper = False
            if paper:
                snap = book.get(d) if isinstance(book, dict) else None
                r2["eps_estimated"] = snap.get("eps_estimated") if isinstance(snap, dict) else None
                r2["estimate_source"] = "pre_event_snapshot" if r2["eps_estimated"] is not None else "none"
            new_rows.append(r2)
        out[sym] = new_rows
    return out


#: Sessions after the signal day that may pass without a finite VIX print dated on it before L1's managed
#: target falls back to the as-of print (operator decision 2026-12-02, batch review 16; l1_momentum.md).
VIX_WAIT_SESSIONS = 2


def l1_vix_hold_reason(fam: Mapping[str, Any], signal_day: Any, fallback_out: Optional[Dict[str, Any]] = None
                       ) -> Optional[str]:
    """Why L1's managed target for ``signal_day`` must wait, or None (lr019).

    The backtest's crash filter reads VIX on the signal day itself. The live
    pass runs at about 02:30 ET, before FRED publishes that day's VIXCLS, so
    ``lab_books._asof`` would silently use the previous session's print. When
    SPY is at or above its level a year earlier the filter cannot bind and
    VIX cannot change the target, so nothing waits. When SPY is below it, the
    target needs a finite VIX print dated on the signal day (a NULL row, as
    on the 2026-11-27 half day, counts as none); without one it is held and
    re-checked at the next pass, as missing SPY bars are. The rule is
    unchanged (l1_momentum.md dated note of 2026-11-30) except that the wait
    is bounded (operator, 2026-12-02): once ``VIX_WAIT_SESSIONS`` NYSE
    sessions after the signal day have passed (the family calendar up to the
    build's bars end) with no finite print for it, the target builds on the
    latest finite print dated before the signal day, the backtest's as-of
    rule (``lab_books._asof``, at most ``vix_max_staleness`` sessions old),
    and ``fallback_out`` (when given) records the print used. With no such
    earlier print either, the target stays held (fail closed)."""
    from validation import lab_books

    s = pd.Timestamp(signal_day).normalize()
    extras = fam.get("extras") or {}
    spy = extras.get("spy_close")
    if spy is None:
        return "SPY's as-traded closes are not in the build: the managed target is held (fail closed)"
    if not lab_books.spy_below_year_ago(spy, s, fam["calendar"]):
        return None
    vix = extras.get("vix")
    value = None
    prior_day: Optional[pd.Timestamp] = None
    if vix is not None and len(vix):
        v = pd.Series(vix, dtype=float).replace([np.inf, -np.inf], np.nan).dropna()
        v.index = pd.DatetimeIndex(v.index).normalize()
        hits = v[v.index == s]
        if len(hits):
            value = float(hits.iloc[-1])
        earlier = v[v.index < s]
        if len(earlier):
            prior_day = pd.Timestamp(earlier.index[-1])
    if value is not None:
        return None
    hold = (f"SPY closed below its level a year earlier on {s.date()}, so the crash filter can bind, and VIX "
            f"has no print dated {s.date()} yet (FRED publishes VIXCLS the next morning): the managed target "
            "is held; re-checked at the next pass")
    data_end = fam.get("data_end")
    if data_end is None or prior_day is None:
        return hold
    cal = pd.DatetimeIndex(fam["calendar"])
    waited = int(((cal > s) & (cal <= pd.Timestamp(data_end).normalize())).sum())
    if waited < VIX_WAIT_SESSIONS:
        return hold
    # Staleness is measured as of the signal day, exactly as lab_books.managed_exposure does (br17-001):
    # the signal day has no print here, so this still picks the last print before it, and a print the
    # builder would call too old keeps holding (fail closed).
    asof = lab_books._asof(pd.Series(vix, dtype=float), s, cal,
                           lab_books.L1Params().vix_max_staleness)
    if asof is None:
        return hold + (f"; {waited} sessions have passed, but no finite VIX print dated before {s.date()} is "
                       f"fresh enough to fall back on (latest {prior_day.date()})")
    if fallback_out is not None:
        fallback_out.update({"signal_day": str(s.date()), "vix_asof_date": str(prior_day.date()),
                             "vix_asof_value": float(asof), "sessions_waited": waited})
    return None


def l4_late_etfs(data: Mapping[str, Any], end: date) -> List[str]:
    """L4's ETFs without a finite, positive adjusted AND as-traded close on
    ``end`` (lr015/lr017: every ETF's signal-day close is a decision input)."""
    from validation import lab_etf_trend

    day = pd.Timestamp(end)
    late: List[str] = []
    for sym in lab_etf_trend.L4_ETFS:
        for col in ("adj_close", "raw_close"):
            frame = data.get(col)
            ok = (isinstance(frame, pd.DataFrame) and sym in frame.columns and day in frame.index)
            if ok:
                try:
                    v = float(frame.at[day, sym])
                    ok = math.isfinite(v) and v > 0
                except (TypeError, ValueError):
                    ok = False
            if not ok:
                late.append(sym)
                break
    return late


def same_weights(a: Mapping[str, Any], b: Mapping[str, Any], tol: float = 1e-9) -> bool:
    if set(a) != set(b):
        return False
    return all(abs(float(a[k]) - float(b[k])) <= tol for k in a)


def universe_snapshot(result: Any, *, signal_day: pd.Timestamp, data_end: str,
                      candidates_sha: Optional[str], manifest_sha: Optional[str] = None,
                      epoch_sha: Optional[str] = None) -> Dict[str, Any]:
    payload = result.to_snapshot()
    payload["source"] = ("FMP non-split-adjusted bars through lab_books.pit_universe -> "
                         "scripts/build_lab_universe.py::select_universe (lab_README 2026-11-27, operator "
                         "answer 2: the backtest's monthly point-in-time rule)")
    payload["signal_day"] = signal_day.date().isoformat()
    payload["bars_end"] = data_end
    payload["candidates_sha256"] = candidates_sha
    payload["manifest_sha"] = manifest_sha
    payload["epoch_sha"] = epoch_sha
    return payload


# ---------------------------------------------------------------------------
# Calendar helpers (NYSE holiday calendar; no network)
# ---------------------------------------------------------------------------

def is_signal_day(d: date, cadence: str, is_trading_day: le.TradingDayFn) -> Optional[bool]:
    """Whether session ``d`` is a signal day for ``cadence``; None = calendar
    unavailable. One implementation, shared with the trading step
    (``execution/lab_sleeves.py::is_signal_day``)."""
    from execution.lab_sleeves import is_signal_day as _is_signal_day

    return _is_signal_day(d, cadence, is_trading_day)


def due_signal_days(start: date, pinned_end: date, cadence: str,
                    is_trading_day: le.TradingDayFn) -> Optional[List[date]]:
    """Signal days whose fill day is on or after ``start`` and on or before the
    session after ``pinned_end``. None = calendar unavailable."""
    first = le.previous_session(start, is_trading_day)
    if first is None:
        return None
    out: List[date] = []
    d = first
    guard = 0
    while d <= pinned_end and guard < 4000:
        guard += 1
        sig = is_signal_day(d, cadence, is_trading_day)
        if sig is None:
            return None
        if sig:
            out.append(d)
        nd = le.next_session(d, is_trading_day)
        if nd is None:
            return None
        d = nd
    return out


def marks_allowed(now_utc: datetime, next_session_day: date) -> bool:
    """True while the session after the marked one has not opened yet."""
    opens = datetime.combine(next_session_day, REGULAR_OPEN_ET, tzinfo=_ET)
    return now_utc.astimezone(_ET) < opens


#: A session whose as-traded move differs from its adjusted move by more than
#: this factor (either way) is read as a split day. An ordinary cash dividend
#: moves the two series apart by a few percent; a 5:4 split by 25%.
SPLIT_EVIDENCE_FACTOR = 1.2
#: A ledger split whose ex-date is within this many calendar days of the
#: evidence day accounts for it (FMP's ex-date and the bar jump can differ by a
#: weekend or a vendor day).
SPLIT_EX_DATE_TOLERANCE_DAYS = 3


def entry_session_date(entry_ts: Any) -> Optional[date]:
    """The ET calendar date of a position's ``entry_ts`` (naive UTC, as the
    ledger stores it), or None when it is unknown."""
    if entry_ts is None:
        return None
    try:
        ts = pd.Timestamp(entry_ts)
    except (TypeError, ValueError):
        return None
    if pd.isna(ts):
        return None
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    return ts.tz_convert(_ET).date()


def unrecorded_split_days(symbol: str, adj: pd.DataFrame, raw: pd.DataFrame, since: Optional[date],
                          pinned: date, recorded_ex_dates: Iterable[str]) -> List[Tuple[date, float]]:
    """Sessions in ``(since, pinned]`` where the bars show a split the ledger
    never recorded: ``[(session, as-traded move / adjusted move)]``.

    A split moves the as-traded close by its ratio while the adjusted close is
    continuous, so ``(raw_t/raw_t-1) / (adj_t/adj_t-1)`` lands far from 1;
    a dividend keeps it within a few percent. ``since`` None scans the whole
    frame. A missing, non-finite or non-positive bar is skipped (the marks'
    missing-close gap covers the pinned day). Batch review 16 br013."""
    if symbol not in adj.columns or symbol not in raw.columns:
        return []
    known = []
    for ex in recorded_ex_dates:
        try:
            known.append(date.fromisoformat(str(ex)[:10]))
        except ValueError:
            continue
    pair = pd.concat([pd.to_numeric(adj[symbol], errors="coerce").rename("a"),
                      pd.to_numeric(raw[symbol], errors="coerce").rename("r")], axis=1)
    pair = pair[(pair.index <= pd.Timestamp(pinned))]
    pair = pair[np.isfinite(pair["a"]) & np.isfinite(pair["r"]) & (pair["a"] > 0) & (pair["r"] > 0)]
    if len(pair) < 2:
        return []
    ratio = (pair["r"] / pair["r"].shift(1)) / (pair["a"] / pair["a"].shift(1))
    bound = math.log(SPLIT_EVIDENCE_FACTOR)
    out: List[Tuple[date, float]] = []
    for ts, r in ratio.iloc[1:].items():
        day = pd.Timestamp(ts).date()
        if since is not None and day <= since:
            continue
        if not math.isfinite(float(r)) or abs(math.log(float(r))) <= bound:
            continue
        if any(abs((day - k).days) <= SPLIT_EX_DATE_TOLERANCE_DAYS for k in known):
            continue
        out.append((day, float(r)))
    return out


# ---------------------------------------------------------------------------
# The builder
# ---------------------------------------------------------------------------

def sleeves_dir(output_dir: Path) -> Path:
    return Path(output_dir) / SLEEVES_DIRNAME


def target_path(output_dir: Path, sleeve_id: str, signal_day: Any) -> Path:
    _, group, arm = sleeve_id.split("/")
    return sleeves_dir(output_dir) / TARGETS_DIRNAME / group / arm / f"{pd.Timestamp(signal_day).date().isoformat()}.json"


def bars_snapshot_name(family: str) -> str:
    """The bar store snapshot a family's reads and sleeves share (one file per
    family, replaced atomically when the store's manifest changes; PR 2b)."""
    return f"{family}_bars_snapshot.pkl"


def universe_path(output_dir: Path, signal_day: Any) -> Path:
    return (sleeves_dir(output_dir) / UNIVERSE_DIRNAME
            / f"lab_universe_{pd.Timestamp(signal_day).date().isoformat()}.json")


def read_targets(output_dir: Path, sleeve_id: str, *, include_no_change: bool = False
                 ) -> Dict[pd.Timestamp, Dict[str, Any]]:
    """``{fill_day: target record}`` from the write-once target files. An
    event book's ``no_change`` records (nothing to trade that session) are
    left out unless ``include_no_change``."""
    _, group, arm = sleeve_id.split("/")
    folder = sleeves_dir(output_dir) / TARGETS_DIRNAME / group / arm
    out: Dict[pd.Timestamp, Dict[str, Any]] = {}
    if not folder.is_dir():
        return out
    for p in sorted(folder.glob("*.json")):
        try:
            rec = lab_files.read_json(p)
            if rec.get("no_change") and not include_no_change:
                continue
            out[pd.Timestamp(rec["fill_day"])] = rec
        except Exception as exc:  # noqa: BLE001 -- an unreadable target is never traded
            logger.warning("lab sleeves: target %s unreadable (%s)", p, exc)
    return out


#: Sessions back from the bars' end an open price-jump case still concerns a new target: the
#: longest look-back a live arm ranks on (L1's 12-1 momentum) plus slack.
PRICE_CHECK_SESSIONS = 275


def price_check_note(names: Iterable[str], data_end: Any) -> str:
    """``; check prices: SYM (date)`` for the names with an open, liquid day on which their
    adjusted and as-traded prices disagree (``data/eod_jump_check.py``), else ``""``. Wording only:
    no weight or name depends on it, and a store that cannot be read adds nothing."""
    names = set(names)
    if not names:
        return ""
    try:
        from data import eod_bar_store, eod_jump_check

        store = eod_bar_store.get_store()
        if store.db_path is None or not store.db_path.exists():
            return ""
        since = eod_bar_store._shift_sessions(str(data_end)[:10], -PRICE_CHECK_SESSIONS)
        found = store.price_jump_cases(since=since, symbols=names)
        if not found:
            return ""
        more = len(found) - eod_jump_check.MAX_NAMES
        return ("; check prices: " + ", ".join(f"{c['symbol']} ({c['date']})" for c in found[:eod_jump_check.MAX_NAMES])
                + (f", +{more} more" if more > 0 else ""))
    except Exception as exc:  # noqa: BLE001 -- wording only: never costs a target (CONSTRAINT #6)
        logger.warning("price-check wording skipped (%s: %s)", type(exc).__name__, exc)
        return ""


@dataclass
class SleeveBuilder:
    output_dir: Path
    cache_dir: Path
    now_utc: datetime
    candidates_file: Callable[[], Path]
    exclusions_file: Callable[[], Path]
    db: Optional[Path] = None
    #: None (production): the FMP bar store. A callable (tests) bypasses it.
    fetch: Optional[Callable[..., Dict[str, pd.DataFrame]]] = None
    facts_fetch: Callable[[str], pd.DataFrame] = bt.edgar_fetch_facts
    sector_of: Optional[Dict[str, str]] = None
    cost_model: Any = None
    is_trading_day: Optional[le.TradingDayFn] = None
    dry_run: bool = False
    #: The wall clock, for the mark window only: a pass can run for hours, so
    #: ``now_utc`` (its start) says nothing about whether the next session has
    #: opened since. None (tests with an injected ``now_utc``) = ``now_utc``.
    clock: Optional[Callable[[], datetime]] = None
    #: Run the bar store's job outside bulk hours (CLI ``--force``; the ledger logs it).
    force: bool = False
    open_lab_store: Optional[Callable[..., Any]] = None
    guards_fn: Optional[Callable[[Path], Mapping[str, Any]]] = None
    vix_reader: Optional[Callable[[], pd.Series]] = None
    fundamentals_reader: Optional[Callable[[Sequence[str]], Dict[str, pd.DataFrame]]] = None
    events_fetch: Callable[[str], Any] = bt.fmp_fetch_events
    value_facts_fetch: Callable[[str], Dict[str, Any]] = bt.edgar_fetch_value_facts
    #: Where L7's and L8's per-symbol caches go (default ``cache_dir``). A
    #: rehearsal gives its own, so it never writes into the nightly scheduler's
    #: cache (review lr010, for the L7/L8 code paths).
    symbol_cache_dir: Optional[Path] = None
    #: Off when the cache may serve another output dir's reads, whose needs this run's records
    #: cannot name (``Scheduler.prune_caches``); marks are still written.
    prune_caches: bool = True
    #: L2's strict EDGAR fetcher (a failure raises; scripts/lab_backtest.py::edgar_fetch_l2_facts).
    l2_facts_fetch: Callable[[str], pd.DataFrame] = bt.edgar_fetch_l2_facts
    #: L2's constants (None = the registered ``L2Params()``; tests pass smaller ones).
    l2_params: Any = None
    #: L2 amendment item 4: a live retrain runs only under the LightGBM version
    #: its frozen read was fitted with, and every live fit is recorded in the
    #: ``lgbm_ranker_panel`` registry. A rehearsal turns both off.
    l2_require_pin: bool = True
    l2_record_fits: bool = True
    l2_records_dir: Optional[Path] = None
    l2_registry_path: Optional[Path] = None
    events: List[le.Event] = field(default_factory=list)
    #: The last :meth:`_l7_rows` call's fetch counts (requested, reused, refetched, failed, reasons).
    l7_fetch_stats: Dict[str, Any] = field(default_factory=dict)
    #: Rows already resolved in this pass, per pinned session: ``{"end": str, "rows": {SYM: rows}}``.
    #: The estimates snapshot covers every candidate (a superset of L7's members), so the target
    #: build of the same pass takes its rows from here instead of re-reading and rewriting the
    #: store (batch review 30 br023). Failed fetches are never kept here, so they are retried.
    _l7_pass: Dict[str, Any] = field(default_factory=dict)

    # -- plumbing --------------------------------------------------------
    def __post_init__(self) -> None:
        self.output_dir = Path(self.output_dir)
        self.cache_dir = Path(self.cache_dir)
        self.symbol_cache_dir = Path(self.symbol_cache_dir) if self.symbol_cache_dir is not None else self.cache_dir
        if self.is_trading_day is None:
            from shared.market_hours import is_nyse_trading_day

            self.is_trading_day = is_nyse_trading_day
        if self.cost_model is None:
            from execution.cost_model import TieredCostModel

            self.cost_model = TieredCostModel()
        if self.open_lab_store is None:
            from execution import paper_lab_ledger

            self.open_lab_store = paper_lab_ledger.open_lab_store

    def current_time(self) -> datetime:
        """The later of the pass start and :attr:`clock`, for the mark window."""
        return self.now_utc if self.clock is None else max(self.now_utc, self.clock())

    def emit(self, kind: str, subject: str, detail: str, path: Optional[Path] = None, push: bool = True) -> None:
        self.events.append(le.Event(kind, subject, detail, str(path) if path else None, push=push))
        logger.info("lab sleeves %s %s: %s", subject, kind, detail)

    def _symbols(self) -> Tuple[List[str], set, Optional[str], Optional[str]]:
        cand_path = Path(self.candidates_file())
        candidates = bt.read_candidates_file(cand_path)
        exclusions, ex_sha = bt.read_exclusions(Path(self.exclusions_file()))
        symbols = sorted((set(candidates) - exclusions) | {CALENDAR_SYMBOL})
        return symbols, exclusions, ex_sha, le.sha256_file(cand_path)

    def _vix(self) -> pd.Series:
        if self.vix_reader is not None:
            return self.vix_reader()
        conn = bt.connect_readonly(self.db or bt.default_db_path())
        try:
            return bt.read_vix(conn)
        finally:
            conn.close()

    def _l3_loader(self, end: str, symbols: Sequence[str]) -> L3Loader:
        def load(members: Sequence[str]):
            facts = bt.load_edgar_facts(list(members), self.facts_fetch,
                                        self.cache_dir / f"l3_facts_{end}.pkl", as_of=end)
            if self.fundamentals_reader is not None:
                fundamentals = self.fundamentals_reader(symbols)
            else:
                conn = bt.connect_readonly(self.db or bt.default_db_path())
                try:
                    fundamentals = bt.read_fundamentals(conn, symbols)
                finally:
                    conn.close()
            sector_of = self.sector_of if self.sector_of is not None else bt.default_sector_map()
            return facts, fundamentals, sector_of
        return load

    def _l7_loader(self, end: str) -> L7Loader:
        """FMP /earnings rows (the reads' cache name, refetched when older than
        ``end``), with each paper-period event's estimate replaced by the one
        snapshotted before its date (:func:`apply_pre_event_estimates`)."""
        def load(members: Sequence[str]):
            rows = self._l7_rows(list(members), end)
            if not self.dry_run:
                record_pre_event_estimates(self.output_dir, rows, date.fromisoformat(end), now_utc=self.now_utc)
            failed = bt.fetch_failures(rows, list(members))
            if failed["failed"]:
                raise FetchIncomplete(f"FMP /earnings failed for {failed['failed']} of {failed['requested']} "
                                      f"members ({', '.join(failed['failed_symbols'][:10])})")
            starts = [ts.start for sid, ts in le.trading_sleeves(self.output_dir).items()
                      if ARMS.get(sid) is not None and ARMS[sid].family == "l7"]
            return apply_pre_event_estimates(self.output_dir, rows,
                                             paper_start=min(starts) if starts else _paper_start())
        return load

    def _l7_rows(self, symbols: List[str], end: str) -> Dict[str, Any]:
        """:meth:`_l7_rows_resolve` for the symbols this pass has not resolved yet
        (batch review 30 br023); the rest come from this pass's memory."""
        if self._l7_pass.get("end") != end:
            self._l7_pass = {"end": end, "rows": {}}
        memo: Dict[str, Any] = self._l7_pass["rows"]
        todo = [s for s in symbols if s not in memo]
        if not todo:
            # Everything was resolved earlier this pass: no store read, no fetch, no write.
            # ``l7_fetch_stats`` keeps describing the fetching this pass actually did.
            return {s: memo[s] for s in symbols}
        fresh = self._l7_rows_resolve(todo, end)
        memo.update({s: v for s, v in fresh.items() if v is not None})
        return {s: memo.get(s, fresh.get(s)) for s in symbols}

    def _l7_rows_resolve(self, symbols: List[str], end: str) -> Dict[str, Any]:
        """FMP /earnings rows for ``symbols`` (``None`` = the fetch failed).

        A symbol is fetched through the reads' cache name for ``end`` only when
        ``lab_events.l7_refetch_reason`` says its stored rows may have changed (a report
        ahead, just past or awaiting its actual, an unknown next date, or the per-name age
        cap); every other symbol reuses the rows stored by an earlier pass
        (:data:`L7_STORE_NAME`). A failed refetch stays ``None``: stored rows are never
        returned in its place, so ``fetch_failures`` still refuses the target (and the
        frozen read), and its stored entry keeps its old stamp, so it stays due."""
        from validation import lab_events

        pinned = date.fromisoformat(end)
        store_path = self.symbol_cache_dir / L7_STORE_NAME
        store = read_l7_store(store_path)
        reuse, refetch = lab_events.l7_reuse_plan(symbols, store, pinned)
        fetched: Dict[str, Any] = {}
        if refetch:
            fetched = bt.load_symbol_cache(list(refetch), self.events_fetch,
                                           self.symbol_cache_dir / f"l7_events_{end}.pkl",
                                           kind="fmp_earnings_rows", as_of=end, keep=lambda r: r is not None)
        rows: Dict[str, Any] = {s: store[s]["rows"] for s in reuse}
        rows.update(fetched)
        ok = {s: v for s, v in fetched.items() if v is not None}
        if ok and not self.dry_run:         # a dry run writes no new file (the dated pickle is the old cache)
            keep_from = (pinned - timedelta(days=L7_STORE_MAX_AGE_DAYS)).isoformat()
            merged = {**store, **{s: {"fetched_on": end, "rows": list(v)} for s, v in ok.items()}}
            if not write_l7_store(store_path, {s: e for s, e in merged.items() if e["fetched_on"][:10] >= keep_from}):
                # Visible in the pass's events, not only the log: the next pass then refetches what
                # this one could not store (batch review 30 br024).
                self.emit("estimates_store_not_written", "l7",
                          f"L7 rows store {store_path.name} not written; the next pass refetches "
                          f"{len(ok)} name(s) it could have reused", path=store_path, push=False)
        reasons: Dict[str, int] = {}
        for why in refetch.values():
            reasons[why] = reasons.get(why, 0) + 1
        self.l7_fetch_stats = {"requested": len(symbols), "reused": len(reuse), "refetched": len(refetch),
                               "failed": len(fetched) - len(ok), "reasons": dict(sorted(reasons.items()))}
        self._prune_l7_caches(end)
        return {s: rows.get(s) for s in symbols}

    def _prune_l7_caches(self, end: str) -> None:
        """br17-006: one dated L7 cache per night. L7's ``--freeze`` reads the one its coverage
        record's ``end`` names, so that file gets a keep mark before anything is pruned
        (``lab_files.keep_record_caches``) and is protected. An unreadable record, or a mark that
        cannot be written, deletes nothing. With ``prune_caches`` off the mark is still written and
        nothing is deleted. A dry run does neither. The builder run on its own marks L7 only here,
        that is only when it reaches L7's rows; a scheduler pass also marks at the coverage freeze
        and at pass start."""
        if self.dry_run:
            return
        try:
            needed = lab_files.keep_record_caches(
                self.symbol_cache_dir, lab_guards.coverage_path(self.output_dir, bt.STUDY_FILES["l7"]),
                ["l7_events"])
        except Exception as exc:  # noqa: BLE001 -- the needed date is unknown: delete nothing
            logger.warning("l7: caches not pruned (%s)", exc)
            return
        if self.prune_caches:
            prune_l7_event_caches(self.symbol_cache_dir, end, protect=needed)

    def _l8_loader(self, end: str) -> L8Loader:
        def load(members: Sequence[str]):
            facts = bt.load_symbol_cache(list(members), self.value_facts_fetch,
                                         self.symbol_cache_dir / f"l8_facts_v2_{end}.pkl", kind=bt.L8_FACTS_KIND,
                                         as_of=end, keep=bool)
            bad = bt.fetch_failures(facts, list(members))
            if bad["failed"]:
                raise FetchIncomplete(f"EDGAR facts failed for {bad['failed']} of {bad['requested']} members")
            sector_of = self.sector_of if self.sector_of is not None else bt.default_sector_map()
            return facts, sector_of
        return load

    def _l2_loader(self, end: str) -> L3Loader:
        """L2's inputs for the names ever in its universe: strict EDGAR ratio
        frames (a failed fetch is None, never cached), the fundamentals rows with
        fundamentals rows L3's quality inputs read (read-only) and the sector map."""
        def load(members: Sequence[str]):
            frames = bt.load_symbol_cache(list(members), self.l2_facts_fetch,
                                          self.symbol_cache_dir / f"l2_facts_v2_{end}.pkl", kind=bt.L2_FACTS_KIND,
                                          as_of=end, keep=lambda v: v is not None)
            if self.fundamentals_reader is not None:
                fundamentals = self.fundamentals_reader(members)
            else:
                conn = bt.connect_readonly(self.db or bt.default_db_path())
                try:
                    fundamentals = bt.read_l2_fundamentals(conn, members)
                finally:
                    conn.close()
            sector_of = self.sector_of if self.sector_of is not None else bt.l2_sector_map()
            return frames, fundamentals, sector_of
        return load

    def load_family(self, family: str, end: date, nxt: date, *, symbols: List[str], exclusions: set,
                    ex_sha: Optional[str], held: Iterable[str] = ()) -> Optional[Dict[str, Any]]:
        """Bars from the family's registered start to ``end`` (the reads' cache
        names) and its schedules. None (with an error event) when the bars do
        not end on ``end``: a missing last bar would make the day before it look
        like a month end. Also None when more than ``STALE_LAST_BAR_MAX_FRAC``
        of the signal day's universe and ``held`` names have no bar on ``end``
        (lr020), and it refuses an ``end`` that is not a finished ET session
        (lr030: a forming bar never feeds a target)."""
        from scripts import lab_scheduler

        study, cache_family = FAMILIES[family]
        e = end.isoformat()
        finished = lab_scheduler.pinned_end(self.now_utc)
        if end > finished:
            raise ValueError(f"{e} is not a finished ET session (the last one is {finished}): its bars may "
                             "still be forming, so no target is built from them")
        if family == "l4":
            from validation import lab_etf_trend

            symbols = list(lab_etf_trend.L4_BAR_SYMBOLS)  # its own ETFs, not the stock candidates
        cache = self.cache_dir / bars_snapshot_name(cache_family)
        try:
            data = bt.load_bars(symbols, bt.DEFAULT_STARTS[study], e, self.fetch,
                                cache, match_end=True,
                                job_name=f"lab_sleeve_build:{family}", force=self.force)
            if family == "l4":
                # L4 never trades a degraded book: every ETF's signal-day close or nothing.
                data = self._l4_complete_bars(data, symbols, end, nxt, cache)
        except (bt.BarsUnavailable, sqlite3.Error, OSError, RuntimeError, ValueError) as exc:
            # Any bar-store failure (an incomplete manifest, a busy store, no
            # calendar, a snapshot I/O error) builds nothing; the next pass retries.
            self.emit("error", family, f"{type(exc).__name__}: {exc}: no targets built; retried next pass")
            return None
        if data is None:
            return None
        for col in ("adj_close", "raw_close"):
            frame = data.get(col)
            last = (frame[CALENDAR_SYMBOL].dropna().index.max()
                    if isinstance(frame, pd.DataFrame) and CALENDAR_SYMBOL in frame.columns else None)
            if last is None or pd.Timestamp(last).date() != end:
                self._drop_cache(cache)
                self.emit("error", family, f"SPY's {col} bars end {last}, not {e}: no targets built; "
                                           "held, re-checked at the next nightly pass")
                return None
        vix = self._vix() if family == "l1" else None
        if family == "l2" and self.l2_require_pin and not self._l2_version_ok():
            return None
        try:
            fam = family_schedules(family, data, exclusions, ex_sha, self.cost_model, extra_sessions=[nxt], vix=vix,
                                   l3_loader=self._l3_loader(e, symbols) if family == "l3" else None,
                                   l7_loader=self._l7_loader(e) if family == "l7" else None,
                                   l8_loader=self._l8_loader(e) if family == "l8" else None,
                                   l2_loader=self._l2_loader(e) if family == "l2" else None,
                                   l2_params=self.l2_params)
        except FetchIncomplete as exc:
            self.emit("error", family, f"fetch incomplete: {exc}; no targets built (a failed fetch is never "
                                       "read as no events or no facts); retried next pass")
            return None
        fam["data_end"] = e
        fam["manifest_sha"] = data.get("manifest_sha")
        fam["epoch_sha"] = data.get("epoch_sha")
        ud = universe_date_for(fam["universe"], pd.Timestamp(end))
        names = set(fam["universe"].get(ud, ()) if ud is not None else ()) | {str(h) for h in held}
        names.discard(CALENDAR_SYMBOL)
        stale = stale_last_bars(data, names, end)
        allowed = int(math.floor(STALE_LAST_BAR_MAX_FRAC * len(names)))
        if len(stale) > allowed:
            self._drop_cache(cache)
            self.emit("error", family, f"{len(stale)} of {len(names)} universe and held names have no {e} bar "
                                       f"(at most {allowed} may lack it): no targets built; held, re-checked at the next nightly pass. "
                                       f"First: {', '.join(stale[:10])}")
            return None
        if family == "l2" and self.l2_record_fits and not self.dry_run and not self._l2_record(fam):
            return None
        return fam

    def _drop_cache(self, cache: Path) -> None:
        """A bars cache whose day is incomplete is removed, so the retry next
        pass fetches again instead of reading the same incomplete bars back
        (it is a cache, never a record; a frozen read keeps its own data)."""
        if self.dry_run:
            return
        try:
            Path(cache).unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("lab sleeves: could not remove incomplete bars cache %s (%s)", cache, exc)

    def _target_names(self, sids: Iterable[str], pinned: date) -> set:
        """Names in each sleeve's latest frozen target filled on or before
        ``pinned``: what the book holds going into the next fill."""
        out: set = set()
        for sid in sids:
            targets = {f: r for f, r in read_targets(self.output_dir, sid).items() if f.date() <= pinned}
            if targets:
                out |= set((targets[max(targets)].get("weights") or {}))
        return out

    # -- L4: never a degraded book (review findings lr015/lr017; operator,
    # 2026-11-30: retry until the fill cycle, then fail closed with an error) --
    def _l4_complete_bars(self, data: Dict[str, Any], symbols: List[str], end: date, nxt: date,
                          cache: Path) -> Optional[Dict[str, Any]]:
        """``data`` when every one of L4's ten ETFs has a finite adjusted and
        as-traded close on ``end``; else the snapshot is dropped and the bars are
        read from the FMP bar store once more. Still incomplete: None, with a retry event while the
        fill day's session has not opened and an error after it. Never a
        smaller book: a late bar is not a registered data gap."""
        for attempt in (1, 2):
            late = l4_late_etfs(data, end)
            if not late:
                return data
            # The snapshot is only a copy of the store: dropping it makes the
            # retry read the store again, which fetches a day it lacks itself.
            self._drop_cache(cache)
            if attempt == 1:
                data = bt.load_bars(symbols, bt.DEFAULT_STARTS[FAMILIES["l4"][0]], end.isoformat(), self.fetch,
                                    cache, match_end=True, job_name="lab_sleeve_build:l4", force=self.force)
        msg = (f"{', '.join(late)} {'has' if len(late) == 1 else 'have'} no finite {end} bar (adjusted and "
               f"as-traded): no L4 target built for either arm (never a smaller book)")
        if marks_allowed(self.current_time(), nxt):
            self.emit("retry", "l4", msg + f"; retried on every pass until {nxt}'s session opens")
        else:
            self.emit("error", "l4", msg + f"; {nxt}'s session has opened, so the fill is missed and the "
                                           "sleeves keep their books (fail closed); retried next pass")
        return None

    def _l4_refuse_gap_months(self, fam: Dict[str, Any], trading: Mapping[str, le.TradingSleeve],
                              nxt: date) -> Dict[str, Any]:
        """L4's live targets are never a degraded book: a fill whose month has a
        missing ETF input (the backtest's renormalized gap month) is not
        written for either arm, and a month held by rule (no fill) is reported.
        Each is an error event, pushed once per signal day."""
        if not trading:
            return fam
        first = min(pd.Timestamp(ts.start) for ts in trading.values())
        limit = pd.Timestamp(nxt)
        schedules = {k: dict(v) for k, v in fam["schedules"].items()}
        for row in (fam.get("extras") or {}).get("rebalance_log") or []:
            f = pd.Timestamp(row["fill_day"])
            if f < first or f > limit or not (row.get("missing") or not row.get("traded")):
                continue
            for sched in schedules.values():
                sched.pop(f, None)
            why = (f"missing inputs for {', '.join(row['missing'])}" if row.get("missing")
                   else row.get("reason") or "no fill by rule")
            key = f"l4_gap:{row['signal_day']}"
            self.emit("error", "l4", f"signal day {row['signal_day']} (fill {row['fill_day']}): {why}; no L4 "
                                     "target written for either arm, so both keep their books; the operator "
                                     "decides (l4_etf_trend.md, second 2026-11-30 note)",
                      push=le._push_once(self.output_dir, key) if not self.dry_run else False)
        return {**fam, "schedules": schedules}

    # -- L2 (amendment item 4): the pinned LightGBM version and the registry --
    def _l2_frozen_model(self) -> Dict[str, Any]:
        path = self.output_dir / le.STUDIES_DIRNAME / "l2_ml_ranker_backtest.json"
        try:
            return dict((json.loads(path.read_text(encoding="utf-8")).get("model") or {}))
        except Exception:  # noqa: BLE001 -- no readable read: no pin, so no retrain
            return {}

    def _l2_version_ok(self) -> bool:
        """True when the installed LightGBM is the frozen read's; else an error
        event and no L2 target (fail closed)."""
        from validation import lab_ml_ranker

        pin = self._l2_frozen_model().get("lightgbm_version")
        have = lab_ml_ranker.lightgbm_version()
        if pin is None or have is None or str(pin) != str(have):
            self.emit("error", "l2", f"LightGBM {have} is not the frozen read's pinned {pin}: no L2 target built "
                                     "(fail closed; l2_ml_ranker.md amendment item 4)")
            return False
        return True

    def _l2_record(self, fam: Mapping[str, Any]) -> bool:
        """Record every live fit write-once; False (with an error event, so no
        target is written) when the registry cannot be written."""
        from ml import lgbm_ranker_panel_registry as reg
        from validation import lab_ml_ranker

        params = self.l2_params or lab_ml_ranker.L2Params()
        try:
            out = reg.record_fits(fam["extras"]["l2_fits"], fam["extras"]["l2_model_strings"],
                                  params=params.lgbm_params(), features=lab_ml_ranker.FEATURES, source="live",
                                  bars_end=fam.get("data_end"), recorded_at=self.now_utc.isoformat(),
                                  cv_dsr=(self._l2_frozen_model().get("cv") or {}).get("dsr"),
                                  records_dir=self.l2_records_dir, registry_path=self.l2_registry_path)
        except Exception as exc:  # noqa: BLE001 -- fail closed: no target without its registry record
            self.emit("error", "l2", f"lgbm_ranker_panel registry not written ({exc}): no L2 target built")
            return False
        for d in out["drift"]:
            self.emit("l2_model_drift", "l2", f"retrain {d['retrain_day']}: model {d['model_sha256'][:16]} differs "
                                              f"from the recorded {', '.join(x[:16] for x in d['other_sha256'])} "
                                              "(both kept)", push=False)
        return True

    # -- the pass --------------------------------------------------------
    def run(self) -> List[le.Event]:
        from execution import paper_lab_ledger
        from scripts import lab_scheduler

        pinned = lab_scheduler.pinned_end(self.now_utc)
        guards = None
        try:
            guards = (self.guards_fn or _default_guards)(self.output_dir)
        except Exception as exc:  # noqa: BLE001 -- the guards are info only here
            logger.warning("lab sleeves: guard report unavailable (%s)", exc)
        if not self.dry_run:
            self.events.extend(le.decide_all(self.output_dir, pinned_end=pinned, now_utc=self.now_utc,
                                             paper_start=paper_lab_ledger.start_date(),
                                             is_trading_day=self.is_trading_day, guards=guards))
        if not self.dry_run:
            try:
                self.snapshot_l7_estimates(pinned)
            except Exception as exc:  # noqa: BLE001 -- a snapshot problem never stops the pass
                logger.error("lab sleeves: L7 estimate snapshot failed: %s", exc, exc_info=True)
                self.emit("error", "l7", f"pre-report estimate snapshot: {type(exc).__name__}: {exc}")
        trading = le.trading_sleeves(self.output_dir)
        trading = {sid: ts for sid, ts in trading.items() if sid in ARMS}
        if not trading:
            return self.events
        nxt = le.next_session(pinned, self.is_trading_day)
        if nxt is None:
            self.emit("error", "lab", "NYSE holiday calendar unavailable; nothing built")
            return self.events
        need: Dict[str, List[str]] = {}
        for sid, ts in sorted(trading.items()):
            due = due_signal_days(ts.start, pinned, ARMS[sid].cadence, self.is_trading_day)
            if due is None:
                self.emit("error", sid, "NYSE holiday calendar unavailable; no targets")
                continue
            missing = [d for d in due if not target_path(self.output_dir, sid, d).exists()]
            if missing:
                need.setdefault(ARMS[sid].family, []).append(sid)
        if need:
            symbols, exclusions, ex_sha, cand_sha = self._symbols()
            for family in sorted(need):
                try:
                    fam_sids = [sid for sid in trading if ARMS[sid].family == family]
                    fam = self.load_family(family, pinned, nxt, symbols=symbols, exclusions=exclusions,
                                           ex_sha=ex_sha, held=self._target_names(fam_sids, pinned))
                    if fam is not None:
                        self.write_family(fam, {sid: trading[sid] for sid in trading
                                                if ARMS[sid].family == family}, nxt, cand_sha)
                except Exception as exc:  # noqa: BLE001 -- one family never stops the others
                    logger.error("lab sleeves %s failed: %s", family, exc, exc_info=True)
                    self.emit("error", family, f"{type(exc).__name__}: {exc}")
        try:
            self.replay_and_marks(trading, pinned, nxt)
        except Exception as exc:  # noqa: BLE001
            logger.error("lab sleeves replay/marks failed: %s", exc, exc_info=True)
            self.emit("error", "lab", f"replay/marks: {type(exc).__name__}: {exc}")
        try:
            self.evaluate_stops(trading, pinned)
        except Exception as exc:  # noqa: BLE001 -- the step then sees no current evaluation (fail closed)
            logger.error("lab sleeves safety stops failed: %s", exc, exc_info=True)
            self.emit("error", "lab", f"safety stops: {type(exc).__name__}: {exc}")
        return self.events

    def snapshot_l7_estimates(self, pinned: date) -> None:
        """Operator decision 4(d), 2026-11-30: L7's pre-report estimate
        snapshots start on the first nightly pass after this code is merged,
        not at L7's paper start, so every report from the start on has its
        estimate seen before the report. Every candidate is covered (a superset
        of L7's members), with the reads' cache name, so the L7 target build of
        the same pass reuses the rows. A name whose stored rows cannot have changed (no report
        ahead, just past or awaiting its actual) is not fetched again (:meth:`_l7_rows`). Stops once L7 is decided not to trade. A
        failed fetch only skips that name tonight (retried next pass)."""
        rec = le.read_record(le.group_path(self.output_dir, "l7_earnings_drift"))
        if rec is not None and rec.get("trades") is not True:
            return
        symbols, _excl, _sha, _cand = self._symbols()
        symbols = [s for s in symbols if s != CALENDAR_SYMBOL]
        rows = self._l7_rows(symbols, pinned.isoformat())
        n = record_pre_event_estimates(self.output_dir, rows, pinned, now_utc=self.now_utc)
        failed = bt.fetch_failures(rows, symbols)
        st = self.l7_fetch_stats
        reasons = ", ".join(f"{k} {v}" for k, v in (st.get("reasons") or {}).items()) or "none"
        self.emit("estimates_snapshot", "l7",
                  f"{n} pre-report EPS estimates recorded or updated for {len(symbols)} names; "
                  f"{failed['failed']} fetches failed (retried next pass); "
                  f"/earnings requested for {st.get('refetched', 0)} of {st.get('requested', len(symbols))} names "
                  f"(from FMP or today's cache file), "
                  f"{st.get('reused', 0)} reused from the store (refetch reasons: {reasons})", push=False)

    # -- safety stops (C1 PR 2) --------------------------------------------
    def evaluate_stops(self, trading: Mapping[str, le.TradingSleeve], pinned: date) -> None:
        """The three safety stops for every started sleeve on the last finished
        session (``execution/lab_safety_stops.py``): one evaluation row each, and
        one pause row plus one high-priority push when a stop trips on a sleeve
        that is not already paused. A pause holds the positions and stops the
        sleeve's orders (PR 3's step reads it); it is never a verdict."""
        from execution import lab_registry
        from execution import lab_safety_stops as ss
        from execution import lab_sleeve_store

        first_fills: Dict[str, str] = {}
        for sid in sorted(trading):
            fills = [f for f in read_targets(self.output_dir, sid) if f.date() <= pinned]
            if fills:
                first_fills[sid] = min(fills).date().isoformat()
        if not first_fills:
            return
        controls: Dict[str, str] = {}
        for sid in first_fills:
            st = lab_registry.study_for_sleeve(sid)
            arm = sid.rsplit("/", 1)[-1]
            if st is not None and any(a.arm == arm and a.role == lab_registry.ROLE_TREATMENT for a in st.arms):
                if st.primary_control:
                    controls[sid] = st.primary_control
        ids = sorted(set(first_fills) | set(controls.values()))
        marks: Dict[str, List[Tuple[str, float]]] = {}
        for m in lab_sleeve_store.read_marks(ids):
            marks.setdefault(m["sleeve_id"], []).append((m["session_date"], m["nav"]))
        replay: Dict[str, List[Tuple[str, float]]] = {}
        for r in lab_sleeve_store.read_replay_days(list(first_fills)):
            replay.setdefault(r["sleeve_id"], []).append((r["session_date"], r["net_return"]))
        pauses = ss.read_pauses(list(first_fills))
        if pauses is None:
            self.emit("error", "lab", "the pause table cannot be read: safety stops not evaluated (the "
                                      "sleeves will not trade until they are)")
            return
        on = pinned.isoformat()
        not_current: List[str] = []
        for sid, ff in sorted(first_fills.items()):
            navs = marks.get(sid, [])
            rearm = ss.rearm_since(pauses, sid)
            since = max(ff, rearm) if rearm else ff
            ctrl = controls.get(sid)
            results = ss.evaluate(navs, replay.get(sid, []), on=on, first_fill=ff, since=since,
                                  control_navs=marks.get(ctrl, []) if ctrl else None)
            current = any(d == on for d, _ in navs)
            already = ss.open_pause(pauses, sid)
            tripped = sorted((r for r in results if r.triggered), key=lambda r: ss.STOP_ORDER.index(r.stop))
            paused_now = False
            if tripped and already is None and not self.dry_run:
                evidence = {"triggered": [r.stop for r in tripped], "since": since, "first_fill": ff,
                            "primary_control": ctrl, "results": [r.to_dict() for r in results]}
                pid = ss.insert_pause(sid, tripped[0], session_date=on, evidence=evidence, now=self.now_utc)
                if pid:
                    paused_now = True
                    self.emit("paused", sid,
                              f"PAUSED on {on}: " + "; ".join(r.reason for r in tripped)
                              + ". It holds its positions and places no orders; it keeps being marked. A "
                                "safety stop is never a verdict. Un-pause: scripts/lab_sleeves.py --unpause "
                              + sid + " --actor <you> --reason <why>")
                elif pid is None:
                    self.emit("error", sid, f"a {tripped[0].stop} stop tripped but its pause row was not "
                                            "written; retried next pass")
            if not self.dry_run:
                if ss.record_evaluation(sid, on, results, current=current,
                                        paused=paused_now or already is not None, now=self.now_utc) is None:
                    self.emit("error", sid, "stop evaluation not written (the sleeve will not trade)")
            if not current:
                not_current.append(sid)
        if not_current and not self.dry_run:
            marker = sleeves_dir(self.output_dir) / "stops" / ".pushed" / f"not_current_{on}"
            first = lab_files.write_once(marker, ",".join(not_current) + "\n")
            self.emit("stops_not_current", "lab",
                      f"no {on} mark for {', '.join(not_current)}: the safety stops are not current, so "
                      "these sleeves will not trade until a pass marks them", push=first)

    def write_family(self, fam: Dict[str, Any], trading: Mapping[str, le.TradingSleeve], nxt: date,
                     candidates_sha: Optional[str]) -> None:
        if fam.get("family") == "l4":
            fam = self._l4_refuse_gap_months(fam, trading, nxt)
        cal = fam["calendar"]
        limit = pd.Timestamp(nxt)
        written: List[str] = []
        names: Set[str] = set()  # every name in a target written now (for the price-check wording)
        snap_sha: Dict[pd.Timestamp, str] = {}
        first_fill = min(pd.Timestamp(ts.start) for ts in trading.values())
        for s, result in sorted(fam["results"].items()):
            pos = cal.get_loc(s)
            if pos + 1 >= len(cal) or pd.Timestamp(cal[pos + 1]) < first_fill:
                continue
            snap = universe_snapshot(result, signal_day=s, data_end=fam["data_end"], candidates_sha=candidates_sha,
                                     manifest_sha=fam.get("manifest_sha"), epoch_sha=fam.get("epoch_sha"))
            snap_sha[s] = snap["symbols_sha256"]
            path = universe_path(self.output_dir, s)
            if path.exists():
                old = le.read_record(path) or {}
                if old.get("symbols_sha256") != snap["symbols_sha256"]:
                    self._drift(f"universe {s.date()}", path, "the rebuilt universe differs from the frozen snapshot")
                continue
            if not self.dry_run and lab_files.write_once_json(path, snap):
                if int(snap.get("short_by") or 0) > 0:
                    self.emit("universe_short", "universe",
                              f"{s.date()}: {len(snap['symbols'])} names qualified, short by {snap['short_by']}",
                              path)
        for sid, ts in sorted(trading.items()):
            if ARMS[sid].cadence == EVENT_CADENCE:
                continue  # event books: one pass per session below
            sched: Schedule = fam["schedules"][ARMS[sid].key]
            for f in sorted(sched):
                f = pd.Timestamp(f)
                if f < pd.Timestamp(ts.start) or f > limit:
                    continue
                s = signal_day_of(cal, f)
                ud = universe_date_for(fam["universe"], s)
                res = fam["results"].get(ud) if ud is not None else None
                rec = target_record(sid, s, f, sched[f], fam, data_end=fam["data_end"],
                                    universe_sha=(snap_sha.get(ud) or res.to_snapshot()["symbols_sha256"])
                                    if res is not None else None)
                path = target_path(self.output_dir, sid, s)
                if path.exists():
                    old = le.read_record(path)
                    if old is None or not same_weights(old.get("weights") or {}, rec["weights"]):
                        self._drift(sid, path, f"the rebuilt target for {s.date()} differs from the frozen one")
                    continue
                if sid == MANAGED_SLEEVE_ID:
                    fb: Dict[str, Any] = {}
                    hold = l1_vix_hold_reason(fam, s, fb)
                    if hold is not None:
                        self.emit("error", sid, hold)
                        continue
                    if fb:
                        rec["vix_asof_fallback"] = fb
                        self.emit("vix_asof_fallback", sid,
                                  f"no finite VIX print dated {fb['signal_day']} after {fb['sessions_waited']} "
                                  f"sessions: the managed target uses the print dated {fb['vix_asof_date']} "
                                  f"({fb['vix_asof_value']:.2f}), the backtest's as-of rule", push=False)
                rec["written_late"] = f.date() <= pd.Timestamp(fam["data_end"]).date()
                rec["created_at"] = self.now_utc.isoformat()
                if not self.dry_run and lab_files.write_once_json(path, rec):
                    names.update(rec["weights"])
                    written.append(f"{sid} ({rec['n_names']} names, fill {rec['fill_day']}"
                                   f"{', late' if rec['written_late'] else ''})")
        for sid, ts in sorted(trading.items()):
            if ARMS[sid].cadence == EVENT_CADENCE:
                written.extend(self._write_event_book(sid, ts, fam, snap_sha, limit, names))
        if written:
            self.emit("targets_written", fam["family"], "; ".join(written) + price_check_note(names, fam["data_end"]),
                      sleeves_dir(self.output_dir) / TARGETS_DIRNAME)

    def _write_event_book(self, sid: str, ts: le.TradingSleeve, fam: Dict[str, Any],
                          snap_sha: Mapping[pd.Timestamp, str], limit: pd.Timestamp,
                          names: Optional[Set[str]] = None) -> List[str]:
        """An event book's targets, one file per session from the sleeve's start
        (``names`` collects the names of the real targets written).

        Each fill session f gets the book the recomputed schedule holds on f
        (its last change on or before f). It is compared with the book the
        sleeve holds going into f, the last REAL frozen target before f (none
        before the first fill): equal -> a ``no_change`` record (nothing to
        trade, so a quiet session is never read as a builder that did not run);
        different -> a real target with the recomputed book. So the first fill
        buys the book open on that day (operator decision 3, 2026-11-30), and a
        book the frozen targets missed (an EPS actual that reached FMP a night
        late, review lr008/lr022) is caught up at the next fill, flagged
        ``catch_up`` and counted, instead of never being traded. A frozen file
        is never rewritten; a rebuilt book that differs from it is logged as
        drift."""
        cal = fam["calendar"]
        sched: Schedule = fam["schedules"][ARMS[sid].key]
        changes = np.asarray(sorted(pd.Timestamp(d) for d in sched), dtype="datetime64[ns]")

        def _book_on(day: pd.Timestamp) -> Dict[str, float]:
            """The recomputed book held after ``day``'s close (its last change on or before it)."""
            i = int(np.searchsorted(changes, day.to_datetime64(), side="right")) - 1
            return dict(sched[pd.Timestamp(changes[i])]) if i >= 0 else {}

        start = pd.Timestamp(ts.start)
        frozen = read_targets(self.output_dir, sid)          # real targets only, by fill day
        held_into: Dict[str, float] = {}
        for fday in sorted(f for f in frozen if f < start):
            held_into = dict(frozen[fday].get("weights") or {})
        n_quiet, n_real, n_catch = 0, 0, 0
        for pos in range(1, len(cal)):
            f = pd.Timestamp(cal[pos])
            if f < start or f > limit:
                continue
            s = pd.Timestamp(cal[pos - 1])
            book = _book_on(f)
            path = target_path(self.output_dir, sid, s)
            if path.exists():
                old = le.read_record(path)
                if old is None:
                    self._drift(sid, path, f"the frozen target for {s.date()} is unreadable")
                    continue
                effective = held_into if old.get("no_change") else dict(old.get("weights") or {})
                if not same_weights(effective, book):
                    self._drift(sid, path, f"the rebuilt book for fill {f.date()} differs from the frozen one "
                                           "(caught up at the next fill)")
                if not old.get("no_change"):
                    held_into = dict(old.get("weights") or {})
                continue
            base = {"sleeve_id": sid, "group": sid.split("/")[1], "arm": sid.split("/")[2],
                    "signal_day": s.date().isoformat(), "fill_day": f.date().isoformat(),
                    "cadence": EVENT_CADENCE, "family": fam["family"], "bars_end": fam["data_end"],
                    "builder_version": BUILDER_VERSION, "created_at": self.now_utc.isoformat()}
            if same_weights(held_into, book):
                rec = {**base, "weights": {}, "n_names": 0, "invested": 0.0, "no_change": True,
                       "rule": "the set of open positions does not change on this fill day: nothing to trade"}
                if not self.dry_run and lab_files.write_once_json(path, rec):
                    n_quiet += 1
                continue
            ud = universe_date_for(fam["universe"], s)
            res = fam["results"].get(ud) if ud is not None else None
            rec = target_record(sid, s, f, book, fam, data_end=fam["data_end"],
                                universe_sha=(snap_sha.get(ud) or res.to_snapshot()["symbols_sha256"])
                                if res is not None else None)
            rec["written_late"] = f.date() <= pd.Timestamp(fam["data_end"]).date()
            rec["first_fill"] = f == start
            # A catch-up: the sleeve's book going in is not the one the recomputed
            # schedule held the session before (the frozen targets missed a change).
            rec["catch_up"] = f != start and not same_weights(held_into, _book_on(s))
            if rec["catch_up"]:
                rec["catch_up_detail"] = {"added": sorted(set(book) - set(held_into)),
                                          "removed": sorted(set(held_into) - set(book)),
                                          "rule": "the recomputed book differs from the one the frozen targets "
                                                  "hold (a late vendor row); traded at this fill, counted"}
            if not self.dry_run and lab_files.write_once_json(path, rec):
                n_real += 1
                if names is not None:
                    names.update(rec["weights"])
                n_catch += int(rec["catch_up"])
                if rec["catch_up"]:
                    self.emit("catch_up", sid, f"fill {f.date()}: the frozen targets missed "
                                               f"{rec['catch_up_detail']['added'] or 'no entry'} / held "
                                               f"{rec['catch_up_detail']['removed'] or 'no extra name'}; "
                                               "caught up at this fill (counted for the fidelity read)", path)
            held_into = dict(book)
        out = []
        if n_real:
            out.append(f"{sid} ({n_real} real targets{f', {n_catch} catch-up' if n_catch else ''})")
        if n_quiet:
            out.append(f"{sid} ({n_quiet} sessions with no change)")
        return out

    def _drift(self, subject: str, path: Path, detail: str) -> None:
        log = sleeves_dir(self.output_dir) / TARGETS_DIRNAME / DRIFT_FILE
        seen = set()
        try:
            for line in log.read_text(encoding="utf-8").splitlines():
                seen.add(json.loads(line).get("path"))
        except FileNotFoundError:
            pass
        if str(path) in seen:
            return
        if not self.dry_run:
            lab_files.append_line(log, {"at": self.now_utc.isoformat(), "subject": subject, "path": str(path),
                                        "detail": detail})
        self.emit("schedule_drift", subject, detail + " (the frozen file is kept)", path)

    # -- replay twin and marks ---------------------------------------------
    def replay_and_marks(self, trading: Mapping[str, le.TradingSleeve], pinned: date, nxt: date) -> None:
        from settings import settings
        from validation import lab_books

        started: Dict[str, Dict[pd.Timestamp, Dict[str, Any]]] = {}
        for sid in sorted(trading):
            targets = {f: r for f, r in read_targets(self.output_dir, sid).items() if f.date() <= pinned}
            if targets:
                started[sid] = targets
        if not started:
            return
        arm_cash = float(settings.PAPER_LAB_ARM_CASH)
        store = self.open_lab_store(readonly=True)
        held: Dict[str, List[Dict[str, Any]]] = {}
        # Audit f0504: an unreadable ledger must never be read as "no open
        # positions" -- write_marks would reopen it and could record a mark
        # with market_value 0 / n_positions 0 that feeds the safety stops.
        held_known = store is not None
        if store is not None:
            try:
                held = store.open_positions_by_strategy(list(started))
            finally:
                store.release()
        names = {CALENDAR_SYMBOL}
        for targets in started.values():
            for r in targets.values():
                names |= set(r["weights"])
        for rows in held.values():
            names |= {p["symbol"] for p in rows}
        first = min(f for t in started.values() for f in t)
        start = (first - pd.Timedelta(days=14)).date().isoformat()
        e = pinned.isoformat()
        try:
            data = bt.load_bars(sorted(names), start, e, self.fetch,
                                self.cache_dir / bars_snapshot_name("lab_sleeves_recent"), match_end=True,
                                job_name="lab_sleeve_build:recent", force=self.force)
        except (bt.BarsUnavailable, sqlite3.Error, OSError, RuntimeError, ValueError) as exc:
            self.emit("error", "lab", f"recent bars: {type(exc).__name__}: {exc}: no replay or marks this pass")
            return
        adj, raw = data["adj_close"], data["raw_close"]
        if CALENDAR_SYMBOL not in adj.columns or pd.Timestamp(adj[CALENDAR_SYMBOL].dropna().index.max()).date() != pinned:
            self.emit("error", "lab", f"recent bars do not end on {e}; no replay or marks this pass")
            return
        cal = pd.DatetimeIndex(adj[CALENDAR_SYMBOL].dropna().index)
        replay_rows: List[Dict[str, Any]] = []
        for sid, targets in started.items():
            sched = {f: r["weights"] for f, r in targets.items() if f in cal}
            book = lab_books.simulate_book(sid, adj.reindex(cal), sched, self.cost_model, arm_cash,
                                           trade_prices=raw.reindex(cal))
            for day, net in book.returns.dropna().items():
                held_names = [h for d, h in book.holdings.items() if d <= day]
                replay_rows.append({
                    "sleeve_id": sid, "session_date": pd.Timestamp(day).date().isoformat(),
                    "net_return": float(net), "gross_return": _num(book.gross_returns.get(day)),
                    "cost": _num(book.costs.get(day)), "exposure": _num(book.exposure.get(day)),
                    "n_names": len(held_names[-1]) if held_names else 0,
                })
        if not self.dry_run and replay_rows:
            from execution import lab_sleeve_store

            n = lab_sleeve_store.insert_replay_days(replay_rows)
            if n is None:
                self.emit("error", "lab", "replay rows not written (lab ledger unavailable)")
        if not marks_allowed(self.current_time(), nxt):
            self.emit("marks_skipped", "lab", f"the {nxt} session has opened, so the positions are no longer "
                                              f"the {e} closing book; no mark for {e}", push=False)
            return
        if not held_known:
            self.emit("error", "lab", "lab ledger unavailable: open positions unknown, no marks")
            return
        self.write_marks(started, held, raw, pinned, arm_cash, adj=adj)

    def write_marks(self, started: Mapping[str, Any], held: Mapping[str, List[Dict[str, Any]]],
                    raw: pd.DataFrame, pinned: date, arm_cash: float,
                    adj: Optional[pd.DataFrame] = None) -> None:
        from execution.forward_test_sleeves import sleeve_income_by_strategy

        store = self.open_lab_store(readonly=True)
        if store is None:
            self.emit("error", "lab", "lab ledger unavailable: no marks")
            return
        try:
            stats = store.closed_trade_stats_by_strategy(list(started))
            income = sleeve_income_by_strategy(store, list(started))
            # lr018: a split or dividend the daemon applied after the pinned close
            # (PaperCorporateActionsStep runs from 04:00 ET, and a manual cycle at
            # any hour) changes the held qty or books income that the pinned
            # session's close does not reflect. Such a sleeve gets no mark for the
            # session (a gap, never a guess). Unreadable = no marks at all.
            try:
                late = store.corporate_action_effects_after(list(started), pinned.isoformat())
            except Exception as exc:  # noqa: BLE001 -- fail closed
                logger.warning("lab sleeves: corporate-action effects unreadable (%s)", exc)
                late = None
            # br013: the opposite case -- a split on or before the pinned
            # session the ledger never applied (that day's check failed, or
            # FMP listed it late) would value the pre-split qty at the
            # post-split close. Read what the ledger knows; unreadable = no
            # marks at all.
            split_facts: Optional[Tuple[set, Dict[Tuple[str, str], Any], Dict[str, List[str]]]] = None
            if late is not None:
                try:
                    held_syms = {p["symbol"] for rows in held.values() for p in rows}
                    split_facts = (store.corporate_action_checked_symbols(pinned.isoformat(), "split"),
                                   store.open_position_entry_ts_by_strategy(list(started)),
                                   store.split_ex_dates(held_syms))
                except Exception as exc:  # noqa: BLE001 -- fail closed
                    logger.warning("lab sleeves: split checks unreadable (%s)", exc)
        finally:
            store.release()
        if late is None:
            self.emit("error", "lab", f"the lab ledger's corporate actions could not be read: no {pinned} "
                                      "marks (a split or dividend after the close would be mixed in)")
            return
        if split_facts is None:
            self.emit("error", "lab", f"the lab ledger's split checks could not be read: no {pinned} marks "
                                      "(an unapplied split could not be ruled out)")
            return
        checked, entry_ts, split_ex = split_facts
        late_by: Dict[str, List[str]] = {}
        for eff in late:
            late_by.setdefault(str(eff.get("strategy_id")), []).append(
                f"{eff.get('symbol')} {eff.get('action_type')} ex {eff.get('ex_date')}")
        day = pd.Timestamp(pinned)
        rows = []
        for sid in started:
            if sid in late_by:
                self.emit("mark_gap", sid, f"no {pinned} mark: a corporate action after that close is already "
                                           f"applied ({', '.join(sorted(late_by[sid]))}), so its positions are "
                                           "not the closing book (a gap, never a guess)", push=False)
                continue
            positions = held.get(sid, [])
            unchecked, evidence = [], []
            for p in positions:
                sym = p["symbol"]
                opened = entry_session_date(entry_ts.get((sid, sym)))
                if opened is not None and opened >= pinned:
                    continue  # bought on the marked session at the as-traded price
                if sym not in checked:
                    unchecked.append(sym)
                if adj is not None:
                    for day, r in unrecorded_split_days(sym, adj, raw, opened, pinned, split_ex.get(sym, [])):
                        evidence.append(f"{sym} on {day} (as-traded/adjusted move {r:.3f})")
            if unchecked:
                self.emit("mark_gap", sid, f"no {pinned} mark: {', '.join(sorted(unchecked))} had no successful "
                                           f"split check on {pinned}, so an unapplied split cannot be ruled out "
                                           "(a gap, never a guess)", push=False)
                continue
            if evidence:
                self.emit("mark_gap", sid, f"no {pinned} mark: the bars show a split the lab ledger never "
                                           f"recorded ({'; '.join(sorted(evidence))}), so the held qty may be "
                                           "pre-split (a gap, never a guess)", push=False)
                continue
            mv = 0.0
            unrealized = 0.0
            missing = []
            for p in positions:
                px = raw[p["symbol"]].get(day) if p["symbol"] in raw.columns else None
                if px is None or not math.isfinite(float(px)) or float(px) <= 0:
                    missing.append(p["symbol"])
                    continue
                mv += float(p["qty"]) * float(px)
                unrealized += float(p["qty"]) * (float(px) - float(p["avg_entry_price"]))
            if missing:
                self.emit("mark_gap", sid, f"no {pinned} close for {', '.join(sorted(missing))}: no mark "
                                           "(a gap, never a guess)", push=False)
                continue
            realized = float((stats.get(sid) or {}).get("realized_pnl") or 0.0)
            inc = float(income.get(sid, 0.0))
            nav = arm_cash + realized + inc + unrealized
            rows.append({"sleeve_id": sid, "session_date": pinned.isoformat(), "nav": nav, "market_value": mv,
                         "cash": nav - mv, "realized_pnl": realized, "income_pnl": inc,
                         "n_positions": len(positions), "source": "fmp_non_split_adjusted_close"})
        if rows and not self.dry_run:
            from execution import lab_sleeve_store

            if lab_sleeve_store.insert_marks(rows) is None:
                self.emit("error", "lab", "marks not written (lab ledger unavailable)")


def _num(x: Any) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _default_guards(output_dir: Path) -> Mapping[str, Any]:
    """Every live group's guard row, each from its own family (L17 is not in wave 1's)."""
    families = {lab_guards.family_of(g) for g in le.LIVE_GROUPS} - {None}
    groups: Dict[str, Any] = {}
    for family in sorted(families):
        groups.update(lab_guards.guard_report(output_dir, family=family)["groups"])
    return {"groups": groups}


# ---------------------------------------------------------------------------
# The scheduler stage
# ---------------------------------------------------------------------------

def scheduler_stage(sched: Any, *, force: bool = False) -> List[le.Event]:
    """Run one builder pass from a ``scripts/lab_scheduler.py::Scheduler``
    (``force`` only from this CLI's ``--run --force``; the scheduler never forces)."""
    builder = SleeveBuilder(output_dir=sched.output_dir, cache_dir=sched.cache_dir, now_utc=sched.now_utc,
                            candidates_file=sched.candidates_file, exclusions_file=sched.exclusions_file,
                            db=sched.db, dry_run=sched.dry_run, force=force, prune_caches=sched.prune_caches,
                            clock=sched.clock)
    return builder.run()


# ---------------------------------------------------------------------------
# Rehearsal
# ---------------------------------------------------------------------------

def rehearse(signal_day: date, out_dir: Path, *, output_dir: Path, cache_dir: Path,
             candidates: Path, exclusions: Path, fetch: Optional[Callable[..., Dict[str, pd.DataFrame]]] = None,
             db: Optional[Path] = None, skip_l3: bool = False, cost_model: Any = None,
             is_trading_day: Optional[le.TradingDayFn] = None, vix_reader: Optional[Callable[[], pd.Series]] = None,
             facts_fetch: Callable[[str], pd.DataFrame] = bt.edgar_fetch_facts,
             fundamentals_reader: Optional[Callable[[Sequence[str]], Dict[str, pd.DataFrame]]] = None,
             sector_of: Optional[Dict[str, str]] = None, force: bool = False, with_l7_l8: bool = False,
             events_fetch: Optional[Callable[[str], Any]] = None,
             value_facts_fetch: Optional[Callable[[str], Any]] = None,
             l2_facts_fetch: Optional[Callable[[str], pd.DataFrame]] = None, l2_params: Any = None) -> Dict[str, Any]:
    """Every C1 arm's target for ``signal_day`` (its bars end that day), into
    ``out_dir``; eligibility is ignored. Refuses an ``out_dir`` inside
    ``OUTPUT_DIR/lab_sleeves``, the scheduler's bars cache as ``cache_dir``
    (lr030: a rehearsal's bars, under the scheduler's own file names, would
    feed the live targets) and a ``signal_day`` that is not a finished ET
    session (its bars may still be forming). ``with_l7_l8`` adds L7's and L8's
    arms (FMP /earnings and EDGAR facts for every member);
    their per-symbol caches go to ``out_dir/cache``, never ``cache_dir``, so a
    rehearsal never feeds a live target (review lr010)."""
    from scripts import lab_scheduler

    out_dir = Path(out_dir).resolve()
    live = sleeves_dir(output_dir).resolve()
    if out_dir == live or live in out_dir.parents:
        raise ValueError(f"a rehearsal never writes under {live}")
    sched_cache = scheduler_cache_dir().resolve()
    cache = Path(cache_dir).resolve()
    if cache == sched_cache or sched_cache in cache.parents:
        raise ValueError(f"a rehearsal never uses the scheduler's bars cache ({sched_cache})")
    finished = lab_scheduler.pinned_end(datetime.now(timezone.utc))
    if signal_day > finished:
        raise ValueError(f"{signal_day} is not a finished ET session (the last one is {finished})")
    b = SleeveBuilder(output_dir=out_dir, cache_dir=cache_dir, now_utc=datetime.now(timezone.utc),
                      candidates_file=lambda: candidates, exclusions_file=lambda: exclusions, db=db,
                      fetch=fetch, cost_model=cost_model, is_trading_day=is_trading_day, vix_reader=vix_reader,
                      facts_fetch=facts_fetch, fundamentals_reader=fundamentals_reader, sector_of=sector_of,
                      force=force, symbol_cache_dir=out_dir / "cache",
                      l2_facts_fetch=l2_facts_fetch or bt.edgar_fetch_l2_facts, l2_params=l2_params,
                      l2_require_pin=False, l2_record_fits=False)
    for name, fn in (("events_fetch", events_fetch), ("value_facts_fetch", value_facts_fetch)):
        if fn is not None:
            setattr(b, name, fn)
    ok = b.is_trading_day(signal_day)
    if not ok:
        raise ValueError(f"{signal_day} is not an NYSE session")
    nxt = le.next_session(signal_day, b.is_trading_day)
    symbols, excl, ex_sha, cand_sha = b._symbols()
    summary: Dict[str, Any] = {"signal_day": signal_day.isoformat(), "fill_day": nxt.isoformat(),
                               "out_dir": str(out_dir), "arms": {}}
    families = [f for f in ("price", "l1", "l3") if not (f == "l3" and skip_l3)]
    families.append("l4")  # L4: its own ten ETFs
    if with_l7_l8:
        families += ["l7", "l8"]
    if not skip_l3:
        families.append("l2")  # L2 (operator OK 2026-11-30); like L3 it fetches EDGAR facts
    for family in families:
        try:
            fam = b.load_family(family, signal_day, nxt, symbols=symbols, exclusions=excl, ex_sha=ex_sha)
        except Exception as exc:  # noqa: BLE001
            summary["arms"][family] = {"error": f"{type(exc).__name__}: {exc}"}
            continue
        if fam is None:
            summary["arms"][family] = {"error": "; ".join(e.detail for e in b.events)}
            continue
        res = fam["results"].get(pd.Timestamp(signal_day))
        if res is not None:
            lab_files.replace_atomic(universe_path(out_dir, signal_day),
                                     lab_files.to_json(universe_snapshot(res, signal_day=pd.Timestamp(signal_day),
                                                                         data_end=fam["data_end"],
                                                                         candidates_sha=cand_sha,
                                                                         manifest_sha=fam.get("manifest_sha"),
                                                                         epoch_sha=fam.get("epoch_sha"))) + "\n")
        for sid, spec in ARMS.items():
            if spec.family != family:
                continue
            w = fam["schedules"][spec.key].get(pd.Timestamp(nxt))
            if w is None:
                summary["arms"][sid] = {"signal_day": False}
                continue
            rec = target_record(sid, pd.Timestamp(signal_day), pd.Timestamp(nxt), w, fam,
                                data_end=fam["data_end"], universe_sha=res.to_snapshot()["symbols_sha256"]
                                if res is not None else None)
            lab_files.replace_atomic(target_path(out_dir, sid, signal_day), lab_files.to_json(rec) + "\n")
            top = sorted(rec["weights"].items(), key=lambda kv: (-kv[1], kv[0]))[:5]
            summary["arms"][sid] = {"n_names": rec["n_names"], "invested": rec["invested"],
                                    "first_names": [k for k, _ in top],
                                    "exposure_log": rec.get("exposure_log")}
            if sid == MANAGED_SLEEVE_ID:
                # What the live pass would do with this target tonight (lr019).
                fb2: Dict[str, Any] = {}
                summary["arms"][sid]["vix_hold"] = l1_vix_hold_reason(fam, signal_day, fb2)
                summary["arms"][sid]["vix_asof_fallback"] = fb2 or None
    lab_files.replace_atomic(out_dir / "summary.json", lab_files.to_json(summary) + "\n")
    return summary


# ---------------------------------------------------------------------------
# Status and CLI
# ---------------------------------------------------------------------------

def status(output_dir: Path) -> Dict[str, Any]:
    trading = le.trading_sleeves(output_dir)
    out: Dict[str, Any] = {"groups": {}, "controls": {}, "trading": {}}
    for g in le.LIVE_GROUPS:
        rec = le.read_record(le.group_path(output_dir, g))
        out["groups"][g] = ({"trades": rec.get("trades"), "start": rec.get("start"), "reason": rec.get("reason")}
                            if rec else "not decided")
    for name in (le.EQUAL_WEIGHT_FILE, le.RANDOM_FILE):
        rec = le.read_record(le.eligibility_dir(output_dir) / name)
        out["controls"][name] = ({"gate_passes": rec.get("gate_passes"), "reason": rec.get("reason")}
                                 if rec else "not decided")
    for sid, ts in sorted(trading.items()):
        targets = read_targets(output_dir, sid)
        last = max(targets) if targets else None
        out["trading"][sid] = {"start": ts.start.isoformat(), "targets": len(targets),
                               "last_fill_day": last.date().isoformat() if last is not None else None}
    return out


def _default_paths() -> Tuple[Path, Path]:
    from settings import settings

    output_dir = bt.default_output_dir()
    cache = Path(settings.LOCAL_DATA_ROOT).expanduser() / "lab_caches"
    return Path(output_dir), cache


#: Folder names under ``LOCAL_DATA_ROOT/lab_caches``: the scheduler's bars
#: (the live targets read them) and a rehearsal's own (lr030), kept apart.
SCHEDULER_CACHE_DIRNAME = "scheduler"
REHEARSAL_CACHE_DIRNAME = "rehearsal_cache"


def scheduler_cache_dir() -> Path:
    return _default_paths()[1] / SCHEDULER_CACHE_DIRNAME


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="lab_sleeve_build",
                                description="The paper lab's sleeve builder (eligibility, targets, universe "
                                            "snapshots, replay twin, marks). Places no order.")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--status", action="store_true", help="print eligibility and targets (default)")
    mode.add_argument("--run", action="store_true", help="one builder pass, as the scheduler stage runs it")
    mode.add_argument("--rehearse", type=date.fromisoformat, metavar="YYYY-MM-DD",
                      help="build every arm's target for this signal day into a scratch folder")
    p.add_argument("--dry-run", action="store_true", help="with --run: compute, write and push nothing")
    p.add_argument("--force", action="store_true",
                   help="--run / --rehearse: run the bar store's job outside bulk hours (20:00-04:00 ET on "
                        "weekdays); logged by the usage ledger")
    p.add_argument("--out", type=Path, default=None, help="--rehearse: the scratch folder")
    p.add_argument("--skip-l3", action="store_true", help="--rehearse: leave out L3 and L2 (EDGAR fetches)")
    p.add_argument("--with-l7-l8", action="store_true",
                   help="--rehearse: add L7 and L8 (FMP /earnings, EDGAR facts)")
    p.add_argument("--output-dir", type=Path, default=None)
    p.add_argument("--cache-dir", type=Path, default=None)
    p.add_argument("--db", type=Path, default=None)
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    default_out, caches = _default_paths()
    output_dir = args.output_dir or default_out
    cache_dir = args.cache_dir or caches / SCHEDULER_CACHE_DIRNAME
    studies = Path(output_dir) / "lab_studies"
    if args.rehearse:
        from scripts import lab_scheduler

        # A rehearsal never reads or writes the scheduler's bars cache (lr030).
        cache_dir = args.cache_dir or caches / REHEARSAL_CACHE_DIRNAME

        cand = studies / lab_scheduler.CANDIDATES_FILE
        excl = studies / lab_scheduler.EXCLUSIONS_FILE
        if not cand.exists():
            print(f"{cand} does not exist yet (the scheduler snapshots it on its first pass)", file=sys.stderr)
            return 1
        if not excl.exists():
            excl = bt.DEFAULT_EXCLUDE_FILE
        out = args.out or caches / "rehearsal" / args.rehearse.isoformat()
        summary = rehearse(args.rehearse, out, output_dir=output_dir, cache_dir=cache_dir, candidates=cand,
                           exclusions=excl, db=args.db, skip_l3=args.skip_l3, force=args.force,
                           with_l7_l8=args.with_l7_l8)
        print(json.dumps(summary, indent=2, sort_keys=True, default=str))
        return 0
    if args.run:
        from scripts import lab_scheduler

        sched = lab_scheduler.Scheduler(output_dir=Path(output_dir), cache_dir=Path(cache_dir),
                                        db=args.db, dry_run=args.dry_run,
                                        prune_caches=lab_scheduler.may_prune_caches(args.output_dir, args.cache_dir))
        events = scheduler_stage(sched, force=args.force)
        for e in events:
            print(f"{e.subject}: {e.kind}: {e.detail}" + (f" ({e.path})" if e.path else ""))
        return 1 if any(e.kind == "error" for e in events) else 0
    print(json.dumps(status(Path(output_dir)), indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":  # pragma: no cover
    from scripts._bootstrap import bootstrap

    bootstrap()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    raise SystemExit(main())
