"""One-off correction of Kelly ledger rows a late split left on the old share basis.

Before PR #1484 (2026-11-26), a late stock split re-booked a paper close on the
new share basis in ``paper_closed_trades`` but left the copy that close had
already been bridged into the transactions ``trades`` ledger (the Kelly sample)
alone, flagged ``kelly_ledger_rows_not_corrected=N`` on the split's effect row.
The operator decided those rows are corrected too ("Corrected, of course.",
2026-11-26); since #1484 new splits do it automatically. This script corrects
the rows flagged before that.

What it reads (nothing is inferred):

* every applied split's ``paper_corporate_actions.detail_json``: each entry of
  ``closed_trades_corrected`` carrying ``kelly_row_not_corrected`` (the
  ``trades`` id), with the close's ``old_entry`` and ``new_entry``;
* that paper close (``paper_closed_trades``) and its ``trades`` row.

A row is corrected only when all of these hold, else it is reported and left
alone:

* the paper close still exists, is bridged to that ``trades`` id, and its
  ``entry_price`` is the recorded ``new_entry``;
* the ``trades`` row is closed, has the same symbol and share count as the
  paper close, and still has the recorded ``old_entry``. A row already at
  ``new_entry`` counts as already corrected.

The correction goes through ``TransactionsStore.correct_split_rebooked_entry``:
``entry_price`` -> ``new_entry`` and the net-of-cost exit re-derived from the
paper close (``new_entry +/- realized_pnl/qty``, which normally equals the
stored exit), each change audited in ``trade_corrections``. Once every flagged
row of a split effect is corrected, its ``kelly_ledger_rows_not_corrected=N``
note becomes ``kelly_ledger_rows_backfilled=N``, which takes it off the
``paper_corporate_actions.attention`` list.

Not done here: a reinstated holding's closes written before #1484 are not
re-tagged as partial closes, so such a holding still counts as more than one
trade. The script lists those split effects (``split_shares_reinstated``) for
the operator.

Usage (on the machine that holds the live database)::

    python scripts/backfill_split_kelly_rows.py            # dry run: report only
    python scripts/backfill_split_kelly_rows.py --apply    # correct, one transaction
    python scripts/backfill_split_kelly_rows.py --json

Exit 0: nothing left to correct (or all corrected); 1: a row could not be
corrected (see ``problems``); 2: the database or the ``trades`` bridge is
unavailable. Stop the daemon first so no cycle writes while it runs.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts._bootstrap import bootstrap  # noqa: E402

NOT_CORRECTED = "kelly_ledger_rows_not_corrected"
BACKFILLED = "kelly_ledger_rows_backfilled"


def _close(a: Any, b: Any) -> bool:
    try:
        a, b = float(a), float(b)
    except (TypeError, ValueError):
        return False
    return math.isfinite(a) and math.isfinite(b) and abs(a - b) <= 1e-9 * max(abs(a), abs(b), 1.0)


def _flagged(session) -> List[Dict[str, Any]]:
    """Every (split, paper close, trades id) the old code left uncorrected."""
    from data.paper_account_store import CORPORATE_ACTION_SPLIT, PaperCorporateAction

    out: List[Dict[str, Any]] = []
    events = (session.query(PaperCorporateAction)
              .filter(PaperCorporateAction.action_type == CORPORATE_ACTION_SPLIT)
              .order_by(PaperCorporateAction.ex_date, PaperCorporateAction.symbol).all())
    for ev in events:
        try:
            detail = json.loads(ev.detail_json or "{}")
        except (TypeError, ValueError):
            continue
        for c in (detail.get("closed_trades_corrected") or []) if isinstance(detail, dict) else []:
            tid = c.get("kelly_row_not_corrected") if isinstance(c, dict) else None
            if tid is None:
                continue
            out.append({"symbol": ev.symbol, "ex_date": ev.ex_date, "strategy_id": c.get("strategy_id"),
                        "paper_trade_id": c.get("trade_id"), "trades_id": int(tid),
                        "old_entry": c.get("old_entry"), "new_entry": c.get("new_entry")})
    return out


def _check(session, row: Dict[str, Any]) -> Dict[str, Any]:
    """``row`` + ``status`` (``to_correct`` / ``already_corrected`` / ``problem``) and,
    for ``to_correct``, the values to write."""
    from data.paper_account_store import PaperClosedTrade
    from transactions_store import Trade

    def problem(why: str) -> Dict[str, Any]:
        return {**row, "status": "problem", "reason": why}

    paper = session.get(PaperClosedTrade, row["paper_trade_id"]) if row["paper_trade_id"] is not None else None
    if paper is None:
        return problem("paper close not found")
    if paper.bridged_trade_id != row["trades_id"]:
        return problem(f"paper close is bridged to {paper.bridged_trade_id}, not {row['trades_id']}")
    if not _close(paper.entry_price, row["new_entry"]):
        return problem(f"paper close entry_price {paper.entry_price} is not the recorded new entry "
                       f"{row['new_entry']}")
    trade = session.query(Trade).filter(Trade.trade_id == row["trades_id"]).first()
    if trade is None:
        return problem("trades row not found")
    if trade.exit_ts is None:
        return problem("trades row is still open")
    if str(trade.symbol or "").upper() != str(paper.symbol or "").upper():
        return problem(f"trades row is {trade.symbol}, paper close is {paper.symbol}")
    if not _close(trade.shares, paper.qty):
        return problem(f"trades row has {trade.shares} shares, paper close {paper.qty}")
    if _close(trade.entry_price, row["new_entry"]):
        return {**row, "status": "already_corrected"}
    if not _close(trade.entry_price, row["old_entry"]):
        return problem(f"trades entry_price {trade.entry_price} is neither the old ({row['old_entry']}) "
                       f"nor the new ({row['new_entry']}) entry")
    qty, pnl, new_entry = float(paper.qty), float(paper.realized_pnl), float(row["new_entry"])
    is_long = str(paper.side or "").lower() == "buy"
    net_exit = new_entry + pnl / qty if is_long else new_entry - pnl / qty
    if not (math.isfinite(net_exit) and net_exit > 0):
        return problem(f"re-derived exit {net_exit} is not a positive price")
    return {**row, "status": "to_correct", "trades_entry": float(trade.entry_price),
            "trades_exit": float(trade.exit_price), "new_exit": net_exit, "shares": qty}


def _reinstated(session) -> List[Dict[str, Any]]:
    """Split effects whose holding was reinstated: its closes written before
    #1484 are not tagged partial (reported, not changed)."""
    from data.paper_account_store import CORPORATE_ACTION_SPLIT, PaperCorporateActionEffect

    rows = (session.query(PaperCorporateActionEffect)
            .filter(PaperCorporateActionEffect.action_type == CORPORATE_ACTION_SPLIT,
                    PaperCorporateActionEffect.reason.like("%split_shares_reinstated%")).all())
    return [{"symbol": r.symbol, "ex_date": r.ex_date, "strategy_id": r.strategy_id, "reason": r.reason}
            for r in rows]


