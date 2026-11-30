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
Bars come from FMP only (``scripts/lab_backtest.py::fmp_fetch_bars``, the shared
client and its rate limiter), cached under ``LOCAL_DATA_ROOT/lab_caches/scheduler``
with the reads' cache names. Nothing here fetches anything until a sleeve trades.

``--rehearse YYYY-MM-DD`` builds every C1 arm's target for that signal day into a
scratch folder (default ``LOCAL_DATA_ROOT/lab_caches/rehearsal/<date>``),
ignoring eligibility, and writes nothing under ``OUTPUT_DIR/lab_sleeves``.

Usage::

    python scripts/lab_sleeve_build.py --status
    python scripts/lab_sleeve_build.py --run [--dry-run]
    python scripts/lab_sleeve_build.py --rehearse 2026-11-30 [--out DIR] [--skip-l3]
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd  # noqa: E402

from execution import lab_eligibility as le  # noqa: E402
from execution import lab_files  # noqa: E402
from scripts import lab_backtest as bt  # noqa: E402

logger = logging.getLogger("lab_sleeve_build")

_ET = ZoneInfo("America/New_York")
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
}


@dataclass(frozen=True)
class ArmSpec:
    family: str
    key: str          # the schedule key in the family's result
    cadence: str      # monthly | weekly | quarterly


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
}

# --- L2 (ML ranker; operator OK 2026-11-30), appended so the entries above stay
# untouched. Its family refits the walk-forward models from the from2009 bars
# (validation/lab_ml_ranker.py), the same function the read runs.
FAMILIES["l2"] = ("l2", "from2009")
ARMS["lab/l2_ml_ranker/blend"] = ArmSpec("l2", "blend", "monthly")
ARMS["lab/l2_ml_ranker/gbm"] = ArmSpec("l2", "gbm", "monthly")
# --- end L2

Schedule = Dict[pd.Timestamp, Dict[str, float]]
#: L3's extra inputs for the names ever in its universe: (EDGAR facts, fundamentals rows, sector map).
L3Loader = Callable[[Sequence[str]], Tuple[Dict[str, pd.DataFrame], Dict[str, pd.DataFrame], Dict[str, str]]]


# ---------------------------------------------------------------------------
# The schedules: the backtest's own builders (pure; no network, no files)
# ---------------------------------------------------------------------------

def family_schedules(family: str, data: Dict[str, Any], exclusions: Iterable[str], exclusions_sha: Optional[str],
                     cost_model: Any, *, extra_sessions: Sequence[Any] = (), vix: Optional[pd.Series] = None,
                     l3_loader: Optional[L3Loader] = None, l2_loader: Optional[L3Loader] = None,
                     l2_params: Any = None) -> Dict[str, Any]:
    """One family's schedules (fill day -> target weights), its calendar, its
    universe and each signal day's ``UniverseResult``, built by the same
    functions ``scripts/lab_backtest.py`` uses for the frozen reads."""
    from validation import lab_books, lab_price_books, lab_quality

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
    elif family == "price":
        u = bt.price_universe(data, exclusions, exclusions_sha, extra_sessions=extra_sessions, results_out=results)
        cal = u["calendar"]
        closes = data["adj_close"].reindex(cal)
        schedules = {
            "losers": lab_price_books.l5_schedules(closes, u["universe"])["losers"],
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
    }
    ud = universe_date_for(fam["universe"], signal_day)
    rec["universe_date"] = ud.date().isoformat() if ud is not None else None
    rec["universe_symbols_sha256"] = universe_sha
    if sleeve_id == "lab/l1_momentum/managed":
        row = next((e for e in fam["extras"].get("exposure_log", [])
                    if e.get("signal_day") == rec["signal_day"]), None)
        rec["exposure_log"] = row
    return rec


def same_weights(a: Mapping[str, Any], b: Mapping[str, Any], tol: float = 1e-9) -> bool:
    if set(a) != set(b):
        return False
    return all(abs(float(a[k]) - float(b[k])) <= tol for k in a)


def universe_snapshot(result: Any, *, signal_day: pd.Timestamp, data_end: str,
                      candidates_sha: Optional[str]) -> Dict[str, Any]:
    payload = result.to_snapshot()
    payload["source"] = ("FMP non-split-adjusted bars through lab_books.pit_universe -> "
                         "scripts/build_lab_universe.py::select_universe (lab_README 2026-11-27, operator "
                         "answer 2: the backtest's monthly point-in-time rule)")
    payload["signal_day"] = signal_day.date().isoformat()
    payload["bars_end"] = data_end
    payload["candidates_sha256"] = candidates_sha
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


