"""pilots/paper_outcomes.py -- realized paper-trade outcomes, per strategy and per module.
=========================================================================================

Closes the paper -> model feedback loop's *measurement* half. Every paper trade the
platform closes is already in ``paper_closed_trades`` (with the entry decision's
``score_components`` in ``paper_entry_snapshots``); this module turns those rows into:

* ``strategies`` -- one row per ``strategy_id`` (the ``main_pipeline`` row also carries an
  optional ``excluded`` count of operator-excluded round trips and ``option_contracts_dropped``,
  left out of every figure): n, win rate, expectancy, hold time,
  a Sharpe proxy and trades/day, tagged by ``family``. A trade is a position ROUND TRIP:
  the partial closes of one position (a participation-capped exit, a trim) merge into one
  trade (``execution.model_trade_policy.merge_round_trips``), so ``n_closed`` is the count
  the freeze, the probe gate and Kelly use, for every strategy;
* ``modules`` -- for each signal module, (a) its own paper sleeve ``module/<name>``
  vs the random-entry control ``module/control_random`` (excess expectancy), and (b)
  an attribution of ``main_pipeline``'s realized pnl to that module's entry score
  (rank IC and top-vs-bottom tercile expectancy);
* ``forward_tests`` -- each SPY-timing forward-test sleeve's realized stats beside the
  latest *backtest* numbers of its strategy (``validation_runs``).

Contract (WS4's API and UI are built against it; do not rename fields)::

    {"generated_at", "since", "min_n": {"stats", "sharpe", "ic"},
     "strategies": [...], "modules": [...], "forward_tests": [...],
     "kelly_pace": {...}}   # sizing/kelly_pace.py; ignores ``since``

Formulas (all ``*_pct`` and ``win_rate`` are FRACTIONS: 0.012 = 1.2%):

* ``win_rate``      = share of measurable trades with ``realized_pnl_pct > 0``.
* ``expectancy_pct`` = mean ``realized_pnl_pct`` of measurable trades.
* ``sharpe_proxy``  = ``mean(r) / std(r, ddof=1) * sqrt(365.25 / mean_hold_days)`` where
  ``r`` is the per-trade ``realized_pnl_pct`` and ``mean_hold_days`` the mean holding
  period (calendar days, floored at 1) of the measurable trades. It is the Sharpe of one
  capital slot holding these trades back to back, so it does NOT grow with the number of
  positions held at once (annualizing by trades-per-year would inflate it by
  ``sqrt(concurrency)``). Still a proxy, NOT a daily-return Sharpe: it ignores cash drag
  and sizing. ``None`` when n < 10, std < 1e-12 or no holding period is known.
* ``trades_per_day`` = (closed entries + open entries) / weekdays (Mon-Fri, ET dates,
  inclusive) between the first and last trade timestamp. Exchange holidays are not
  subtracted. ``None`` below one weekday.
* ``spearman_ic``   = Pearson correlation of average ranks of (module entry points,
  realized_pnl_pct) over ``main_pipeline`` closed trades. Terciles split the trades
  sorted by module points (ties broken by input order) into bottom/top ``n // 3``.

Honesty (CONSTRAINT #4): a metric below its minimum n (``min_n``) is ``None`` with a
``reason`` -- never ``0.0``. A trade whose ``realized_pnl_pct`` is NULL/NaN is counted in
``n_closed`` but excluded from every percentage metric. CONSTRAINT #6: never raises; a
DB failure returns the same shape with empty lists and a top-level ``error``.

Dependency-light by design (no engine imports; guarded by
``tests/test_pilots_strategy_matrix.py``). Reads through ``db_config`` read-only.
"""
from __future__ import annotations

import json
import logging
import math
import statistics
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional, Tuple
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

__all__ = ["compute_paper_outcomes", "MIN_N", "MODULE_SLEEVE_PREFIX", "CONTROL_STRATEGY_ID"]

#: Minimum sample sizes. Below these the metric is None with a reason.
MIN_N: Dict[str, int] = {"stats": 5, "sharpe": 10, "ic": 10}

from execution.rule_arm_ids import RULE_ARM_PREFIX  # noqa: E402  (stdlib-only leaf)

PIPELINE_STRATEGY_ID = "main_pipeline"
MODULE_SLEEVE_PREFIX = "module/"
CONTROL_STRATEGY_ID = "module/control_random"
_MANUAL_IDS = frozenset({"manual trade", "manual"})
_ET = ZoneInfo("America/New_York")
_DEGENERATE_STD = 1e-12


