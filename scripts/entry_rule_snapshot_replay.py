"""Run-up cap pre-read from the state-snapshot history (read-only, writes nothing).

SEPARATE PRE-READ, OUTSIDE S1's SAMPLE. It reads snapshot history from BEFORE
the entry-decision log existed. It is NOT the registered S1 read
(docs/experiments/s1_runup_cap.md): it does not count toward S1's planned n
and does not substitute for S1's read, whatever it shows. Uses ``OUTPUT_DIR/history/state_snapshot_*.json``:
the first BUY row per (ET trading day, symbol), ROC_20 recomputed causally from
stored closes (``Close[t-1] / Close[t-21] - 1``, bars dated BEFORE the decision
day only), classified above vs at-or-below the run-up cap, then forward 5/10/20
session excess returns vs SPY (SPY-session windows), thinned per symbol to
non-overlapping windows, with SEs clustered by symbol and session block.

Caveats printed with every run: advisory actions only (macro-restored paper
BUYs are missing), the daily/sector caps are not replayable, exploratory.

``--threshold`` defaults to ``settings.PAPER_PIPELINE_MAX_RUNUP_20D`` only
when that is > 0 (the cap is on); otherwise it must be given (exit 2).

Usage: python scripts/entry_rule_snapshot_replay.py [--threshold 0.10] [--json]
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts._bootstrap import bootstrap  # noqa: E402

bootstrap()

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from execution.entry_decision_stats import HORIZONS, compare_groups, spy_sessions  # noqa: E402
from scripts.fill_entry_decision_outcomes import close_series, compute_fill  # noqa: E402

_ET = ZoneInfo("America/New_York")
CAVEAT = ("SEPARATE PRE-READ outside S1's sample (snapshot history from before the entry-decision log): "
          "NOT the registered S1 read, does not count toward or substitute for it. EXPLORATORY: advisory "
          "actions only (macro-restored paper BUYs missing), daily/sector caps not replayable, descriptive only.")


def roc20_before(closes: Optional[pd.Series], decision_date: Any) -> Optional[float]:
    """``Close[t-1]/Close[t-21] - 1`` using only bars dated strictly before the decision day."""
    if closes is None or len(closes) == 0:
        return None
    s = pd.to_numeric(closes, errors="coerce")
    idx = pd.to_datetime(s.index)
    if getattr(idx, "tz", None) is not None:
        idx = idx.tz_convert(_ET).tz_localize(None)
    s.index = idx.normalize()
    s = s[~s.index.duplicated(keep="last")].sort_index()
    prior = s[s.index < pd.Timestamp(decision_date).normalize()]
    if len(prior) < 21:
        return None
    a, b = float(prior.iloc[-1]), float(prior.iloc[-21])
    if not (np.isfinite(a) and np.isfinite(b)) or b <= 0 or a <= 0:
        return None
    return a / b - 1.0


def load_buy_rows(history_dir: str) -> pd.DataFrame:
    """First BUY row per (ET trading day, symbol) across snapshot files. Any
    action containing BUY counts (STRONG BUY too), as in live paper entries."""
    rows: List[Dict[str, Any]] = []
    for path in sorted(glob.glob(os.path.join(history_dir, "state_snapshot_*.json"))):
        try:
            with open(path) as fh:
                snap = json.load(fh)
            ts = pd.Timestamp(snap["timestamp"])
            if ts.tzinfo is None:
                ts = ts.tz_localize("UTC")
            day = ts.tz_convert(_ET).date().isoformat()
        except Exception:  # noqa: BLE001 - skip unreadable snapshots
            continue
        for sig in snap.get("signals") or []:
            if isinstance(sig, dict) and "BUY" in str(sig.get("action", "")).upper() and sig.get("symbol"):
                rows.append({"trading_date": day, "symbol": str(sig["symbol"]).upper(), "outcome": "taken",
                             "kelly_target": sig.get("kelly_target"), "price": sig.get("price"),
                             "sector": sig.get("sector"), "snap_ts": str(ts)})
    if not rows:
        return pd.DataFrame(columns=["trading_date", "symbol", "outcome", "snap_ts"])
    df = pd.DataFrame(rows).sort_values("snap_ts")
    return df.drop_duplicates(["trading_date", "symbol"], keep="first").reset_index(drop=True)


def replay(buys: pd.DataFrame, closes_by_symbol: Dict[str, Optional[pd.Series]], spy: Optional[pd.Series],
           threshold: float, today: Any) -> Dict[str, Any]:
    recs = []
    for _, r in buys.iterrows():
        sc = closes_by_symbol.get(r["symbol"])
        roc = roc20_before(sc, r["trading_date"])
        fill = compute_fill(r["trading_date"], sc, spy, today)
        rec = {"trading_date": r["trading_date"], "symbol": r["symbol"], "roc_20": roc}
        for h in HORIZONS:
            f, s = fill["fwd"][h], fill["spy"][h]
            rec[f"ex_{h}"] = (f - s) if (f is not None and s is not None) else np.nan
        recs.append(rec)
    d = pd.DataFrame(recs)
    out: Dict[str, Any] = {"caveat": CAVEAT, "threshold": threshold, "buy_rows": int(len(d)),
                           "roc_unavailable": int(d["roc_20"].isna().sum()) if len(d) else 0, "by_horizon": {}}
    if d.empty:
        return out
    m = d[d["roc_20"].notna()].reset_index(drop=True)
    above = m["roc_20"] > threshold
    sess = spy_sessions(spy)
    for h in HORIZONS:
        st = compare_groups(m, above, ~above, h, sessions=sess, y=m[f"ex_{h}"])
        kept = st.pop("kept_index")
        k = m.loc[kept]
        st["n_above_dates"] = int(k.loc[above.loc[kept], "trading_date"].nunique())
        out["by_horizon"][str(h)] = st
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--threshold", type=float, default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    from data.historical_store import HistoricalStore
    from settings import settings

    if args.threshold is not None:
        thr = float(args.threshold)
    else:
        cfg = float(settings.PAPER_PIPELINE_MAX_RUNUP_20D)
        if not cfg > 0:
            print("PAPER_PIPELINE_MAX_RUNUP_20D is 0 (the run-up cap is off): pass --threshold explicitly.",
                  file=sys.stderr)
            return 2
        thr = cfg
    buys = load_buy_rows(os.path.join(str(settings.OUTPUT_DIR), "history"))
    today = pd.Timestamp(datetime.now(timezone.utc).astimezone(_ET).date())
    hist = HistoricalStore(readonly=True)
    lookback = 365
    if not buys.empty:
        lookback = int((today - pd.to_datetime(buys["trading_date"]).min()).days + 120)
    closes = {s: close_series(hist.read_stored_bars(s, lookback)) for s in list(buys["symbol"].unique()) + ["SPY"]}
    rep = replay(buys, closes, closes.get("SPY"), thr, today)
    if args.json:
        print(json.dumps(rep, default=str, indent=2))
    else:
        print(CAVEAT)
        print(f"threshold={thr} buy rows={rep['buy_rows']} roc unavailable={rep['roc_unavailable']}")
        for h, st in rep["by_horizon"].items():
            f = lambda x: "n/a" if x is None else f"{x*100:+.2f}%"  # noqa: E731
            print(f"  {h}d excess: above n={st['n_treated']} (raw {st['n_raw_treated']}) mean {f(st['mean_treated'])} | "
                  f"at-or-below n={st['n_control']} (raw {st['n_raw_control']}) mean {f(st['mean_control'])} | "
                  f"diff {f(st['diff'])} se {f(st['se'])} ({st['se_method']}) "
                  f"time blocks={st['n_time_clusters']} symbols={st['n_symbols']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