# ---------------------------------------------------------------------------
# The builder
# ---------------------------------------------------------------------------

def sleeves_dir(output_dir: Path) -> Path:
    return Path(output_dir) / SLEEVES_DIRNAME


def target_path(output_dir: Path, sleeve_id: str, signal_day: Any) -> Path:
    _, group, arm = sleeve_id.split("/")
    return sleeves_dir(output_dir) / TARGETS_DIRNAME / group / arm / f"{pd.Timestamp(signal_day).date().isoformat()}.json"


def universe_path(output_dir: Path, signal_day: Any) -> Path:
    return (sleeves_dir(output_dir) / UNIVERSE_DIRNAME
            / f"lab_universe_{pd.Timestamp(signal_day).date().isoformat()}.json")


def read_targets(output_dir: Path, sleeve_id: str) -> Dict[pd.Timestamp, Dict[str, Any]]:
    """``{fill_day: target record}`` from the write-once target files."""
    _, group, arm = sleeve_id.split("/")
    folder = sleeves_dir(output_dir) / TARGETS_DIRNAME / group / arm
    out: Dict[pd.Timestamp, Dict[str, Any]] = {}
    if not folder.is_dir():
        return out
    for p in sorted(folder.glob("*.json")):
        try:
            rec = lab_files.read_json(p)
            out[pd.Timestamp(rec["fill_day"])] = rec
        except Exception as exc:  # noqa: BLE001 -- an unreadable target is never traded
            logger.warning("lab sleeves: target %s unreadable (%s)", p, exc)
    return out