# ---------------------------------------------------------------------------
# small pure helpers
# ---------------------------------------------------------------------------
def _fin(v: Any) -> Optional[float]:
    """A finite float or None (bool and non-numerics rejected)."""
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _parse_ts(v: Any) -> Optional[datetime]:
    """DB timestamps are naive UTC; return an aware UTC datetime or None."""
    if v is None:
        return None
    if isinstance(v, datetime):
        dt = v
    else:
        try:
            dt = datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt is not None else None


def family_of(strategy_id: Optional[str]) -> str:
    """main_pipeline | module_sleeve | rule_arm | forward_test | manual | other."""
    sid = (strategy_id or "").strip()
    if sid == PIPELINE_STRATEGY_ID:
        return "main_pipeline"
    if sid.startswith(MODULE_SLEEVE_PREFIX):
        return "module_sleeve"
    if sid.startswith(RULE_ARM_PREFIX):
        return "rule_arm"
    if sid.lower() in _MANUAL_IDS:
        return "manual"
    try:
        from execution.forward_test_ids import is_forward_test_strategy

        if is_forward_test_strategy(sid):
            return "forward_test"
    except Exception:  # noqa: BLE001 -- classification must never raise
        pass
    return "other"


def _is_excluded(row: Dict[str, Any]) -> bool:
    """True when ``row`` is an operator-excluded main_pipeline trade. The single source of
    truth is ``execution.model_trade_policy.EXCLUDED_TRADES`` (lazy import; the list is
    never duplicated here). Fails open to "not excluded" only if the policy is unimportable."""
    try:
        from execution.model_trade_policy import row_exclusion_reason

        return row_exclusion_reason(row) is not None
    except Exception:  # noqa: BLE001
        return False


def _weekdays_between(a: datetime, b: datetime) -> int:
    """Mon-Fri ET calendar dates from a to b inclusive (0 if b < a)."""
    d0, d1 = a.astimezone(_ET).date(), b.astimezone(_ET).date()
    if d1 < d0:
        return 0
    n, d = 0, d0
    while d <= d1:
        if d.weekday() < 5:
            n += 1
        d += timedelta(days=1)
    return n


def _average_ranks(xs: List[float]) -> List[float]:
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    ranks = [0.0] * len(xs)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        avg = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    return ranks


def _pearson(a: List[float], b: List[float]) -> Optional[float]:
    n = len(a)
    if n < 2:
        return None
    ma, mb = sum(a) / n, sum(b) / n
    va = sum((x - ma) ** 2 for x in a)
    vb = sum((y - mb) ** 2 for y in b)
    if va < _DEGENERATE_STD or vb < _DEGENERATE_STD:
        return None
    cov = sum((x - ma) * (y - mb) for x, y in zip(a, b))
    return cov / math.sqrt(va * vb)


def _spearman(x: List[float], y: List[float]) -> Optional[float]:
    return _pearson(_average_ranks(x), _average_ranks(y))


def hold_annualized_sharpe(pcts: List[float], hold_days: List[float]) -> Tuple[Optional[float], Optional[str]]:
    """``(sharpe_proxy, None)`` or ``(None, why)``: per-trade returns annualized by
    the mean hold (module docstring). Shared with the Strategy Report Card."""
    if not hold_days:
        return None, "sharpe_proxy: no holding period known for the measurable trades"
    if len(pcts) < 2:
        return None, "sharpe_proxy: fewer than two measurable returns"
    sd = statistics.stdev(pcts)
    if not sd >= _DEGENERATE_STD:
        return None, "sharpe_proxy: zero dispersion of trade returns"
    # One slot holding trades back to back: periods/year = 365.25 / mean hold.
    # Independent of how many positions overlap (see module docstring).
    mean_hold = max(1.0, statistics.fmean(hold_days))
    value = statistics.fmean(pcts) / sd * math.sqrt(365.25 / mean_hold)
    if not math.isfinite(value):
        return None, "sharpe_proxy: not finite"
    return value, None