def _mark_effects(session, done: List[Dict[str, Any]], checked: List[Dict[str, Any]]) -> int:
    """Rename the note on each split effect whose flagged rows are now all corrected."""
    from data.paper_account_store import CORPORATE_ACTION_SPLIT, PaperCorporateActionEffect

    keys = {(r["symbol"], r["ex_date"], r["strategy_id"]) for r in done}
    marked = 0
    for sym, ex, sid in sorted(keys, key=str):
        if any(c["status"] == "problem" and (c["symbol"], c["ex_date"], c["strategy_id"]) == (sym, ex, sid)
               for c in checked):
            continue
        for eff in (session.query(PaperCorporateActionEffect)
                    .filter(PaperCorporateActionEffect.symbol == sym, PaperCorporateActionEffect.ex_date == ex,
                            PaperCorporateActionEffect.action_type == CORPORATE_ACTION_SPLIT,
                            PaperCorporateActionEffect.strategy_id == sid,
                            PaperCorporateActionEffect.reason.like(f"%{NOT_CORRECTED}%")).all()):
            eff.reason = eff.reason.replace(NOT_CORRECTED, BACKFILLED)
            marked += 1
    return marked


def run(db_url: Optional[str] = None, *, apply: bool = False) -> Dict[str, Any]:
    from data.paper_account_store import PaperAccountStore

    store = PaperAccountStore(db_url=db_url)
    ts = store._transactions_store
    if ts is None:
        raise RuntimeError("the transactions_store bridge is unavailable for this database")
    session = store.Session()
    try:
        checked = [_check(session, r) for r in _flagged(session)]
        todo = [c for c in checked if c["status"] == "to_correct"]
        corrected: List[Dict[str, Any]] = []
        problems = [c for c in checked if c["status"] == "problem"]
        marked = 0
        if apply:
            for c in todo:
                try:
                    with session.begin_nested():
                        ts.correct_split_rebooked_entry(
                            c["trades_id"], symbol=c["symbol"], shares=c["shares"],
                            expected_old_entry=c["trades_entry"], new_entry=float(c["new_entry"]),
                            new_exit=c["new_exit"],
                            reason=(f"one-off backfill (scripts/backfill_split_kelly_rows.py): split "
                                    f"{c['symbol']} ex {c['ex_date']}, paper close {c['paper_trade_id']}"),
                            session=session)
                    corrected.append(c)
                except Exception as exc:  # noqa: BLE001 -- reported, the rest still run
                    problems.append({**c, "status": "problem", "reason": f"{type(exc).__name__}: {exc}"})
            done = corrected + [c for c in checked if c["status"] == "already_corrected"]
            marked = _mark_effects(session, done, problems)
            session.commit()
        else:
            session.rollback()
        return {
            "applied": apply,
            "flagged": len(checked),
            "to_correct": todo if not apply else [],
            "corrected": corrected,
            "already_corrected": [c for c in checked if c["status"] == "already_corrected"],
            "problems": problems,
            "effects_marked": marked,
            "reinstated_holdings_not_retagged": _reinstated(session),
        }
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="write the corrections (default: dry run)")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--db-url", default=None, help="database URL (default: the configured one)")
    args = parser.parse_args(argv)
    try:
        res = run(args.db_url, apply=args.apply)
    except Exception as exc:  # noqa: BLE001
        print(f"Cannot run: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(res, indent=2, default=str))
    else:
        mode = "APPLIED" if res["applied"] else "DRY RUN (nothing written; --apply to correct)"
        print(f"{mode}: {res['flagged']} flagged Kelly ledger row(s).")
        for c in res["to_correct"] or res["corrected"]:
            verb = "corrected" if res["applied"] else "would correct"
            print(f"  {verb} trades #{c['trades_id']} ({c['symbol']} split ex {c['ex_date']}, paper close "
                  f"{c['paper_trade_id']}): entry {c['trades_entry']:.6g} -> {float(c['new_entry']):.6g}, "
                  f"exit {c['trades_exit']:.6g} -> {c['new_exit']:.6g}")
        for c in res["already_corrected"]:
            print(f"  already corrected: trades #{c['trades_id']} ({c['symbol']} ex {c['ex_date']})")
        for c in res["problems"]:
            print(f"  NOT corrected: trades #{c['trades_id']} ({c['symbol']} ex {c['ex_date']}): {c['reason']}")
        if res["applied"]:
            print(f"Split effects re-labelled {BACKFILLED}: {res['effects_marked']}.")
        for r in res["reinstated_holdings_not_retagged"]:
            print(f"  note: {r['symbol']} ex {r['ex_date']} {r['strategy_id']} reinstated split shares; "
                  "its closes from before #1484 are not tagged partial (counted as separate trades).")
    return 1 if res["problems"] else 0


if __name__ == "__main__":
    bootstrap()
    sys.exit(main())