@dataclass
class SleeveBuilder:
    output_dir: Path
    cache_dir: Path
    now_utc: datetime
    candidates_file: Callable[[], Path]
    exclusions_file: Callable[[], Path]
    db: Optional[Path] = None
    fetch: Callable[..., Dict[str, pd.DataFrame]] = bt.fmp_fetch_bars
    facts_fetch: Callable[[str], pd.DataFrame] = bt.edgar_fetch_facts
    sector_of: Optional[Dict[str, str]] = None
    cost_model: Any = None
    is_trading_day: Optional[le.TradingDayFn] = None
    dry_run: bool = False
    open_lab_store: Optional[Callable[..., Any]] = None
    guards_fn: Optional[Callable[[Path], Mapping[str, Any]]] = None
    vix_reader: Optional[Callable[[], pd.Series]] = None
    fundamentals_reader: Optional[Callable[[Sequence[str]], Dict[str, pd.DataFrame]]] = None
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

    # -- plumbing --------------------------------------------------------
    def __post_init__(self) -> None:
        self.output_dir = Path(self.output_dir)
        self.cache_dir = Path(self.cache_dir)
        if self.is_trading_day is None:
            from shared.market_hours import is_nyse_trading_day

            self.is_trading_day = is_nyse_trading_day
        if self.cost_model is None:
            from execution.cost_model import TieredCostModel

            self.cost_model = TieredCostModel()
        if self.open_lab_store is None:
            from execution import paper_lab_ledger

            self.open_lab_store = paper_lab_ledger.open_lab_store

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

    def _l2_loader(self, end: str) -> L3Loader:
        """L2's inputs for the names ever in its universe: strict EDGAR ratio
        frames (a failed fetch is None, never cached), the fundamentals rows with
        fundamentals rows L3's quality inputs read (read-only) and the sector map."""
        def load(members: Sequence[str]):
            frames = bt.load_symbol_cache(list(members), self.l2_facts_fetch,
                                          self.cache_dir / f"l2_facts_{end}.pkl", kind=bt.L2_FACTS_KIND,
                                          as_of=end, keep=lambda v: v is not None)
            if self.fundamentals_reader is not None:
                fundamentals = self.fundamentals_reader(members)
            else:
                conn = bt.connect_readonly(self.db or bt.default_db_path())
                try:
                    fundamentals = bt.read_l2_fundamentals(conn, members)
                finally:
                    conn.close()
            sector_of = self.sector_of if self.sector_of is not None else bt.default_sector_map()
            return frames, fundamentals, sector_of
        return load

    def load_family(self, family: str, end: date, nxt: date, *, symbols: List[str], exclusions: set,
                    ex_sha: Optional[str]) -> Optional[Dict[str, Any]]:
        """Bars from the family's registered start to ``end`` (the reads' cache
        names) and its schedules. None (with an error event) when the bars do
        not end on ``end``: a missing last bar would make the day before it look
        like a month end."""
        study, cache_family = FAMILIES[family]
        e = end.isoformat()
        data = bt.load_bars(symbols, bt.DEFAULT_STARTS[study], e, self.fetch,
                            self.cache_dir / f"{cache_family}_bars_{e}.pkl", match_end=True)
        for col in ("adj_close", "raw_close"):
            frame = data.get(col)
            last = (frame[CALENDAR_SYMBOL].dropna().index.max()
                    if isinstance(frame, pd.DataFrame) and CALENDAR_SYMBOL in frame.columns else None)
            if last is None or pd.Timestamp(last).date() != end:
                self.emit("error", family, f"SPY's {col} bars end {last}, not {e}: no targets built; "
                                           "retried next pass")
                return None
        vix = self._vix() if family == "l1" else None
        if family == "l2" and self.l2_require_pin and not self._l2_version_ok():
            return None
        fam = family_schedules(family, data, exclusions, ex_sha, self.cost_model, extra_sessions=[nxt], vix=vix,
                               l3_loader=self._l3_loader(e, symbols) if family == "l3" else None,
                               l2_loader=self._l2_loader(e) if family == "l2" else None, l2_params=self.l2_params)
        fam["data_end"] = e
        if family == "l2" and self.l2_record_fits and not self.dry_run and not self._l2_record(fam):
            return None
        return fam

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
                    fam = self.load_family(family, pinned, nxt, symbols=symbols, exclusions=exclusions,
                                           ex_sha=ex_sha)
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
        cal = fam["calendar"]
        limit = pd.Timestamp(nxt)
        written: List[str] = []
        snap_sha: Dict[pd.Timestamp, str] = {}
        first_fill = min(pd.Timestamp(ts.start) for ts in trading.values())
        for s, result in sorted(fam["results"].items()):
            pos = cal.get_loc(s)
            if pos + 1 >= len(cal) or pd.Timestamp(cal[pos + 1]) < first_fill:
                continue
            snap = universe_snapshot(result, signal_day=s, data_end=fam["data_end"], candidates_sha=candidates_sha)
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
                rec["written_late"] = f.date() <= pd.Timestamp(fam["data_end"]).date()
                rec["created_at"] = self.now_utc.isoformat()
                if not self.dry_run and lab_files.write_once_json(path, rec):
                    written.append(f"{sid} ({rec['n_names']} names, fill {rec['fill_day']}"
                                   f"{', late' if rec['written_late'] else ''})")
        if written:
            self.emit("targets_written", fam["family"], "; ".join(written),
                      sleeves_dir(self.output_dir) / TARGETS_DIRNAME)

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
        data = bt.load_bars(sorted(names), start, e, self.fetch,
                            self.cache_dir / f"lab_sleeves_recent_{e}.pkl", match_end=True)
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
        if not marks_allowed(self.now_utc, nxt):
            self.emit("marks_skipped", "lab", f"the {nxt} session has opened, so the positions are no longer "
                                              f"the {e} closing book; no mark for {e}", push=False)
            return
        if not held_known:
            self.emit("error", "lab", "lab ledger unavailable: open positions unknown, no marks")
            return
        self.write_marks(started, held, raw, pinned, arm_cash)

    def write_marks(self, started: Mapping[str, Any], held: Mapping[str, List[Dict[str, Any]]],
                    raw: pd.DataFrame, pinned: date, arm_cash: float) -> None:
        from execution.forward_test_sleeves import sleeve_income_by_strategy

        store = self.open_lab_store(readonly=True)
        if store is None:
            self.emit("error", "lab", "lab ledger unavailable: no marks")
            return
        try:
            stats = store.closed_trade_stats_by_strategy(list(started))
            income = sleeve_income_by_strategy(store, list(started))
        finally:
            store.release()
        day = pd.Timestamp(pinned)
        rows = []
        for sid in started:
            positions = held.get(sid, [])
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
    from scripts import lab_guards

    return lab_guards.guard_report(output_dir)


# ---------------------------------------------------------------------------
# The scheduler stage
# ---------------------------------------------------------------------------

def scheduler_stage(sched: Any) -> List[le.Event]:
    """Run one builder pass from a ``scripts/lab_scheduler.py::Scheduler``."""
    builder = SleeveBuilder(output_dir=sched.output_dir, cache_dir=sched.cache_dir, now_utc=sched.now_utc,
                            candidates_file=sched.candidates_file, exclusions_file=sched.exclusions_file,
                            db=sched.db, dry_run=sched.dry_run)
    return builder.run()