def _strategy_stats(rows: List[Dict[str, Any]], n_open: int, open_entries: List[datetime]) -> Dict[str, Any]:
    """Stats for one strategy's closed rows (+ its open positions)."""
    n_closed = len(rows)
    pcts = [p for p in (_fin(r.get("realized_pnl_pct")) for r in rows) if p is not None]
    n_m = len(pcts)
    reasons: List[str] = []
    if n_m < n_closed:
        reasons.append(f"{n_closed - n_m} closed trade(s) have no measurable realized_pnl_pct and are excluded")

    win_rate = expectancy = median_hold = None
    if n_m >= MIN_N["stats"]:
        win_rate = sum(1 for p in pcts if p > 0) / n_m
        expectancy = sum(pcts) / n_m
        holds = [h for h in (_fin(r.get("holding_period_days")) for r in rows
                             if _fin(r.get("realized_pnl_pct")) is not None) if h is not None]
        median_hold = statistics.median(holds) if holds else None
    else:
        reasons.append(f"n={n_m} < min {MIN_N['stats']} for win rate / expectancy / hold time")

    entries = [t for t in (_parse_ts(r.get("entry_ts")) for r in rows) if t is not None] + list(open_entries)
    exits = [t for t in (_parse_ts(r.get("exit_ts")) for r in rows) if t is not None]
    first = min(entries) if entries else None
    last_candidates = exits + entries
    last = max(last_candidates) if last_candidates else None

    trades_per_day = None
    if first is not None and last is not None:
        sessions = _weekdays_between(first, last)
        if sessions >= 1:
            trades_per_day = (n_closed + n_open) / sessions
        else:
            reasons.append("trades_per_day: less than one session of history")

    sharpe = None
    if n_m < MIN_N["sharpe"]:
        reasons.append(f"n={n_m} < min {MIN_N['sharpe']} for sharpe_proxy")
    else:
        sharpe, why = hold_annualized_sharpe(pcts, _measured_hold_days(rows))
        if why:
            reasons.append(why)

    pnls = [p for p in (_fin(r.get("realized_pnl")) for r in rows) if p is not None]
    return {
        "n_closed": n_closed,
        "n_open": n_open,
        "win_rate": win_rate,
        "expectancy_pct": expectancy,
        "median_hold_days": median_hold,
        "sharpe_proxy": sharpe,
        "trades_per_day": trades_per_day,
        "total_realized_pnl": sum(pnls) if pnls else None,
        "first_trade": _iso(first),
        "last_trade": _iso(last),
        "reason": "; ".join(reasons) if reasons else None,
    }


def _measured_hold_days(rows: List[Dict[str, Any]]) -> List[float]:
    """Holding period (calendar days) of each trade with a measurable return.

    Uses ``holding_period_days`` when finite, else entry -> exit; trades with
    neither are left out rather than given a guessed hold (CONSTRAINT #4)."""
    out: List[float] = []
    for r in rows:
        if _fin(r.get("realized_pnl_pct")) is None:
            continue
        h = _fin(r.get("holding_period_days"))
        if h is None:
            a, b = _parse_ts(r.get("entry_ts")), _parse_ts(r.get("exit_ts"))
            if a is not None and b is not None and b >= a:
                h = (b - a).total_seconds() / 86400.0
        if h is not None and h >= 0:
            out.append(h)
    return out


def _score_components(raw: Any) -> Dict[str, float]:
    """``key_indicators_json`` -> {module: finite points}; {} on any problem."""
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
        comps = data.get("score_components") if isinstance(data, dict) else None
        if not isinstance(comps, dict):
            return {}
        return {str(k): f for k, f in ((k, _fin(v)) for k, v in comps.items()) if f is not None}
    except Exception:  # noqa: BLE001
        return {}


def _attribution(module: str, pairs: List[Tuple[float, float]]) -> Dict[str, Any]:
    """pairs = [(module entry points, realized_pnl_pct)] for main_pipeline trades."""
    n = len(pairs)
    out: Dict[str, Any] = {
        "n": n, "spearman_ic": None,
        "top_tercile_expectancy_pct": None, "bottom_tercile_expectancy_pct": None, "reason": None,
    }
    if n < MIN_N["ic"]:
        out["reason"] = f"n={n} < min {MIN_N['ic']} main_pipeline trades with this module's score"
        return out
    xs = [p[0] for p in pairs]
    ys = [p[1] for p in pairs]
    out["spearman_ic"] = _spearman(xs, ys)
    if out["spearman_ic"] is None:
        out["reason"] = "module score or realized return is constant across trades; rank IC undefined"
    k = n // 3
    if max(xs) - min(xs) < _DEGENERATE_STD:
        out["reason"] = "module score is constant across trades; rank IC and terciles undefined"
        k = 0  # tercile order would be arbitrary tie-breaking, not a measurement
    if k >= 1:
        ordered = sorted(range(n), key=lambda i: xs[i])
        bottom = [ys[i] for i in ordered[:k]]
        top = [ys[i] for i in ordered[-k:]]
        out["bottom_tercile_expectancy_pct"] = sum(bottom) / len(bottom)
        out["top_tercile_expectancy_pct"] = sum(top) / len(top)
    return out


# ---------------------------------------------------------------------------
# DB reads
# ---------------------------------------------------------------------------
SLEEVES_UNREADABLE_REASON = "paper-sleeves ledger unreadable"
_SLEEVE_FAMILIES = ("module_sleeve", "rule_arm", "forward_test")


