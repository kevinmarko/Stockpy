"""Memory / timing probe for the forecast-ledger prefetch bulk paths (batch review 22, br007 + br008).

Run it in a CLOUD container only, never on the 16 GB Mac (it builds a ~2.5M-row ledger and loads ~1M rows).

    .venv/bin/python .claude/forecast_bulk_per_symbol_fallback_memory_probe.py build  --db DB
    .venv/bin/python .claude/forecast_bulk_per_symbol_fallback_memory_probe.py degenerate --db DB --out DB2
    .venv/bin/python .claude/forecast_bulk_per_symbol_fallback_memory_probe.py measure --db DB [--markdown]
    .venv/bin/python .claude/forecast_bulk_per_symbol_fallback_memory_probe.py timing  --db DB --degenerate-db DB2

``build``      a seeded, live-shaped ``forecast_errors`` ledger (seven models x four horizons per symbol-day, 5%
               same-day duplicates, completed and pending rows, NULL ``forecast_day`` on a few legacy rows).
``degenerate`` a copy in which ONE tracked symbol carries an overflowing price ratio (what br007 is about).
``measure``    peak RSS above the post-import baseline of each prefetch phase, bulk path vs the old per-symbol
               path, each in a FRESH subprocess (a phase's peak never leaks into the next). The peak is the
               kernel's ``VmHWM`` after resetting it through ``/proc/self/clear_refs`` (Linux only).
``timing``     wall time of ``naive_gate_stats_many`` on the clean ledger vs the degenerate copy.

The read set is whatever the live queries return with the live settings: the gate's lookback is
``effective_lookback_days(180, h, FORECAST_NAIVE_GATE_MIN_OBS=60)`` = 885 / 2653 / 5305 / 7958 days for
h = 10 / 30 / 60 / 90, so for the tracked symbols it reads essentially their whole completed ledger.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import shutil
import sqlite3
import subprocess  # nosec B404 -- fixed argv, the probe's own interpreter
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
AS_OF = datetime(2026, 9, 21, 15, 0, tzinfo=timezone.utc)  # a Monday
HORIZONS = (10, 30, 60, 90)
MODELS = ("arima", "holt_winters", "monte_carlo", "naive", "cnn_lstm", "blend", "gated_blend")
N_TRACKED = 260          # the live prefetch reads the ~260 tracked symbols
N_ALL = 1094             # distinct symbols in the live table
# Calibrated to the live COMPLETED counts, which are what the prefetch reads and what drives memory
# (docs/known_issues/forecast_ledger_prefetch_slow_2026_12.md: 1,229,221 completed rows over 1,094 symbols;
# the 260-symbol read is ~749k rows). A row matures h*1.4+3 days after its forecast day, so a symbol with D days
# of history has ~7.35*(4D-278) completed rows. The total row count ends a little above the live 2,562,382
# because the pending rows cannot be matched at the same time; pending rows are never read.
TRACKED_DAYS = 168       # days of history per tracked symbol  -> ~750k completed rows
OTHER_DAYS = 70          # days per non-tracked symbol (recently discovered names) -> ~480k completed rows
TARGET_ROWS = 2_562_382  # the live table's row count; pending rows pad the ledger up to it
COLS = ("symbol, model_name, horizon_days, forecast_ts, forecast_price, actual_price, squared_error, "
        "forecast_lower, forecast_upper, recorded_at, forecast_day, origin_price, unscorable_reason, "
        "band_scale, actual_price_raw, squared_error_raw")
PHASES = ("gate", "band", "skill10", "skill30", "skill60", "skill90", "prefetch")


def _symbols(n: int) -> list:
    return [f"T{i:04d}" for i in range(n)]


def _rows_for(sym: str, ndays: int, rng: random.Random, pending_only: bool = False):
    price0 = rng.uniform(15, 400)
    p = price0
    for d in range(ndays):
        day_dt = AS_OF - timedelta(days=ndays - d)
        ts_dt = day_dt.replace(hour=14, minute=rng.randint(0, 59), second=rng.randint(0, 59),
                               microsecond=rng.randint(0, 999999))
        ts = ts_dt.isoformat()
        day = ts[:10] if rng.random() > 0.01 else None  # a few legacy NULL forecast_day rows
        p *= math.exp(rng.gauss(0, 0.02))
        for h in HORIZONS:
            matured = (not pending_only) and (day_dt + timedelta(days=h * 7 / 5 + 3)) < AS_OF
            shared = p * math.exp(rng.gauss(0, 0.06))
            for m in MODELS:
                fp = p if m == "naive" else p * math.exp(rng.gauss(0, 0.04))
                ap = (shared if m == "naive" else shared * math.exp(rng.gauss(0, 0.001))) if matured else None
                sq = None if ap is None else (ap - fp) ** 2
                lo, hi, scale = (p * 0.9, p * 1.12, 1.0) if m == "monte_carlo" else (None, None, None)
                yield (sym, m, h, ts, fp, ap, sq, lo, hi, ts, day, fp, None, scale, ap, sq)
                if rng.random() < 0.05:  # same-day duplicate, later timestamp (the collapse keeps the last)
                    ts2 = (ts_dt + timedelta(hours=2)).isoformat()
                    yield (sym, m, h, ts2, fp * 1.01, None if ap is None else ap * 1.002,
                           None if sq is None else sq, lo, hi, ts2, day, fp, None, scale,
                           None if ap is None else ap * 1.002, None if sq is None else sq)


def cmd_build(db: str) -> None:
    sys.path.insert(0, str(REPO))
    from forecasting.forecast_tracker import ForecastTracker
    if os.path.exists(db):
        os.remove(db)
    ForecastTracker(db_path=db)  # creates the schema and the live indexes
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA journal_mode=OFF")
    conn.execute("PRAGMA synchronous=OFF")
    rng = random.Random(20261204)
    total = 0
    sql = f"INSERT INTO forecast_errors ({COLS}) VALUES ({','.join('?' * 16)})"
    for i, sym in enumerate(_symbols(N_ALL)):
        rows = list(_rows_for(sym, TRACKED_DAYS if i < N_TRACKED else OTHER_DAYS, rng))
        conn.executemany(sql, rows)
        total += len(rows)
    # Pending rows (actual_price NULL) pad the table to the live row count: they are never read by the
    # prefetch queries but they make the table, its indexes and the scans live-sized.
    i = 0
    syms = _symbols(N_ALL)
    while total < TARGET_ROWS:
        rows = list(_rows_for(syms[i % N_ALL], 3, rng, pending_only=True))
        conn.executemany(sql, rows)
        total += len(rows)
        i += 1
    conn.commit()
    done = conn.execute("SELECT COUNT(*), COUNT(actual_price), COUNT(DISTINCT symbol) FROM forecast_errors").fetchone()
    conn.close()
    print(json.dumps({"rows": done[0], "completed": done[1], "symbols": done[2],
                      "db_mb": round(os.path.getsize(db) / 1e6)}))


def cmd_degenerate(db: str, out: str) -> None:
    shutil.copyfile(db, out)
    conn = sqlite3.connect(out)
    # A completed h=10 blend row of one tracked symbol whose forecast/actual ratio overflows to inf.
    ids = [r[0] for r in conn.execute(
        """SELECT id FROM forecast_errors WHERE symbol = 'T0007' AND model_name = 'blend'
           AND horizon_days = 10 AND actual_price IS NOT NULL ORDER BY id DESC LIMIT 5""")]
    conn.executemany("UPDATE forecast_errors SET forecast_price = 1e308, actual_price = 1e-300 WHERE id = ?",
                     [(i,) for i in ids])
    conn.commit()
    conn.close()
    print(json.dumps({"degenerate_rows": len(ids), "symbol": "T0007"}))


# ── child process: one phase, one path, one symbol set ────────────────────────

def _vm_kb(field: str) -> int:
    with open("/proc/self/status") as fh:
        for line in fh:
            if line.startswith(field + ":"):
                return int(line.split()[1])
    raise RuntimeError(field)


def _child(db: str, phase: str, path: str, symset: str) -> None:
    sys.path.insert(0, str(REPO))
    import gc

    import forecasting.forecast_tracker as ft
    from forecasting.forecast_tracker import ForecastTracker
    from settings import settings

    syms = _symbols(N_TRACKED if symset == "tracked" else N_ALL)
    tracker = ForecastTracker(db_path=db)
    seen = {"rows": 0}
    real_bulk_rows = tracker._bulk_rows

    def spy(symbols, query, log_failure):
        rows, failed = real_bulk_rows(symbols, query, log_failure)
        seen["rows"] += len(rows)
        return rows, failed

    tracker._bulk_rows = spy
    if path == "old":
        ft._naive_gate_bulk = lambda *a, **k: None  # the pre-#1656 per-symbol gate loop
    win, mobs = int(settings.FORECAST_SKILL_WINDOW_DAYS), int(settings.FORECAST_SKILL_MIN_OBS)
    gate_min_obs = int(settings.FORECAST_NAIVE_GATE_MIN_OBS)

    def gate():
        tracker.naive_gate_stats_many(syms, list(HORIZONS), win, AS_OF, min_obs=gate_min_obs)

    def band():
        tracker.mc_band_calibration_many({s: list(HORIZONS) for s in syms}, as_of=AS_OF)

    def skill(h):
        if path == "new":
            tracker.get_skill_weights_many(syms, h, window_days=win, min_obs=mobs, as_of=AS_OF)
            return
        rows, failed = tracker._skill_rows(syms, h, win, mobs, now=AS_OF)  # the pre-#1656 per-symbol stats
        by_sym: dict = {}
        for r in rows:
            by_sym.setdefault(r[1], []).append(r)
        for s in syms:
            if s not in failed:
                tracker._skill_weights_from_rows(s, by_sym.get(s, []), h, mobs)

    fns = {"gate": gate, "band": band, **{f"skill{h}": (lambda h=h: skill(h)) for h in HORIZONS}}

    def run():
        if phase == "prefetch":  # phase B of ForecastingEngine.prefetch_ledger, in its order
            for name in ("gate", "band", "skill10", "skill30", "skill60", "skill90"):
                fns[name]()
        else:
            fns[phase]()

    gc.collect()
    base_kb = _vm_kb("VmRSS")
    with open("/proc/self/clear_refs", "w") as fh:  # reset VmHWM to the current RSS
        fh.write("5")
    t0 = time.perf_counter()
    run()
    wall = time.perf_counter() - t0
    peak_kb = _vm_kb("VmHWM")
    print(json.dumps({"phase": phase, "path": path, "symbols": symset, "rows_fetched": seen["rows"],
                      "base_mb": round(base_kb / 1024), "peak_over_base_mb": round((peak_kb - base_kb) / 1024),
                      "wall_s": round(wall, 2)}))


def _spawn(db: str, phase: str, path: str, symset: str) -> dict:
    env = dict(os.environ, LOCAL_DATA_ROOT=tempfile.mkdtemp(prefix="probe_data_"), PYTHONHASHSEED="0")
    out = subprocess.run(  # nosec B603 -- fixed argv
        [sys.executable, str(Path(__file__).resolve()), "child", "--db", db, "--phase", phase,
         "--path", path, "--symset", symset],
        capture_output=True, text=True, timeout=1800, cwd=str(REPO), env=env, check=False)
    lines = [ln for ln in out.stdout.splitlines() if ln.startswith("{")]
    if out.returncode != 0 or not lines:
        raise RuntimeError(f"child failed ({phase}/{path}/{symset}): {out.stderr[-800:]}")
    return json.loads(lines[-1])


def cmd_measure(db: str, markdown: bool, symsets, phases) -> None:
    results = []
    for symset in symsets:
        for phase in phases:
            paths = ("new",) if phase == "band" else ("new", "old")
            for path in paths:
                r = _spawn(db, phase, path, symset)
                results.append(r)
                print(json.dumps(r), flush=True)
    if markdown:
        print("\n| symbols | phase | rows read | bulk: peak over baseline | old per-symbol: peak | bulk - old | "
              "bulk s | old s |\n|---|---|---:|---:|---:|---:|---:|---:|")
        for symset in symsets:
            for phase in phases:
                new = next(r for r in results if (r["symbols"], r["phase"], r["path"]) == (symset, phase, "new"))
                old = next((r for r in results if (r["symbols"], r["phase"], r["path"]) == (symset, phase, "old")), None)
                o_mb = f"{old['peak_over_base_mb']} MB" if old else "n/a"
                d_mb = f"{new['peak_over_base_mb'] - old['peak_over_base_mb']:+d} MB" if old else "n/a"
                o_s = f"{old['wall_s']}" if old else "n/a"
                print(f"| {symset} | {phase} | {new['rows_fetched']:,} | {new['peak_over_base_mb']} MB | {o_mb} | "
                      f"{d_mb} | {new['wall_s']} | {o_s} |")


def cmd_timing(db: str, degenerate_db: str) -> None:
    for label, path in (("clean", db), ("one degenerate symbol", degenerate_db)):
        r = _spawn(path, "gate", "new", "tracked")
        print(f"{label}: naive_gate_stats_many over {N_TRACKED} tracked symbols = {r['wall_s']} s "
              f"({r['rows_fetched']:,} rows read)")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=("build", "degenerate", "measure", "timing", "child"))
    ap.add_argument("--db", required=True)
    ap.add_argument("--out")
    ap.add_argument("--degenerate-db")
    ap.add_argument("--markdown", action="store_true")
    ap.add_argument("--phase", default="prefetch")
    ap.add_argument("--path", default="new")
    ap.add_argument("--symset", default="tracked")
    ap.add_argument("--symsets", default="tracked,all")
    ap.add_argument("--phases", default=",".join(PHASES))
    a = ap.parse_args()
    if a.cmd == "build":
        cmd_build(a.db)
    elif a.cmd == "degenerate":
        cmd_degenerate(a.db, a.out)
    elif a.cmd == "measure":
        cmd_measure(a.db, a.markdown, a.symsets.split(","), a.phases.split(","))
    elif a.cmd == "timing":
        cmd_timing(a.db, a.degenerate_db)
    else:
        _child(a.db, a.phase, a.path, a.symset)


if __name__ == "__main__":
    main()