# ---------------------------------------------------------------------------
# Rehearsal
# ---------------------------------------------------------------------------

def rehearse(signal_day: date, out_dir: Path, *, output_dir: Path, cache_dir: Path,
             candidates: Path, exclusions: Path, fetch: Callable[..., Dict[str, pd.DataFrame]] = bt.fmp_fetch_bars,
             db: Optional[Path] = None, skip_l3: bool = False, cost_model: Any = None,
             is_trading_day: Optional[le.TradingDayFn] = None, vix_reader: Optional[Callable[[], pd.Series]] = None,
             facts_fetch: Callable[[str], pd.DataFrame] = bt.edgar_fetch_facts,
             fundamentals_reader: Optional[Callable[[Sequence[str]], Dict[str, pd.DataFrame]]] = None,
             sector_of: Optional[Dict[str, str]] = None,
             l2_facts_fetch: Optional[Callable[[str], pd.DataFrame]] = None, l2_params: Any = None) -> Dict[str, Any]:
    """Every C1 arm's target for ``signal_day`` (its bars end that day), into
    ``out_dir``; eligibility is ignored. Refuses an ``out_dir`` inside
    ``OUTPUT_DIR/lab_sleeves``."""
    out_dir = Path(out_dir).resolve()
    live = sleeves_dir(output_dir).resolve()
    if out_dir == live or live in out_dir.parents:
        raise ValueError(f"a rehearsal never writes under {live}")
    b = SleeveBuilder(output_dir=out_dir, cache_dir=cache_dir, now_utc=datetime.now(timezone.utc),
                      candidates_file=lambda: candidates, exclusions_file=lambda: exclusions, db=db,
                      fetch=fetch, cost_model=cost_model, is_trading_day=is_trading_day, vix_reader=vix_reader,
                      facts_fetch=facts_fetch, fundamentals_reader=fundamentals_reader, sector_of=sector_of,
                      l2_facts_fetch=l2_facts_fetch or bt.edgar_fetch_l2_facts, l2_params=l2_params,
                      l2_require_pin=False, l2_record_fits=False)
    ok = b.is_trading_day(signal_day)
    if not ok:
        raise ValueError(f"{signal_day} is not an NYSE session")
    nxt = le.next_session(signal_day, b.is_trading_day)
    symbols, excl, ex_sha, cand_sha = b._symbols()
    summary: Dict[str, Any] = {"signal_day": signal_day.isoformat(), "fill_day": nxt.isoformat(),
                               "out_dir": str(out_dir), "arms": {}}
    families = [f for f in ("price", "l1", "l3") if not (f == "l3" and skip_l3)]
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
                                                                         candidates_sha=cand_sha)) + "\n")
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
    p.add_argument("--out", type=Path, default=None, help="--rehearse: the scratch folder")
    p.add_argument("--skip-l3", action="store_true", help="--rehearse: leave out L3 and L2 (EDGAR fetches)")
    p.add_argument("--output-dir", type=Path, default=None)
    p.add_argument("--cache-dir", type=Path, default=None)
    p.add_argument("--db", type=Path, default=None)
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    default_out, caches = _default_paths()
    output_dir = args.output_dir or default_out
    cache_dir = args.cache_dir or caches / "scheduler"
    studies = Path(output_dir) / "lab_studies"
    if args.rehearse:
        from scripts import lab_scheduler

        cand = studies / lab_scheduler.CANDIDATES_FILE
        excl = studies / lab_scheduler.EXCLUSIONS_FILE
        if not cand.exists():
            print(f"{cand} does not exist yet (the scheduler snapshots it on its first pass)", file=sys.stderr)
            return 1
        if not excl.exists():
            excl = bt.DEFAULT_EXCLUDE_FILE
        out = args.out or caches / "rehearsal" / args.rehearse.isoformat()
        summary = rehearse(args.rehearse, out, output_dir=output_dir, cache_dir=cache_dir, candidates=cand,
                           exclusions=excl, db=args.db, skip_l3=args.skip_l3)
        print(json.dumps(summary, indent=2, sort_keys=True, default=str))
        return 0
    if args.run:
        from scripts import lab_scheduler

        sched = lab_scheduler.Scheduler(output_dir=Path(output_dir), cache_dir=Path(cache_dir),
                                        db=args.db, dry_run=args.dry_run)
        events = scheduler_stage(sched)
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