def _withhold_sleeve_rows(out: Dict[str, Any], reason: str) -> None:
    """Mark every sleeve row (and module sleeve block) unavailable: its figures
    would undercount without the sleeves ledger (CONSTRAINT #4); main_pipeline
    and the other families stay as measured."""
    for row in out.get("strategies", []):
        if row.get("family") in _SLEEVE_FAMILIES:
            for k in ("n_closed", "n_open", "win_rate", "expectancy_pct", "median_hold_days", "sharpe_proxy",
                      "trades_per_day", "total_realized_pnl", "first_trade", "last_trade",
                      # Counts and labels derived from the same (main-only,
                      # undercounting) rows: a partial count must not read as real.
                      "n_closed_total", "n_withheld", "basis", "as_of_cutoff", "ledgers", "n_open_main"):
                if k in row:
                    row[k] = None
            row["reason"] = reason
    for row in out.get("forward_tests", []):
        for k in ("n_closed", "win_rate", "expectancy_pct", "sharpe_proxy"):
            row[k] = None
        row["reason"] = reason
    for mod in out.get("modules", []):
        sl = mod.get("sleeve")
        if sl is not None:
            for k in ("n_closed", "win_rate", "expectancy_pct", "excess_vs_control_pct",
                      "n_closed_total", "n_withheld", "control_n_withheld", "basis", "as_of_cutoff"):
                if k in sl:
                    sl[k] = None
            sl["reason"] = reason
    out["sleeves_unavailable"] = reason


def _read_all(db_url: Optional[str], since_naive: Optional[str]):
    """The main paper ledger's rows; with the default database (``db_url``
    None) the paper-sleeves ledger's sleeve rows too, each row tagged
    ``ledger``. From the paper-sleeves switch a sleeve's trades close on both
    ledgers (legacy on main, new on the sleeves ledger); main_pipeline is on
    main only. A sleeves ledger that must be read but cannot be raises (the
    caller reports the error, never a main-only undercount)."""
    sleeves_error: Optional[str] = None
    closed, opened, snaps, valid, unreadable = _read_one(db_url, since_naive, main=True)
    for r in closed:
        r["ledger"] = "main"
    for r in opened:
        r["ledger"] = "main"
    if _is_main_default(db_url):
        from execution.paper_sleeves_ledger import sleeves_reader_url

        # A sleeves read that fails must not blank main_pipeline's stats (main
        # is already read): report it so only the sleeve rows are withheld.
        try:
            s_url = sleeves_reader_url()
            if s_url is not None:
                s_closed, s_opened, _s, _v, s_unreadable = _read_one(s_url, since_naive, main=False)
                closed += [dict(r, ledger="sleeves") for r in s_closed
                           if r.get("strategy_id") != PIPELINE_STRATEGY_ID]
                opened += [dict(r, ledger="sleeves") for r in s_opened
                           if r.get("strategy_id") != PIPELINE_STRATEGY_ID]
                unreadable = unreadable or s_unreadable
        except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
            logger.warning("paper outcomes: sleeves ledger unreadable: %s", exc)
            sleeves_error = f"{SLEEVES_UNREADABLE_REASON} ({type(exc).__name__})"
    return closed, opened, snaps, valid, unreadable, sleeves_error


def _is_main_default(db_url: Optional[str]) -> bool:
    """Whether ``db_url`` is the main paper ledger (None, or the URL the paper
    store resolves): only then is the sleeves ledger its companion."""
    try:
        from execution.paper_sleeves_ledger import is_main_database

        return is_main_database(db_url)
    except Exception:  # noqa: BLE001 -- an explicit other database: main only
        return db_url is None


def _read_one(db_url: Optional[str], since_naive: Optional[str], *, main: bool):
    from sqlalchemy import inspect, text

    from db_config import create_readonly_db_engine

    engine = create_readonly_db_engine(db_url)
    try:
        insp = inspect(engine)
        exclusions_unreadable = False
        closed: List[Dict[str, Any]] = []
        opened: List[Dict[str, Any]] = []
        snaps: Dict[str, Any] = {}
        valid: List[Dict[str, Any]] = []
        with engine.connect() as conn:
            if insp.has_table("paper_closed_trades"):
                # side / qty / entry_price / partial_close: the round-trip merge
                # (_round_trips) needs them; each only when the column exists
                # (a read-only DB on an older schema has no partial_close).
                pct_cols = {c["name"] for c in insp.get_columns("paper_closed_trades")}
                extra = "".join(f", {c}" for c in ("side", "qty", "entry_price", "exit_price", "partial_close")
                                if c in pct_cols)
                sql = ("SELECT trade_id, strategy_id, symbol, entry_ts, exit_ts, realized_pnl, realized_pnl_pct, "
                       f"holding_period_days, close_reason, entry_snapshot_id{extra} "  # nosec B608 -- fixed names
                       "FROM paper_closed_trades")
                # No SQL ``since`` cut here: a window would split a position's
                # round trip (its early partial closes before ``since``, the
                # final close after), so the merge and the exclusion spread
                # would see only part of it. ``_build`` applies ``since`` to
                # the merged round trips' final exit instead (batch review #5).
                closed = [dict(r._mapping) for r in conn.execute(text(sql))]
                # Unresolved unverified closes (model_trade_policy): excluded
                # like EXCLUDED_TRADES. Unreadable -> counted and disclosed
                # (``exclusions_unreadable``), the EXCLUSIONS_UNREADABLE pattern.
                from execution.model_trade_policy import UnverifiedMarkersUnreadable, read_unverified_closes

                try:
                    unverified = read_unverified_closes(conn, key="paper") if closed else {}
                except UnverifiedMarkersUnreadable as exc:
                    logger.warning("paper_outcomes: unverified-close markers unreadable (%s)", exc)
                    unverified, exclusions_unreadable = {}, True
                for r in closed:
                    if r.get("trade_id") in unverified:
                        r["unverified_reason"] = unverified[r["trade_id"]]
            if insp.has_table("paper_positions"):
                # Only positions still held: a flat (qty 0) row is a closed position
                # and must not count toward n_open / trades_per_day / first_trade.
                pos_cols = {c["name"] for c in insp.get_columns("paper_positions")}
                where: List[str] = ["ABS(qty) > 1e-9"] if "qty" in pos_cols else []
                params: Dict[str, Any] = {}
                if since_naive:
                    where.append("entry_ts >= :since")
                    params["since"] = since_naive
                sql = "SELECT strategy_id, symbol, entry_ts FROM paper_positions"
                if where:
                    sql += " WHERE " + " AND ".join(where)
                opened = [dict(r._mapping) for r in conn.execute(text(sql), params)]
            if main and insp.has_table("paper_entry_snapshots"):
                snaps = {
                    r[0]: r[1]
                    for r in conn.execute(text(
                        "SELECT snapshot_id, key_indicators_json FROM paper_entry_snapshots "
                        "WHERE strategy_id = :sid"), {"sid": PIPELINE_STRATEGY_ID})
                }
            if main and insp.has_table("validation_runs"):
                # Latest run per strategy only: the table only grows and summary_json
                # blobs are large, so never pull the whole history per call.
                valid = [dict(r._mapping) for r in conn.execute(text(
                    "SELECT v.strategy_id, v.recorded_at, v.sharpe, v.summary_json "
                    "FROM validation_runs v JOIN ("
                    "  SELECT strategy_id, MAX(recorded_at) AS mx FROM validation_runs "
                    "  GROUP BY strategy_id) m "
                    "ON v.strategy_id = m.strategy_id AND v.recorded_at = m.mx "
                    "ORDER BY v.recorded_at DESC"))]
        return closed, opened, snaps, valid, exclusions_unreadable
    finally:
        engine.dispose()


def _latest_backtests(valid_rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, Optional[float]]]:
    out: Dict[str, Dict[str, Optional[float]]] = {}
    for r in valid_rows:  # newest first
        sid = r.get("strategy_id")
        if not sid or sid in out:
            continue
        win = None
        try:
            blob = json.loads(r["summary_json"]) if r.get("summary_json") else {}
            if isinstance(blob, dict):
                win = _fin(blob.get("win_rate"))
        except (TypeError, ValueError):
            win = None
        out[sid] = {"sharpe": _fin(r.get("sharpe")), "win_rate": win}
    return out


def _empty(since: Optional[str], error: Optional[str] = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "since": since,
        "min_n": dict(MIN_N),
        "strategies": [],
        "modules": [],
        "forward_tests": [],
    }
    if error is not None:
        out["error"] = error
    return out


# ---------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------
def compute_paper_outcomes(since: Optional[str] = None, db_url: Optional[str] = None,
                           *, include_kelly_pace: bool = True, blind_m1: bool = False) -> Dict[str, Any]:
    """Realized paper outcomes (see module docstring), plus ``kelly_pace`` unless
    ``include_kelly_pace`` is False (the dynamic weights' per-cycle paper loader
    does not need it). Never raises.

    ``blind_m1`` (every operator-facing API caller passes True; the dynamic
    weights' machine input keeps the default False, operator 2026-11-27): until
    M1's read is frozen, every module sleeve's figures (control included) are
    computed only over round trips entered on or before the cutoff
    (``execution.module_sleeve_study.blinding``), and the payload carries an
    ``m1_blinding`` label block. Withheld trips are counted (``n_withheld``,
    ``n_closed_total``), never measured. A failed state check fails closed
    (blinded)."""
    blind: Optional[Dict[str, Any]] = None
    if blind_m1:
        blind = _m1_blinding()
    try:
        since_naive: Optional[str] = None
        if since:
            dt = _parse_ts(since)
            if dt is None:
                return _empty(since, f"invalid since {since!r} (expected an ISO date or datetime)")
            since_naive = dt.replace(tzinfo=None).isoformat(sep=" ")
        closed, opened, snaps, valid, exclusions_unreadable, sleeves_error = _read_all(db_url, since_naive)
        out = _build(since, closed, opened, snaps, valid, blind=blind)
        if sleeves_error:
            _withhold_sleeve_rows(out, sleeves_error)
        if exclusions_unreadable:
            out["exclusions_unreadable"] = True
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.warning("compute_paper_outcomes failed: %s", exc)
        out = _empty(since, f"{type(exc).__name__}: {exc}"[:300])
    if blind is not None:
        out["m1_blinding"] = blind
    if include_kelly_pace:
        out["kelly_pace"] = _kelly_pace()
    return out


def _m1_blinding() -> Dict[str, Any]:
    """M1's blinding block (``execution.module_sleeve_study.blinding``); any
    failure fails closed: blinded, with the reason."""
    try:
        from execution.module_sleeve_study import blinding

        return blinding()
    except Exception as exc:  # noqa: BLE001 -- fail closed
        return {"blinded": True, "basis": "seen_before_m1", "as_of_cutoff": "2026-11-27",
                "m1_read_state": "frozen_unreadable", "detail": f"{type(exc).__name__}: {exc}"[:300],
                "note": "M1 blinding state unreadable: module-sleeve outcomes are shown on trips entered "
                        "on or before 2026-11-27 only."}


def _blind_module_trips(by_closed: Dict[str, List[Dict[str, Any]]],
                        blind: Optional[Mapping[str, Any]]) -> Dict[str, Dict[str, int]]:
    """Drop, in place, every module sleeve round trip whose outcome M1 hides
    (``withhold``); returns ``{sid: {"total", "withheld"}}`` for each module sleeve."""
    counts: Dict[str, Dict[str, int]] = {}
    if blind is None or not blind.get("blinded"):
        return counts
    from execution.module_sleeve_study import is_blinded_strategy, withhold

    for sid in list(by_closed):
        if not is_blinded_strategy(sid):
            continue
        rows = by_closed[sid]
        kept = [r for r in rows if not withhold(sid, r.get("entry_ts"), blind)]
        counts[sid] = {"total": len(rows), "withheld": len(rows) - len(kept)}
        by_closed[sid] = kept
    return counts


def _kelly_pace() -> Dict[str, Any]:
    """The Kelly sample's pace and projected fill date (``sizing/kelly_pace.py``,
    backlog F5). Lazy import: it reads the transactions ``trades`` ledger Kelly
    reads (pandas), not the paper ledgers above, and ignores ``since`` (the Kelly
    sample has its own start, ``KELLY_SAMPLE_START_DATE``). Never raises."""
    try:
        from sizing.kelly_pace import collect_kelly_pace

        return collect_kelly_pace()
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        return {"status": "unavailable", "reason": f"{type(exc).__name__}: {exc}"[:300],
                "projected_date": None, "trades_per_week": None, "n_sample": None,
                "trades_needed": None, "kelly_min_trades": None}


def _pipeline_excluded_flags(rows: List[Dict[str, Any]]) -> List[bool]:
    """Per main_pipeline row, operator-excluded -- per position round trip
    (``execution.model_trade_policy.excluded_round_trip_flags``, the freeze
    count's and Kelly's rule). Falls back to the per-row check if the
    round-trip rule cannot run."""
    try:
        from execution.model_trade_policy import excluded_round_trip_flags

        return excluded_round_trip_flags(rows, strategy_key="strategy_id")
    except Exception as exc:  # noqa: BLE001 -- degrade to the per-row rule, never raise
        logger.warning("paper_outcomes: round-trip exclusion unavailable (%s); per-row rule used", exc)
        return [_is_excluded(r) for r in rows]


def _round_trips(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """``rows`` with each multi-fill position round trip (the partial closes of
    one position, e.g. a participation-capped exit spread over cycles) merged
    into ONE trade, as the freeze count, the probe gate and Kelly count it
    (``execution.model_trade_policy.merge_round_trips``). Rows come back
    unchanged when nothing merges or the merge cannot run."""
    try:
        from execution.model_trade_policy import merge_round_trips

        ledgers = {str(r.get("ledger") or "main") for r in rows}
        if len(ledgers) <= 1:
            return merge_round_trips(rows, strategy_key="strategy_id", qty_key="qty")
        # A position never moves between ledgers: merge within each ledger.
        out: List[Dict[str, Any]] = []
        for lg in sorted(ledgers, key=lambda x: (x != "main", x)):
            out += merge_round_trips([r for r in rows if str(r.get("ledger") or "main") == lg],
                                     strategy_key="strategy_id", qty_key="qty")
        return out
    except Exception as exc:  # noqa: BLE001 -- unmerged rows, never raise
        logger.warning("paper_outcomes: round-trip merge unavailable (%s)", exc)
        return rows


def _label_blinded(st: Dict[str, Any], counts: Mapping[str, int], blind: Optional[Mapping[str, Any]]) -> None:
    """Label a blinded module sleeve's stats: every figure is over the seen trips."""
    st["basis"] = (blind or {}).get("basis") or "seen_before_m1"
    st["as_of_cutoff"] = (blind or {}).get("as_of_cutoff")
    st["n_closed_total"] = int(counts["total"])
    st["n_withheld"] = int(counts["withheld"])
    if counts["withheld"]:
        note = (f"{counts['withheld']} later round trip(s) withheld until M1's read is frozen; "
                f"figures are over trips entered on or before {st['as_of_cutoff']} (already seen)")
        st["reason"] = f"{st['reason']}; {note}" if st.get("reason") else note


def _is_option_row(row: Dict[str, Any]) -> bool:
    sym = str(row.get("symbol") or "")
    return " " in sym and "$" in sym  # == execution.model_trade_policy._is_option_symbol


def _build(since, closed, opened, snaps, valid, blind: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    raw: Dict[str, List[Dict[str, Any]]] = {}
    for r in closed:
        raw.setdefault(str(r.get("strategy_id") or "untagged"), []).append(r)
    # main_pipeline counts what the track record (freeze) counts: no option
    # contracts, operator exclusions per round trip, one row per round trip.
    # ``since`` keeps the round trips whose FINAL close is at or after it,
    # applied after the merge so a window never splits a round trip (an
    # excluded trade's later closes would otherwise be counted). A close with
    # no parseable exit time is outside every window, as the SQL cut was.
    cut = _parse_ts(since) if since else None

    def _in_window(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if cut is None:
            return rows
        return [r for r in rows if (t := _parse_ts(r.get("exit_ts"))) is not None and t >= cut]

    excluded = options_dropped = 0
    pipe = raw.get(PIPELINE_STRATEGY_ID)
    if pipe:
        options_dropped = len(_in_window([r for r in pipe if _is_option_row(r)]))
        pipe = [r for r in pipe if not _is_option_row(r)]
        flags = _pipeline_excluded_flags(pipe)
        excluded = len(_in_window(_round_trips([r for r, f in zip(pipe, flags) if f])))
        raw[PIPELINE_STRATEGY_ID] = [r for r, f in zip(pipe, flags) if not f]
    by_closed: Dict[str, List[Dict[str, Any]]] = {
        sid: kept for sid, rows in raw.items() if (kept := _in_window(_round_trips(rows)))
    }
    # M1 blinding (operator answer 5): module sleeves keep only the round trips
    # entered by the cutoff; a sleeve whose trips are all withheld still gets a row.
    blind_counts = _blind_module_trips(by_closed, blind)
    open_counts: Dict[str, int] = {}
    open_entries: Dict[str, List[datetime]] = {}
    for r in opened:
        sid = str(r.get("strategy_id") or "untagged")
        open_counts[sid] = open_counts.get(sid, 0) + 1
        t = _parse_ts(r.get("entry_ts"))
        if t is not None:
            open_entries.setdefault(sid, []).append(t)

    stats: Dict[str, Dict[str, Any]] = {}
    for sid in sorted(set(by_closed) | set(open_counts) | set(blind_counts)):
        stats[sid] = _strategy_stats(by_closed.get(sid, []), open_counts.get(sid, 0), open_entries.get(sid, []))
        if sid in blind_counts:
            _label_blinded(stats[sid], blind_counts[sid], blind)
    # Which ledgers hold each strategy's rows (the paper-sleeves switch puts a
    # sleeve's new trades on the sleeves ledger; legacy ones stay on main),
    # and its positions still open on main (a sleeve's legacy tail).
    seen_ledgers: Dict[str, set] = {}
    open_main: Dict[str, int] = {}
    for r in list(closed) + list(opened):
        seen_ledgers.setdefault(str(r.get("strategy_id") or "untagged"), set()).add(
            str(r.get("ledger") or "main"))
    for r in opened:
        if str(r.get("ledger") or "main") == "main":
            sid = str(r.get("strategy_id") or "untagged")
            open_main[sid] = open_main.get(sid, 0) + 1
    for st_sid, st in stats.items():
        st["ledgers"] = sorted(seen_ledgers.get(st_sid) or {"main"}, key=lambda x: (x != "main", x))
        st["n_open_main"] = open_main.get(st_sid, 0)
    strategies = [
        {"strategy_id": sid, "family": family_of(sid), **st}
        for sid, st in sorted(stats.items(), key=lambda kv: (-kv[1]["n_closed"], kv[0]))
    ]
    if excluded or options_dropped:
        # Operator-ruled-out trades (execution/model_trade_policy.py::EXCLUDED_TRADES, the
        # same table the freeze count and Kelly use), counted per round trip, and option
        # contracts (never model evidence): reported, never counted.
        row = next((x for x in strategies if x["strategy_id"] == PIPELINE_STRATEGY_ID), None)
        if row is None:
            row = {"strategy_id": PIPELINE_STRATEGY_ID, "family": "main_pipeline",
                   **_strategy_stats([], open_counts.get(PIPELINE_STRATEGY_ID, 0),
                                     open_entries.get(PIPELINE_STRATEGY_ID, []))}
            strategies.append(row)
        if excluded:
            row["excluded"] = excluded
        if options_dropped:
            row["option_contracts_dropped"] = options_dropped

    # ---- module attribution on main_pipeline closed trades -----------------
    per_module: Dict[str, List[Tuple[float, float]]] = {}
    for r in by_closed.get(PIPELINE_STRATEGY_ID, []):
        pct = _fin(r.get("realized_pnl_pct"))
        sid = r.get("entry_snapshot_id")
        if pct is None or not sid or sid not in snaps:
            continue
        for module, pts in _score_components(snaps[sid]).items():
            per_module.setdefault(module, []).append((pts, pct))

    sleeve_modules = {
        sid[len(MODULE_SLEEVE_PREFIX):] for sid in stats
        if sid.startswith(MODULE_SLEEVE_PREFIX) and sid != CONTROL_STRATEGY_ID
    }
    control = stats.get(CONTROL_STRATEGY_ID)
    modules = []
    for module in sorted(set(per_module) | sleeve_modules):
        sleeve = None
        sid = MODULE_SLEEVE_PREFIX + module
        if sid in stats:
            st = stats[sid]
            reason = None
            excess = None
            if st["expectancy_pct"] is None:
                reason = f"sleeve n={st['n_closed']} below min {MIN_N['stats']}"
            elif control is None or control["expectancy_pct"] is None:
                n_c = 0 if control is None else control["n_closed"]
                reason = f"no usable control: {CONTROL_STRATEGY_ID} n={n_c} (min {MIN_N['stats']})"
            else:
                excess = st["expectancy_pct"] - control["expectancy_pct"]
            sleeve = {
                "strategy_id": sid, "n_closed": st["n_closed"], "win_rate": st["win_rate"],
                "expectancy_pct": st["expectancy_pct"], "excess_vs_control_pct": excess, "reason": reason,
            }
            if "basis" in st:
                sleeve.update(basis=st["basis"], as_of_cutoff=st["as_of_cutoff"],
                              n_closed_total=st["n_closed_total"], n_withheld=st["n_withheld"])
                if control is not None and control.get("n_withheld"):
                    sleeve["control_n_withheld"] = control["n_withheld"]
        modules.append({
            "module": module,
            "sleeve": sleeve,
            "pipeline_attribution": _attribution(module, per_module.get(module, [])),
        })

    # ---- forward tests vs backtest ------------------------------------------
    backtests = _latest_backtests(valid)
    try:
        from execution.forward_test_ids import FORWARD_TEST_LABELS, sleeve_label

        label_to_key = {v: k for k, v in FORWARD_TEST_LABELS.items()}
    except Exception:  # noqa: BLE001
        label_to_key, sleeve_label = {}, (lambda _s: None)
    forward = []
    for sid, st in sorted(stats.items()):
        label = sleeve_label(sid)
        if label is None:
            continue
        key = label_to_key.get(label)
        bt = backtests.get(key) if key else None
        reasons = [st["reason"]] if st["reason"] else []
        if bt is None:
            reasons.append(f"no validation_runs row for strategy {key!r}")
        else:
            reasons.append("backtest figures are strategy-level (best variant), not this variant's")
            if bt["win_rate"] is None:
                reasons.append("validation history records no win rate")
        forward.append({
            "strategy_id": sid, "n_closed": st["n_closed"], "win_rate": st["win_rate"],
            "expectancy_pct": st["expectancy_pct"], "sharpe_proxy": st["sharpe_proxy"],
            "backtest_sharpe": None if bt is None else bt["sharpe"],
            "backtest_win_rate": None if bt is None else bt["win_rate"],
            "reason": "; ".join(reasons) if reasons else None,
        })

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "since": since,
        "min_n": dict(MIN_N),
        "strategies": strategies,
        "modules": modules,
        "forward_tests": forward,
    }
