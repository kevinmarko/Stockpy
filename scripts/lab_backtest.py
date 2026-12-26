"""
scripts/lab_backtest.py
=======================
Runs a paper lab study's pre-registered backtest (phase 1 of the paper lab)
and prints its read. Six studies are built: L1 (risk-managed vs raw
momentum, monthly), L3 (a sector-neutral quality composite vs the
Multifactor rule, quarterly), L5 and L6 (short-term reversal and low
volatility, each against the shared equal-weight control), L7 (post-earnings
drift, top surprises vs all reporters) and L8 (sector-neutral earnings yield
vs the shared equal-weight control). Steps 1 to 7 below are L1's; L3's differences
are listed after them.

What it does, in order
----------------------
1. **Candidates.** Every symbol ``price_bars`` holds today (read-only), or the
   symbols in ``--candidates-file``, minus the reviewed ETF list
   ``docs/experiments/lab_universe_exclude.txt``. SPY is always fetched as
   the trading calendar and the crash filter's market series.
2. **Bars.** Two FMP daily series per symbol, ``--start`` to ``--end``:
   * ``dividend-adjusted`` closes, for returns (so dividends count), and
   * ``non-split-adjusted`` closes and volumes, for the universe rule only.
   Why two: split-adjusted prices for old dates are far below what traded
   (Apple's 2005 close is about $1.30 after its later splits, though it
   traded near $40), so the rule's $5 price floor would wrongly drop large
   companies before their splits. The rule needs the price as traded.
   Both come from the FMP bar store (``data/eod_bar_store.py``, PR 2b): one
   admitted job tops the store up (only what it lacks), then the bars are read
   offline. An incomplete manifest (a refusal, an outage, a symbol not
   fetched) builds nothing (exit 75 when the job was refused before any
   request, else 1). ``--bars-cache`` is an atomic snapshot of the store's
   data, reused only while the store's manifest is unchanged.
3. **VIX.** FRED ``VIXCLS`` from the local ``macro_history`` table, read-only.
4. **Universe.** The phase 0 rule (``scripts/build_lab_universe.py``,
   rule version 1) rebuilt at every month end, point in time.
5. **Books.** ``validation/lab_books.py::build_l1_books``: raw, managed, the
   shared random control, and the exploratory band-only book, all net of
   ``TieredCostModel`` costs, $5,000 per arm.
6. **Read.** Primary metric d_t = managed minus raw, net daily, from the
   managed arm's first fill (after its 6-month volatility warm-up); a
   one-sided moving-block bootstrap (20-day blocks, 10,000 draws, seed
   20261125) of its mean (``validation/lab_stats.py``). Also the 2015 to
   2026 sub-period on its own (the survivorship check in lab_README.md rule
   1), the measured correlation of the arms, and the smallest Sharpe gain
   this backtest could detect at that correlation.
7. **Gate.** Each arm through ``validation.harness.StrategyValidationHarness``
   (PBO < 0.5, DSR > 0.95, net Sharpe > 0.5, max drawdown < 30%) with
   ``record_to_history_db=False`` and its own reports folder, so lab runs
   never enter the operator's validation history or the main family-wise
   statistics. The books are already net of per-trade costs, so the
   harness's flat turnover charge is set to 0 to avoid charging twice.

What it never does
------------------
No orders, no paper sleeves, no Pilot changes, no writes to the trading
database (both database reads open it with SQLite ``mode=ro``). It writes a
file only with ``--freeze``, which saves the read as
``OUTPUT_DIR/lab_studies/<study>_backtest.json`` and refuses if that file
already exists: a study's first read is frozen (lab_README.md, "Each read is
frozen when first run"). Without ``--freeze`` it is a dry run that prints.

Study L3 (``--study l3``)
-------------------------
Same candidates, bars, universe rule, costs, read and gate, with these
differences (``docs/experiments/l3_quality.md``; the quality math is in
``validation/lab_quality.py``):

* Quarterly: signal at the last session of March, June, September and
  December, fill at the next session. Data from 2009 (``--start``), so the
  comparison can start in 2010 when the EDGAR facts do.
* Inputs: SEC EDGAR XBRL company facts for every name that is ever in the
  universe (``data/sneqr_quality_facts.py``, throttled to SEC's rate limit;
  ``--facts-cache`` saves them), the point-in-time ``fundamentals_history``
  rows (read-only), and the sector snapshot
  ``forecasting/data/ticker_sectors.csv``.
* Primary metric d_t = quality minus multifactor; the shared random control
  is exploratory.
* ``--coverage-only`` prints each input's coverage by year and stops,
  before any return is computed. The study file asks for that table as a
  dated note before the backtest result is read, so run this first.

Studies L5 and L6 (``--study l5`` / ``--study l6``)
---------------------------------------------------
Prices only (``validation/lab_price_books.py``), same candidates, bars,
monthly universe, costs, read and gate as L1. The control is the shared
equal-weight arm ``lab/control/equal_weight`` (every universe member, monthly),
which L8 and L9 will reuse; the shared random control is exploratory.

* L5 (``docs/experiments/l5_short_term_reversal.md``): ``losers``, each week
  the bottom 10% (at least 50 names) of the latest universe by 5-session
  return, signal at the week's last close, whole book replaced.
* L6 (``docs/experiments/l6_low_volatility.md``): ``low_vol``, monthly, the
  lowest 20% by 252-session volatility of daily log returns (at least 200
  returns) enters, a held name stays while in the lowest 40%.
* ``--coverage-only`` prints each arm's membership counts and name turnover
  and stops, before any return is computed (the plan's no-peeking rule).

Studies L7 and L8 (``--study l7`` / ``--study l8``)
---------------------------------------------------
Coverage first (``--coverage-only``, lab plan PR 2), then the read (lab plan
PR 4; how each rule is read is in the study files' dated notes of
2026-11-30):

* L7 read: ``validation/lab_events.py::l7_schedules``. Every usable event of
  a universe name (a member of the latest monthly rebuild on or before its
  date) with a close on the session before it is bought at the close of the
  first session after its date and held 60 sessions (all_reporters);
  top_surprise keeps only s > 0 at or above the 80th percentile of the
  surprises of the 63 sessions up to and including the event's own. Both
  equal weight, trading only when the set changes. d_t from the registered
  2005-01-01 start. The arms are gated; the random and equal-weight controls
  are exploratory (and give guard B's e_t).
* L8 read: ``validation/lab_value.py::build_l8_books``. Quarterly, within
  each sector peer group enter the top 20% by E/P, exit below the top 40%
  (rounded, at least one), equal weight, against the shared monthly
  ``lab/control/equal_weight``; both are gated. The share-class screen
  compares the share count with the average share count of the same filing
  (``lab_value.share_count_check``; l8_value.md, 2026-12-22): a name outside a
  factor of 1.25, or with no average in that filing, is not ranked.

* L7 (``docs/experiments/l7_earnings_drift.md``, ``validation/lab_events.py``):
  FMP ``/earnings`` rows for every name ever in the monthly universe, read
  through ``data/fmp_feeds_company.py::fetch_earnings_rows`` (the shared FMP
  client and its rate limiter) into an operator-owned pickle,
  ``--events-cache``. It never reads or writes the ``earnings_events`` table.
  Prints the usable-event coverage by year, every drop by reason and year,
  the split check, and the backtest start the 80% rule gives (not before
  2005; fewer than 8 years means no paper trading). Data starts in 2004 so
  the universe exists for all of 2005.
* L8 (``docs/experiments/l8_value.md``, ``validation/lab_value.py``): EDGAR
  company facts (trimmed to net income and share counts, fetched through
  ``data/edgar_fundamentals.py``'s SEC throttle; ``--facts-cache``, its own
  cache kind, never L3's file) for every name ever in the quarterly
  universe. Prints E/P coverage by year and by sector, and the multi-class
  and IFRS-without-dei filers that are not ranked.

Study L10 (``--study l10 --coverage-only``)
-------------------------------------------
Coverage only, from a frozen CSV export of the ``insider_stats`` archive
(``docs/experiments/l10_insider.md``, ``validation/lab_insider.py``):
``--insider-export CSV --insider-export-sha256 HEX``, both required. The hash
is checked before anything is read (a missing hash or a mismatch exits 1); no database is opened for the
export. Prints, by year, the share of universe names with a real row, the
shares of measured symbol-quarters with a purchase and with each flag, the
flagged names per rebalance, the junk-filter drops by reason, the fetch-date
distribution, whether FMP omits no-transaction quarters, and the registered
STOP verdict. It reads only ``total_purchases`` and ``total_sales`` and
computes no return and no momentum. Without ``--coverage-only`` it exits 1.

Study L13 (``--study l13``)
---------------------------
Announcement-return drift, an L7 replication
(``docs/experiments/l13_announcement_return.md``,
``validation/lab_announcement.py``; operator go-ahead 2026-12-21). Same FMP
``/earnings`` rows, cache kind (``--events-cache``) and universe as L7; the
usable events are L7's without the two estimate rules. Prints coverage by
year, L13's own 80% start and the study start (L7's 2005-01-01 unless that is
later), the drops, the rows L7's estimate rules would drop, the split check,
event status counts and each arm's scheduled cash days. It computes EARs only
to know top_ear's holdings and prints no EAR, rank, threshold or return.
Without ``--coverage-only`` it runs the read (``run_l13``, built after the
coverage note): raw d_t = top_ear - all_reporters_ear from 2005-01-01, both arms
gated, the wave-2 Holm family, and the exploratory overlap with L7's
top_surprise events. Its 200-draw lottery guard reads "unavailable" until the
shared builder is wired in (a follow-up PR).

Study L9 (``--study l9``)
-------------------------
The luck benchmark (``docs/experiments/l9_random_lottery.md``,
``validation/lab_lottery.py``): the 20 registered random strategies, each
long only, equal weight, whole book replaced every H sessions, against the
shared ``lab/control/equal_weight`` arm (e_t). Same candidates, bars,
monthly universe and costs as L5. It reports each strategy's summary over
the full window and the null distribution (median and 90th percentile of
each statistic, and the gate-pass count from a gate run on each window's own
days) over the full window, 2015 on and each frozen real group's window.
No L9 strategy is ever a sleeve or a paper arm. ``--coverage-only`` prints
each strategy's membership counts and name turnover and computes no return. A random strategy failing the gate is
the expected result, so the exit code is 2 only for a short universe.

Study L4 (``--study l4``)
-------------------------
ETF trend vs 60/40 (``docs/experiments/l4_etf_trend.md``, operator OK
2026-11-30; ``validation/lab_etf_trend.py``). Its own ten ETFs (SPY, EFA, EEM,
IEF, TLT, TIP, GLD, DBC, VNQ, BIL), fetched like every other bar set (FMP
dividend-adjusted closes for returns, non-split-adjusted for cost prices) and
cached with ``--etf-bars-cache``; monthly, both arms from the first month all
ten have 12 months of history. No stock universe and no random control. The
stock bars are still loaded (``--bars-cache``, the cache L1, L5 and L6 share)
for guard B's ``lab/control/equal_weight`` book only. ``--coverage-only``
prints each ETF's bars and the start month, and computes no return.

It prints no "adopt" or "drop" verdict. The study's decision rule needs the
12-month paper read too; this prints the backtest half (gate and d_t) and
the study file gets a dated note.

Gate (lab_README.md rule 4, with the 2026-11-27 relative drawdown leg)
---------------------------------------------------------------------
``lab_gate_verdict`` reads each arm's harness summary: DSR > 0.95, net Sharpe
> 0.5 and a drawdown leg that passes if the harness's max drawdown is below
30% OR the arm's max drawdown over its window is no more than 15 points
deeper than SPY's on the same days (a long-only stock book that only lived
through 2008 is not failed for it). ``harness_deployable`` keeps the plain
harness verdict. Without SPY returns only the absolute leg counts.

"control" in a read (lab_README.md, 2026-11-27 "six places" note, item 5)
--------------------------------------------------------------------------
The word names two different arms, and the keys stay as they are so every
frozen read keeps one format:

* ``books["control"]``, ``gate["control"]`` and the exploratory
  ``*_vs_control`` comparisons are the shared random control,
  ``lab/control/random`` (a sanity floor, never the primary comparison).
* ``labels["control"]`` (and ``control_sleeve_id`` where present) is the
  study's **primary** control, the arm d_t is read against: ``raw`` (L1),
  ``multifactor`` (L3), ``all_reporters`` (L7), or ``equal_weight``
  (``lab/control/equal_weight``, for L5, L6 and L8). ``primary_read`` is d_t.
* Inside any ``compare()`` result, ``sharpe_control`` and
  ``max_drawdown_control`` describe that comparison's second arm.

Usage
-----
    # Dry run: fetch, build, print. Needs FMP_API_KEY, the local DB and (outside
    # 20:00-04:00 ET on weekdays) --force for the bar job.
    python -m scripts.lab_backtest --study l1 --bars-cache ~/lab_l1_bars.pkl

    # Freeze the read once you are happy the run is clean.
    python -m scripts.lab_backtest --study l1 --bars-cache ~/lab_l1_bars.pkl --freeze

    # L3: coverage first (no returns), then the read.
    python -m scripts.lab_backtest --study l3 --bars-cache ~/lab_l3_bars.pkl \
        --facts-cache ~/lab_l3_facts.pkl --coverage-only
    python -m scripts.lab_backtest --study l3 --bars-cache ~/lab_l3_bars.pkl \
        --facts-cache ~/lab_l3_facts.pkl

Exit codes: 0 done, 1 error, 2 a gate or data-coverage problem worth a look
(an arm failed the gate, or a rebalance had a universe short of 500), 75 the
bar job was refused before any request (bulk hours, budget; ``--force`` runs
outside bulk hours).
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sqlite3
import sys
import tempfile
from dataclasses import asdict, dataclass, field, replace
from datetime import date, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.build_lab_universe import (  # noqa: E402
    DEFAULT_EXCLUDE_FILE,
    UniverseRule,
    connect_readonly,
    default_db_path,
    read_exclusions,
)
from validation import lab_books, lab_events, lab_price_books, lab_quality, lab_stats, lab_value  # noqa: E402
from validation import lab_lottery  # noqa: E402
from validation import lab_insider  # noqa: E402
from validation import lab_etf_trend  # noqa: E402
from validation import lab_issuance  # noqa: E402
from validation import lab_residual_momentum  # noqa: E402
from validation import lab_announcement  # noqa: E402
from validation import lab_dividend_month, lab_earnings_cycle, lab_sector_reversal  # noqa: E402  (wave 3)
from validation import lab_patient_reversal  # noqa: E402  (L17)
from validation import (  # noqa: E402  (wave 5: L18 to L20)
    lab_cash_profitability, lab_profitable_issuance, lab_quality, lab_recipe, lab_volume_trend,
)
from scripts import lab_guards  # noqa: E402

logger = logging.getLogger("lab_backtest")

STUDIES = ("l1", "l3", "l5", "l6", "l7", "l8")
STUDY_FILES = {"l1": "l1_momentum", "l3": "l3_quality", "l5": "l5_short_term_reversal",
               "l6": "l6_low_volatility", "l7": "l7_earnings_drift", "l8": "l8_value"}
#: Where each study's data starts (the first year is warm-up).
DEFAULT_STARTS = {"l1": "2005-01-01", "l3": "2009-01-01", "l5": "2005-01-01", "l6": "2005-01-01",
                  "l7": "2004-01-01", "l8": "2009-01-01"}
#: Studies with a ``--coverage-only`` pass (no returns computed).
COVERAGE_STUDIES = ("l3", "l5", "l6", "l7", "l8")
#: Studies whose return books are not built yet: only ``--coverage-only`` runs.
#: Empty since lab plan PR 4 built L7's and L8's books.
COVERAGE_ONLY_STUDIES: Tuple[str, ...] = ()
#: L7's backtest start, fixed by its coverage pass (l7_earnings_drift.md, dated
#: note of 2026-11-27: "the backtest start is fixed by the 80% rule: 2005-01-01").
L7_STUDY_START = lab_events.L7BookParams().study_start
#: L8's comparison starts at its first fill on or after this day (l8_value.md).
L8_STUDY_START = lab_value.L8Params().study_start
# --- L9 (the random-strategy lottery): registered separately so the other
# studies' entries above stay untouched. A benchmark only: no L9 strategy is
# ever a sleeve or a paper arm.
STUDIES += ("l9",)
STUDY_FILES["l9"] = "l9_random_lottery"
DEFAULT_STARTS["l9"] = "2005-01-01"
COVERAGE_STUDIES += ("l9",)
#: The groups whose frozen read windows L9's distribution is recomputed over
#: (L1 to L8, lab_README.md guard B). Only each read's window dates are read.
LOTTERY_GROUP_FILES = ("l1_momentum", "l2_ml_ranker", "l3_quality", "l4_etf_trend",
                       "l5_short_term_reversal", "l6_low_volatility", "l7_earnings_drift", "l8_value")
# --- end L9
# --- L10 (insider purchase and selling counts): coverage only, from a frozen
# CSV export; no read, no freeze, no scheduler entry (docs/experiments/l10_insider.md).
STUDIES += ("l10",)
STUDY_FILES["l10"] = "l10_insider"
DEFAULT_STARTS["l10"] = "2004-01-01"
COVERAGE_STUDIES += ("l10",)
# --- end L10
# --- L11 (net share issuance; docs/experiments/l11_net_issuance.md): the coverage-only pass and,
# since the operator's go-ahead of 2026-12-21, the low_issuance read (run_l11; wave 2's Holm family
# and 200-draw lottery, scripts/lab_guards.py). Data starts 2005 so it reuses the from2005 bars
# cache (the study file's dated note of 2026-12-16).
STUDIES += ("l11",)
STUDY_FILES["l11"] = "l11_net_issuance"
DEFAULT_STARTS["l11"] = "2005-01-01"
COVERAGE_STUDIES += ("l11",)
# --- end L11
# --- L12 (residual momentum vs L1's raw rule; operator OK to build 2026-12-21,
# docs/experiments/l12_residual_momentum.md): wave 2, backtest only (no sleeve, no paper arm).
# Prices only, so it reuses the from2005 bars L1, L5 and L6 share. Its first read is frozen by the
# nightly scheduler; main() attaches the wave-2 guards (Holm m = 3 and the 200-draw lottery guard,
# scripts/lab_guards.py). Primary metric stays raw d_t. The lottery guard is "unavailable" until a
# read carries guard_inputs.wave2_lottery (its books are a later change).
STUDIES += ("l12",)
STUDY_FILES["l12"] = "l12_residual_momentum"
DEFAULT_STARTS["l12"] = "2005-01-01"
COVERAGE_STUDIES += ("l12",)
# --- end L12
# --- L13 (announcement-return drift, an L7 replication; docs/experiments/l13_announcement_return.md):
# the coverage pass and the read (validation/lab_announcement.py). Operator go-ahead 2026-12-21; the
# books were built after the coverage note of the same day. Wave 2, backtest only (no sleeve): primary
# raw d_t = top_ear - all_reporters_ear, the wave-2 Holm family (m = 3); its 200-draw lottery guard is
# "unavailable" until the shared builder is wired in (follow-up PR).
# Data start 2004 and the events cache kind are L7's (same rows); the read is frozen by the scheduler.
STUDIES += ("l13",)
STUDY_FILES["l13"] = "l13_announcement_return"
DEFAULT_STARTS["l13"] = "2004-01-01"
COVERAGE_STUDIES += ("l13",)
# --- end L13
# --- Wave 3 (L14 to L16; registered and approved for building 2026-12-21, lab_README.md): backtest
# only, no sleeve. Each has a coverage pass whose STOP rule decides, before any return, whether the
# read ever runs, and a read (run_l14 / run_l15 / run_l16) in wave 3's own Holm family (m = 3) with the
# registered 200-draw lottery. All three take their data from 2004-01-01 (the from2004 bars L7 and L13
# share): the registered windows start no earlier than 2005-01-01 and "there is no warm-up inside the
# window", and the 60-session universe rule needs bars from before it.
# --- L14 (sector-adjusted vs raw short-term reversal; docs/experiments/l14_residual_reversal.md)
STUDIES += ("l14",)
STUDY_FILES["l14"] = "l14_residual_reversal"
DEFAULT_STARTS["l14"] = "2004-01-01"
COVERAGE_STUDIES += ("l14",)
#: L14's fixed registered start ("2005 to 2026"); no fill of either arm is before it.
L14_STUDY_START = "2005-01-01"
# --- end L14
# --- L15 (the earnings cycle's late phase; docs/experiments/l15_earnings_cycle.md)
STUDIES += ("l15",)
STUDY_FILES["l15"] = "l15_earnings_cycle"
DEFAULT_STARTS["l15"] = "2004-01-01"
COVERAGE_STUDIES += ("l15",)
# --- end L15
# --- L16 (the dividend month; docs/experiments/l16_dividend_month.md)
STUDIES += ("l16",)
STUDY_FILES["l16"] = "l16_dividend_month"
DEFAULT_STARTS["l16"] = "2004-01-01"
COVERAGE_STUDIES += ("l16",)
# --- end L16
# --- L17 (losers kept until they recover vs L5's rule; registered and approved for building 2026-12-23,
# docs/experiments/l17_low_turnover_reversal.md). Prices only, on L5's from2005 bars: its control is L5's
# own rule, and its book depends on its past, so the live sleeve builder must start from the same bars.
# Its own guard family (alpha 0.05 / 3) with the registered 200-draw lottery; no STOP rule.
STUDIES += ("l17",)
STUDY_FILES["l17"] = "l17_low_turnover_reversal"
DEFAULT_STARTS["l17"] = "2005-01-01"
COVERAGE_STUDIES += ("l17",)
# --- end L17
# --- Wave 5 (L18 cash profitability, L19 declining volume, L20 profitability with low five-year issuance;
# registered and approved for building 2026-12-26, "Build all three"). Backtest only. All three run on
# validation/lab_recipe.py against their own ranked pool, with wave 3's coverage, STOP and freeze rules.
# L18 and L20 read the same EDGAR facts, each in its own cache (L20 copies what L18 fetched); L19 reads prices and volume only.
STUDIES += ("l18", "l19", "l20")
STUDY_FILES.update({"l18": "l18_cash_profitability", "l19": "l19_volume_trend", "l20": "l20_profitable_low_issuance"})
DEFAULT_STARTS.update({"l18": "2005-01-01", "l19": "2005-01-01", "l20": "2005-01-01"})
COVERAGE_STUDIES += ("l18", "l19", "l20")
# --- end wave 5

# --- L4 (ETF trend vs 60/40; operator OK 2026-11-30, docs/experiments/l4_etf_trend.md):
# registered separately so the other studies' entries above stay untouched. It
# trades its own ten ETFs (validation/lab_etf_trend.py, bars via --etf-bars-cache);
# the stock bars are loaded as for L1, for guard B's lab/control/equal_weight book.
STUDIES += ("l4",)
STUDY_FILES["l4"] = "l4_etf_trend"
DEFAULT_STARTS["l4"] = "2005-01-01"
COVERAGE_STUDIES += ("l4",)
# --- end L4
#: Price-only studies (``validation/lab_price_books.py``): treatment arm name.
PRICE_STUDIES = {"l5": "losers", "l6": "low_vol"}
DEFAULT_START = DEFAULT_STARTS["l1"]
#: L3's comparison starts no earlier than this: EDGAR XBRL facts are
#: unreliable before it (``data/sneqr_quality_facts.py::SNEQR_BACKTEST_START``).
L3_STUDY_START = "2010-01-01"
#: The survivorship check's sub-period (lab_README.md rule 1).
SUBPERIOD_START = "2015-01-01"
CALENDAR_SYMBOL = "SPY"
RETURNS_VARIANT = "dividend-adjusted"
UNIVERSE_VARIANT = "non-split-adjusted"
SLEEVE_CASH = 5_000.0
#: Bars a fetcher returns: one OHLCV frame per symbol.
BarsFetcher = Callable[[List[str], str, str, str], Dict[str, pd.DataFrame]]
#: EDGAR ratio rows for one symbol, indexed by SEC filed date.
FactsFetcher = Callable[[str], pd.DataFrame]
#: One symbol's FMP ``/earnings`` rows; ``None`` when the fetch failed.
EventsFetcher = Callable[[str], Optional[List[Dict[str, Any]]]]
#: One symbol's trimmed EDGAR company facts (``{}`` when EDGAR has none;
#: ``None`` when the fetch failed).
ValueFactsFetcher = Callable[[str], Optional[Dict[str, Any]]]

#: Exit code of a ``--freeze`` that was refused because a member's vendor
#: fetch failed (operator decision 4(a), 2026-11-30): nothing is written, no
#: return is computed, and the scheduler retries on its next pass.
FREEZE_REFUSED_EXIT = 3
#: Exit code of an L8 ``--freeze`` refused on a point-in-time verdict of
#: ``abort`` (operator decision, 2026-12-02). Since L8's dated note of
#: 2026-12-22 ``lab_value.pit_verdict`` never returns ``abort`` (it was a
#: check of FMP's market values); the code is kept so an abort, from whatever
#: source, is still refused. An ``unmeasurable`` or missing check exits with
#: ``FREEZE_REFUSED_EXIT`` and is retried like a failed fetch.
PIT_ABORT_EXIT = 4
#: Exit code of an L8 ``--freeze`` refused because the PIT check came out
#: ``bring_to_operator`` (the share check removed or could not check too many
#: names in some year): the freeze
#: is held until the operator releases it (``lab_scheduler --release-pit-coverage
#: l8``, which makes the scheduler pass ``--accept-pit-coverage``). Operator
#: decision on top of the 2026-12-02 gate, per the 2026-11-30 registration.
PIT_REVIEW_EXIT = 5
#: Studies whose read needs per-member vendor fetches (``report["fetch"]``
#: keys). Their ``--freeze`` is also refused with ``--no-gate`` or a
#: non-registered ``--start`` (review lr011; the reads of L1, L3, L5, L6 and L9
#: froze before this rule, through the scheduler, which passes neither).
FETCHED_INPUTS: Dict[str, Tuple[str, ...]] = {"l7": ("events",), "l8": ("facts",)}
# L11's read (2026-12-21): a failed EDGAR fetch refuses the freeze, as L7 and L8.
FETCHED_INPUTS["l11"] = ("facts",)
FETCHED_INPUTS["l13"] = ("events",)  # L13 reads L7's /earnings rows (l13_announcement_return.md)
FETCHED_INPUTS["l15"] = ("events",)  # the same /earnings rows as L13 (l15_earnings_cycle.md)
FETCHED_INPUTS["l16"] = ("dividends",)  # FMP /dividends (l16_dividend_month.md)
FETCHED_INPUTS.update({"l18": ("facts",), "l20": ("facts",)})  # EDGAR company facts
#: Studies whose permanently failing fetches the operator can release by name (``--released-failed-symbols``).
RELEASABLE_STUDIES: Tuple[str, ...] = ("l15", "l16", "l18", "l20")
#: Wave 2's studies (L11 to L13, lab_guards.WAVE2_GROUP_FILES).
WAVE2_STUDIES: Tuple[str, ...] = tuple(s for s in STUDIES if lab_guards.family_of(STUDY_FILES[s]) == "wave2")


def takes_prefreeze_check(study: str) -> bool:
    """Whether ``study`` is in waves 2 to 5 (``lab_guards.OWN_LOTTERY_FAMILIES``). Its
    ``--freeze`` takes the same argument guard as FETCHED_INPUTS (L12 included) and the
    pre-freeze check ``_refuse_freeze_wave2`` (freeze safety, 2026-12-21: a failure mode that
    would otherwise freeze a write-once read is refused instead, and the scheduler retries
    it). Looked up when called, so registering a study in STUDY_FILES is all it needs."""
    return lab_guards.carries_own_lottery(STUDY_FILES.get(study))


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------

def read_candidates(conn: sqlite3.Connection) -> List[str]:
    """Every symbol ``price_bars`` holds, upper-cased and sorted."""
    rows = conn.execute("SELECT DISTINCT symbol FROM price_bars").fetchall()
    return sorted({str(r[0]).strip().upper() for r in rows if r and r[0]})


def read_candidates_file(path: Path) -> List[str]:
    """One symbol per line; ``#`` starts a comment."""
    out = set()
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        token = line.split("#", 1)[0].strip().upper()
        if token:
            out.add(token)
    return sorted(out)


def read_vix(conn: sqlite3.Connection) -> pd.Series:
    """FRED VIXCLS closes from ``macro_history`` (empty if the table or the
    series is missing; the crash filter then counts every month as unknown
    and the report says how many)."""
    try:
        rows = conn.execute(
            "SELECT date, value FROM macro_history WHERE series_id = 'VIXCLS' ORDER BY date"
        ).fetchall()
    except sqlite3.Error as exc:
        logger.warning("VIXCLS unavailable from macro_history: %s", exc)
        return pd.Series(dtype=float, name="VIXCLS")
    if not rows:
        return pd.Series(dtype=float, name="VIXCLS")
    idx = pd.to_datetime([str(r[0])[:10] for r in rows])
    vals = pd.to_numeric(pd.Series([r[1] for r in rows]), errors="coerce").to_numpy()
    return pd.Series(vals, index=idx, name="VIXCLS").dropna()


def read_fundamentals(conn: sqlite3.Connection, symbols: Iterable[str]) -> Dict[str, pd.DataFrame]:
    """Point-in-time ``fundamentals_history`` rows per symbol (read-only):
    ``report_date``, ``as_of_day`` (the day the row was written), ``eps``,
    ``debt_to_equity``, ``market_cap``. Rows with no ``report_date`` are
    left out, the same as ``HistoricalStore.get_fundamentals_asof``."""
    wanted = {str(s).upper() for s in symbols}
    try:
        rows = conn.execute(
            "SELECT symbol, report_date, substr(as_of, 1, 10), eps, debt_to_equity, market_cap "
            "FROM fundamentals_history WHERE report_date IS NOT NULL"
        ).fetchall()
    except sqlite3.Error as exc:
        logger.warning("fundamentals_history unavailable: %s", exc)
        return {}
    frame = pd.DataFrame(rows, columns=["symbol", *lab_quality.FUNDAMENTALS_COLUMNS])
    frame["symbol"] = frame["symbol"].astype(str).str.upper()
    frame = frame[frame["symbol"].isin(wanted)]
    if frame.empty:
        return {}
    frame["report_date"] = pd.to_datetime(frame["report_date"].astype(str).str[:10], errors="coerce")
    frame["as_of_day"] = pd.to_datetime(frame["as_of_day"], errors="coerce")
    for c in ("eps", "debt_to_equity", "market_cap"):
        frame[c] = pd.to_numeric(frame[c], errors="coerce")
    frame = frame.dropna(subset=["report_date", "as_of_day"])
    return {s: g.drop(columns="symbol").reset_index(drop=True) for s, g in frame.groupby("symbol")}


def edgar_fetch_facts(symbol: str) -> pd.DataFrame:
    """One symbol's EDGAR ratio history (``fetch_sneqr_quality_facts``,
    which never raises and returns an empty frame on any failure)."""
    from data.sneqr_quality_facts import fetch_sneqr_quality_facts

    return fetch_sneqr_quality_facts(symbol)


def load_edgar_facts(symbols: Sequence[str], fetch: FactsFetcher,
                     cache: Optional[Path], *, as_of: Optional[str] = None) -> Dict[str, pd.DataFrame]:
    """EDGAR ratio rows for ``symbols``, from ``cache`` when it holds them.

    The cache is keyed by symbol and only grows: a symbol already in it is
    not refetched. Fetches are one at a time, because the EDGAR client
    throttles to SEC's published rate limit.

    ``as_of`` is the last day of the bars the read uses. A cache fetched
    before that day lacks the filings made since, so it is not used and
    every symbol is fetched again; a cache fetched on or after it is safe,
    because each row is used only from its own filed date on.

    Only symbols that came back with facts are cached. The EDGAR client
    returns an empty frame for any failure, so an empty result may be a
    rate limit or an outage, and it is fetched again on the next run
    rather than kept as permanently missing.
    """
    held: Dict[str, pd.DataFrame] = {}
    if cache is not None and Path(cache).exists():
        payload = pd.read_pickle(cache)  # nosec B301 - the operator's own cache file, written by this script
        if isinstance(payload, dict) and payload.get("kind") == "edgar_sneqr_facts":
            cached_as_of = payload.get("as_of")
            if as_of is not None and (cached_as_of is None or str(cached_as_of) < str(as_of)):
                logger.info("EDGAR facts cache %s was fetched for %s, before %s; refetching",
                            cache, cached_as_of or "an unknown day", as_of)
            else:
                held = dict(payload["facts"])
                as_of = cached_as_of if as_of is None else max(str(as_of), str(cached_as_of))
    missing = [s for s in symbols if s not in held]
    for i, sym in enumerate(missing, 1):
        try:
            frame = fetch(sym)
        except Exception as exc:  # noqa: BLE001 -- per-symbol dead-letter
            logger.warning("no EDGAR facts for %s: %s", sym, exc)
            frame = None
        held[sym] = frame if frame is not None else pd.DataFrame(columns=["accrual_ratio", "gross_profitability"])
        if i % 50 == 0:
            logger.info("EDGAR facts: %d of %d fetched", i, len(missing))
    empty = [s for s in missing if held[s] is None or held[s].empty]
    if empty:
        logger.warning("EDGAR facts: %d of %d symbols came back empty; they are retried on the next run",
                       len(empty), len(missing))
    if cache is not None and len(empty) < len(missing):
        Path(cache).parent.mkdir(parents=True, exist_ok=True)
        keep = {s: f for s, f in held.items() if f is not None and not f.empty}
        pd.to_pickle({"kind": "edgar_sneqr_facts", "facts": keep, "as_of": as_of}, cache)
    return {s: held[s] for s in symbols}


#: The sector CSV ``data/sneqr_quality_facts.py::load_ticker_sectors`` reads.
REPO_ROOT = Path(__file__).resolve().parent.parent
SECTOR_CSV = REPO_ROOT / "forecasting" / "data" / "ticker_sectors.csv"


def default_sector_map() -> Dict[str, str]:
    from data.sneqr_quality_facts import load_ticker_sectors

    return load_ticker_sectors()


#: L2's own sector labels for names the shared map lacks (l2_ml_ranker.md, note
#: of 2026-12-22, item 2): FMP ``/profile`` sectors. Only L2 reads it.
L2_SECTOR_SUPPLEMENT_CSV = REPO_ROOT / "forecasting" / "data" / "ticker_sectors_l2_supplement.csv"


def l2_sector_map() -> Dict[str, str]:
    """:func:`default_sector_map` plus the L2 supplement for names it lacks (the
    shared label always wins; an unreadable supplement adds nothing). ``{}``
    when the shared map is empty, so the read still refuses."""
    base = default_sector_map()
    if not base:
        return base
    try:
        extra = pd.read_csv(L2_SECTOR_SUPPLEMENT_CSV).dropna(subset=["symbol", "sector"])
    except Exception as exc:  # noqa: BLE001 -- dead-letter: the coverage floor then decides
        logger.warning("L2 sector supplement unreadable: %s", exc)
        return base
    labels = {str(a): str(b).strip() for a, b in zip(extra["symbol"], extra["sector"]) if str(b).strip()}
    return {**labels, **base}


# --- PR 2b (plan .claude/fmp_bar_store_implementation_plan.md): bars come from
# the FMP bar store (data/eod_bar_store.py), never from a direct FMP call.
#: ``--bars-cache`` snapshot format: the store's data, keyed by its manifest.
SNAPSHOT_KIND = "eod_store_snapshot"


class BarsUnavailable(RuntimeError):
    """The store could not deliver a complete manifest for this read: nothing
    is built (fail closed). ``refused`` is the admission cause when the job was
    refused before any request (exit 75)."""

    def __init__(self, message: str, refused: Optional[str] = None) -> None:
        super().__init__(message)
        self.refused = refused


def _write_pickle_atomic(path: Path, obj: Any) -> None:
    """Temp file in the same folder, then ``os.replace``: a crash never leaves a
    partial pickle behind."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    os.close(fd)
    try:
        pd.to_pickle(obj, tmp)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def top_up_store(job_name: str, symbols: Sequence[str], variant: str, start: str, end: str) -> Optional[str]:
    """One admitted job bringing ``symbols`` through ``end`` in the bar store,
    with nothing read back; the reason it fell short, or None. Work the store
    already holds needs no admission."""
    from data import eod_bar_store as ebs

    manifest = ebs.get_store().run_job(job_name, list(symbols), [variant], start, end, echo=logger.info)
    return None if manifest.complete else manifest.summary()


def store_bars(symbols: List[str], start: str, end: str, cache: Optional[Path], *,
               job_name: str = "lab_backtest", force: bool = False) -> Dict[str, Any]:
    """The lab's bars from the FMP bar store: one admitted job tops the store up
    (only what it lacks), then an offline read. Raises :class:`BarsUnavailable`
    unless the manifest is complete, and for any store failure (a busy or
    broken store, no calendar): nothing is built and the next pass retries.
    ``cache`` is an atomic snapshot of the store's data, reused only while the
    manifest is unchanged; failing to write it only warns. ``"end"`` is the
    last final session served (an unfinished bar is never served)."""
    import sqlite3 as _sqlite3

    from data import eod_bar_store as ebs

    if not ebs.store_enabled():
        raise BarsUnavailable("EOD_BAR_STORE_ENABLED is off: the lab is stopped (it reads bars only from the "
                              "FMP bar store)")
    variants = [RETURNS_VARIANT, UNIVERSE_VARIANT]
    try:
        store = ebs.get_store()
        manifest = store.run_job(job_name, symbols, variants, start, end, force=force, echo=logger.info)
        if not manifest.complete:
            raise BarsUnavailable(f"bars unavailable: {manifest.summary()}", refused=manifest.refused)
        if cache is not None and Path(cache).exists():
            try:
                payload = pd.read_pickle(cache)  # nosec B301 - this script's own snapshot file
            except Exception as exc:  # noqa: BLE001 -- an unreadable snapshot is rebuilt from the store
                logger.warning("bars snapshot %s unreadable (%s); reading the store", cache, exc)
                payload = None
            if isinstance(payload, dict) and payload.get("kind") == SNAPSHOT_KIND \
                    and payload.get("manifest_sha") == manifest.manifest_sha:
                logger.info("using the bars snapshot %s (manifest %s)", cache, manifest.manifest_sha[:12])
                return dict(payload["data"])
        e = manifest.end
        data: Optional[Dict[str, Any]] = None
        for _attempt in range(2):
            adj = store.read_wide(symbols, RETURNS_VARIANT, start, e)
            raw = store.read_wide(symbols, UNIVERSE_VARIANT, start, e)
            vol = store.read_wide(symbols, UNIVERSE_VARIANT, start, e, column="Volume")
            # The three reads are separate transactions: a concurrent full
            # refetch could re-adjust a symbol between them. The manifest is
            # recomputed after the read and must be unchanged (review finding f).
            after = store.manifest(symbols, variants, start, e)
            if after.complete and after.manifest_sha == manifest.manifest_sha:
                data = {"adj_close": adj, "raw_close": raw, "raw_volume": vol, "requested": len(symbols),
                        "fetched_returns": int(len(adj.columns)), "fetched_universe": int(len(raw.columns)),
                        "end": e, "manifest_sha": manifest.manifest_sha, "epoch_sha": manifest.epoch_sha,
                        "universe_sha": manifest.universe_sha}
                break
            logger.warning("the bar store changed during the read (manifest %s -> %s); reading again",
                           manifest.manifest_sha[:12], after.manifest_sha[:12])
            manifest = after
            if not manifest.complete:
                raise BarsUnavailable(f"bars unavailable: {manifest.summary()}")
        if data is None:
            raise BarsUnavailable("the bar store kept changing during the read; nothing built")
    except BarsUnavailable:
        raise
    except (ebs.EodBarsUnavailable, _sqlite3.Error, RuntimeError, ValueError, OSError) as exc:
        raise BarsUnavailable(f"bar store failure ({type(exc).__name__}: {exc})") from exc
    if cache is not None:
        try:
            _write_pickle_atomic(Path(cache), {"kind": SNAPSHOT_KIND, "manifest_sha": manifest.manifest_sha,
                                               "manifest": manifest.to_dict(), "data": data})
        except OSError as exc:  # the read is complete; the snapshot is only a convenience
            logger.warning("bars snapshot %s not written (%s); the read stands", cache, exc)
    return data


def wide(bars: Dict[str, pd.DataFrame], column: str) -> pd.DataFrame:
    """Dates by symbols for one OHLCV column."""
    series = {s: f[column] for s, f in bars.items() if column in f.columns}
    if not series:
        return pd.DataFrame()
    return pd.DataFrame(series).sort_index()


def _accepts_job(fetch: Callable[..., Any]) -> bool:
    import inspect

    try:
        params = inspect.signature(fetch).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == "job" or p.kind is inspect.Parameter.VAR_KEYWORD for p in params)


def admit_bars_job(name: str, symbols: Sequence[str], start: str, end: str, *, variants: int,
                   force: bool = False) -> Any:
    """Admit one FMP bulk job for ``symbols`` x ``variants`` daily-bar windows
    (plan §4.3: symbols x variants x rows x 140 B, plus a 10% allowance for
    estimate error). Prints the reservation and the remaining budget to stderr
    before anything is fetched. Raises ``fmp_usage.NotAdmitted`` (exit 75)
    unless the WHOLE list is admitted: without the bar store (PR 2b) a prefix
    could not be kept, so fetching one would only spend budget."""
    from data import fmp_usage

    per_symbol = fmp_usage.estimate_eod_bytes(start, end, variants=variants)
    estimates = {s: per_symbol for s in symbols}
    allowance_mb = max(1.0, 0.1 * per_symbol * len(estimates) / fmp_usage.MB)
    job = fmp_usage.admit(name, estimates, refetch_allowance_mb=allowance_mb, force=force)
    print(job.describe(), file=sys.stderr)
    return job.require_complete()


def load_bars(
    symbols: List[str],
    start: str,
    end: str,
    fetch: Optional[BarsFetcher] = None,
    cache: Optional[Path] = None,
    *,
    match_end: bool = True,
    force: bool = False,
    job_name: str = "lab_backtest",
) -> Dict[str, Any]:
    """Return ``{"adj_close", "raw_close", "raw_volume", "requested",
    "fetched_returns", "fetched_universe", "end"}`` (plus the store's
    ``manifest_sha`` / ``epoch_sha`` / ``universe_sha``).

    ``fetch=None`` (production) reads the FMP bar store (:func:`store_bars`):
    the store is the cache, and ``cache`` is only its atomic snapshot. The
    store's job is admitted through ``data.fmp_usage`` (PR 2a) for the largest
    prefix that fits; anything short of a complete manifest raises
    :class:`BarsUnavailable` and nothing is built.

    An injected ``fetch`` (tests) bypasses the store and keeps the old
    request-keyed pickle: ``cache`` is used when it exists and matches the
    request, and written (atomically) after a fetch. ``match_end=False`` (the
    operator gave no ``--end``) reuses such a cache made for the same symbols,
    start and variants whatever day it ended on, so a coverage run and the read
    made on a later day use the same bars; the returned ``"end"`` is the cached
    one. Only a cache that was itself made without ``--end`` is reused this way.
    Such a fetch first needs an admitted FMP job for every symbol in both
    variants (``admit_bars_job``; ``force`` lifts only the bulk-hours rule). A
    refusal raises ``data.fmp_usage.NotAdmitted`` before any request, and
    nothing is written.
    """
    if fetch is None:
        return store_bars(symbols, start, end, cache, job_name=job_name, force=force)
    key = {"symbols": symbols, "start": start, "end": end,
           "variants": [RETURNS_VARIANT, UNIVERSE_VARIANT]}
    if cache is not None and Path(cache).exists():
        payload = pd.read_pickle(cache)  # nosec B301 - the operator's own cache file, written by this script
        cached_key = payload.get("key") if isinstance(payload, dict) else None
        same = cached_key == key
        if not same and not match_end and isinstance(cached_key, dict) and payload.get("end_defaulted"):
            same = {k: v for k, v in cached_key.items() if k != "end"} == {k: v for k, v in key.items() if k != "end"}
        if same and match_end and not bars_reach(payload.get("data") or {}, end):
            # lr030: a cache written before the fix could hold bars that stop short
            # of the end it is named for; it is never served for that end.
            logger.warning("cache %s does not reach %s's last session; refetching", cache, end)
            same = False
        if same:
            logger.info("using cached bars from %s (ending %s)", cache, cached_key.get("end"))
            data = dict(payload["data"])
            data["end"] = cached_key.get("end")
            return data
        logger.info("cache %s was made for a different request; refetching", cache)
    job = admit_bars_job("lab_backtest.load_bars", symbols, start, end, variants=2, force=force)
    try:
        kw = {"job": job} if (job.metered and _accepts_job(fetch)) else {}
        adj = fetch(symbols, start, end, RETURNS_VARIANT, **kw)
        raw = fetch(symbols, start, end, UNIVERSE_VARIANT, **kw)
    finally:
        job.close()
    data = {
        "adj_close": wide(adj, "Close"),
        "raw_close": wide(raw, "Close"),
        "raw_volume": wide(raw, "Volume"),
        "requested": len(symbols),
        "fetched_returns": len(adj),
        "fetched_universe": len(raw),
        "end": end,
    }
    if cache is not None and match_end and not bars_reach(data, end):
        # lr030: never cache under an end date the bars do not reach (a vendor
        # lag, or a session still forming); the next run fetches again.
        logger.warning("bars for %s do not reach its last session; %s not written", end, cache)
    elif cache is not None:
        _write_pickle_atomic(Path(cache), {"key": key, "data": data, "end_defaulted": not match_end})
    return data


def last_session_on_or_before(end: str) -> Optional[date]:
    """The last NYSE session on or before ``end``; None when the holiday
    calendar is unavailable."""
    from shared.market_hours import is_nyse_trading_day

    d = date.fromisoformat(str(end)[:10])
    for _ in range(15):
        ok = is_nyse_trading_day(d)
        if ok is None:
            return None
        if ok:
            return d
        d -= timedelta(days=1)
    return None


def bars_reach(data: Mapping[str, Any], end: str) -> bool:
    """Whether both close frames have a bar on the last NYSE session on or
    before ``end``. False when the calendar is unavailable (nothing cached)."""
    last = last_session_on_or_before(end)
    if last is None:
        return False
    for col in ("adj_close", "raw_close"):
        frame = data.get(col)
        if not isinstance(frame, pd.DataFrame) or frame.empty:
            return False
        if pd.Timestamp(frame.index.max()).date() < last:
            return False
    return True


# ---------------------------------------------------------------------------
# The read
# ---------------------------------------------------------------------------

def _window(series: pd.Series, start: Optional[pd.Timestamp]) -> pd.Series:
    s = series.dropna()
    return s.loc[start:] if start is not None else s


def compare(treatment: pd.Series, control: pd.Series, start: Optional[pd.Timestamp],
            seed: int = lab_stats.DEFAULT_SEED, n_draws: int = lab_stats.DEFAULT_N_DRAWS) -> Dict[str, Any]:
    """d_t = treatment - control on their common days from ``start``, with
    the bootstrap, the arms' correlation and the detectable Sharpe gain."""
    a = _window(treatment, start)
    b = _window(control, start)
    frame = pd.concat([a.rename("t"), b.rename("c")], axis=1, join="inner").dropna()
    d = frame["t"] - frame["c"]
    boot = lab_stats.moving_block_bootstrap_mean(d, seed=seed, n_draws=n_draws)
    rho = lab_stats.return_correlation(frame["t"], frame["c"])
    years = len(frame) / lab_stats.TRADING_DAYS_PER_YEAR
    return {
        "d_t": boot,
        "rho": rho,
        "years": years,
        "detectable_sharpe_gain": lab_stats.detectable_sharpe_gain(years, rho) if rho is not None else None,
        "sharpe_treatment": lab_stats.annualized_sharpe(frame["t"]),
        "sharpe_control": lab_stats.annualized_sharpe(frame["c"]),
        "max_drawdown_treatment": lab_stats.max_drawdown(frame["t"]),
        "max_drawdown_control": lab_stats.max_drawdown(frame["c"]),
    }


def equal_weight_book(data: Dict[str, Any], ew_universe: Dict[str, Any], cost_model: Any) -> "lab_books.BookResult":
    """``lab/control/equal_weight`` (the shared monthly book L5, L6 and L9 use)
    on this read's own bars."""
    cal = ew_universe["calendar"]
    return lab_books.simulate_book(
        "equal_weight", data["adj_close"].reindex(cal),
        lab_price_books.equal_weight_schedule(cal, ew_universe["universe"]), cost_model, SLEEVE_CASH,
        data["raw_close"].reindex(cal))


def equal_weight_guard_input(treatment: "lab_books.BookResult", equal_weight: "lab_books.BookResult",
                             comparison_start: Optional[pd.Timestamp], guard_start: Optional[pd.Timestamp], *,
                             seed: int = lab_stats.DEFAULT_SEED,
                             n_draws: int = lab_stats.DEFAULT_N_DRAWS) -> Dict[str, Any]:
    """Guard B's input (lab_README.md, 2026-11-25): the treatment's e_t against
    ``lab/control/equal_weight`` over the window L9's lottery is computed on,
    from the later of the group's comparison start and ``guard_start`` (L9's
    common start, which the scheduler reads from L9's frozen coverage) to the
    read's end. Exploratory; it never changes the group's decision rule.
    ``scripts/lab_guards.py`` checks that L9's window starts on the same day."""
    w0 = comparison_start
    if comparison_start is not None and guard_start is not None:
        w0 = max(comparison_start, guard_start)
    out: Dict[str, Any] = {"control_sleeve_id": lab_price_books.EQUAL_WEIGHT_SLEEVE_ID,
                           "window_start": str(w0.date()) if w0 is not None else None,
                           "l9_common_start": str(guard_start.date()) if guard_start is not None else None,
                           "equal_weight_first_fill": (str(equal_weight.start.date())
                                                       if equal_weight.start is not None else None)}
    if w0 is None or equal_weight.start is None or equal_weight.start >= w0:
        out["reason"] = ("unavailable: the equal-weight book is not invested before the guard window "
                         "starts")
        return out
    out.update(compare(treatment.returns, equal_weight.returns, w0, seed, n_draws))
    return out


#: lab_README.md dated note of 2026-11-27 ("relative drawdown leg"): an arm whose
#: max drawdown is 30% or more still passes the drawdown leg if it is no more
#: than this many points (as a fraction) deeper than SPY's over the same days.
#: The same 15 points as the lab's paper safety stop against a control.
LAB_RELATIVE_DRAWDOWN_POINTS: float = 0.15
#: Float rounding guard at the relative leg's boundary (as the safety stops use).
_BOUNDARY_TOL: float = 1e-12
#: The words a lab gate verdict is read on (frozen reads carry them).
LAB_GATE_BASIS = lab_stats.LAB_GATE_BASIS


def _finite(x: Any) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def lab_gate_verdict(summary: Dict[str, Any], arm_returns: pd.Series,
                     benchmark: Optional[pd.Series]) -> Dict[str, Any]:
    """The lab's gate verdict from a harness summary (lab_README rule 4 with the
    2026-11-27 relative drawdown leg).

    Passes only if DSR > ``DSR_MIN``, net Sharpe > ``NET_SHARPE_MIN``, the stress
    and universe-coverage flags are not False, and the drawdown leg passes:
    the harness's max drawdown below ``MAX_DRAWDOWN_MAX`` (absolute, as before)
    OR the arm's max drawdown over its window no more than
    ``LAB_RELATIVE_DRAWDOWN_POINTS`` deeper than ``benchmark``'s (SPY) on the
    same days. It can pass an arm the plain harness gate fails only through
    that relative leg. Without a usable benchmark the relative leg is None and
    only the absolute leg counts (fail closed). Never raises."""
    from validation.thresholds import DSR_MIN, MAX_DRAWDOWN_MAX, NET_SHARPE_MIN

    dsr, sharpe, dd = (_finite(summary.get(k)) for k in ("dsr", "sharpe", "max_drawdown"))
    dsr_pass = dsr is not None and dsr > DSR_MIN
    sharpe_pass = sharpe is not None and sharpe > NET_SHARPE_MIN
    abs_pass = dd is not None and dd < MAX_DRAWDOWN_MAX
    arm_dd = bench_dd = None
    rel_pass: Optional[bool] = None
    rel_reason = None
    a = lab_stats._clean(arm_returns) if arm_returns is not None else pd.Series(dtype=float)
    b = (lab_stats._clean(benchmark).reindex(a.index).dropna()
         if benchmark is not None and len(a) else pd.Series(dtype=float))
    if len(b) < lab_stats.MIN_OBS:
        rel_reason = (f"SPY returns cover {len(b)} of the arm's {len(a)} days (need {lab_stats.MIN_OBS}); "
                      "only the absolute leg counts")
    else:
        common = a.reindex(b.index)
        arm_dd, bench_dd = lab_stats.max_drawdown(common), lab_stats.max_drawdown(b)
        if arm_dd is None or bench_dd is None:
            rel_reason = "drawdown not measurable; only the absolute leg counts"
        else:
            # "No more than 15 points deeper" passes at exactly 15: the 1e-12 guard
            # keeps float rounding (-0.18 - 0.15 = -0.32999999999999996) from
            # failing an arm exactly on the boundary (lr038).
            rel_pass = bool(arm_dd >= bench_dd - LAB_RELATIVE_DRAWDOWN_POINTS - _BOUNDARY_TOL)
    dd_pass = abs_pass or rel_pass is True
    deployable = bool(dsr_pass and sharpe_pass and dd_pass
                      and summary.get("stress_gate_passed") is not False
                      and summary.get("universe_coverage_ok") is not False)
    return {
        "deployable": deployable,
        "dsr_pass": dsr_pass,
        "sharpe_pass": sharpe_pass,
        "drawdown_absolute_pass": abs_pass,
        "drawdown_relative_pass": rel_pass,
        "drawdown_relative_reason": rel_reason,
        # Negative fractions over the same days (lab_stats.max_drawdown).
        "drawdown_window": arm_dd,
        "benchmark_drawdown": bench_dd,
        "benchmark": CALENDAR_SYMBOL,
        "relative_drawdown_points": LAB_RELATIVE_DRAWDOWN_POINTS,
    }


def gate_book(book: lab_books.BookResult, start: Optional[pd.Timestamp], study: str,
              reports_dir: Path, harness_cls: Any = None, cost_model: Any = None,
              n_cpcv_splits: int = 6, n_test_splits: int = 2,
              benchmark: Optional[pd.Series] = None) -> Dict[str, Any]:
    """Run one arm through the harness gate and read it by the lab's rule
    (``lab_gate_verdict``; ``benchmark`` is SPY's daily return). Never raises:
    a failure is returned as ``{"deployable": False, "error": ...}``."""
    name = f"lab_{study}_{book.name}"
    try:
        if harness_cls is None:
            from validation.harness import StrategyValidationHarness as harness_cls  # noqa: N813
        if cost_model is None:
            from execution.cost_model import TieredCostModel

            cost_model = TieredCostModel()
        from scripts.refresh_validations import _make_strategy_fn

        r = _window(book.returns, start)
        if len(r) < lab_stats.MIN_OBS:
            raise RuntimeError(f"only {len(r)} days of returns")
        X = pd.DataFrame({
            "exposure": book.exposure.reindex(r.index).fillna(0.0),
            "cost": book.costs.reindex(r.index).fillna(0.0),
        }, index=r.index)
        strategy_fn = _make_strategy_fn({book.name: r}, turnover=0.0)
        reports_dir.mkdir(parents=True, exist_ok=True)
        harness = harness_cls(
            strategy_fn=strategy_fn,
            # The names the arm held at any fill: what its universe really was.
            universe_fn=lambda *_, u=sorted({s for v in book.holdings.values() for s in v}): u,
            cost_model=cost_model,
            n_cpcv_splits=n_cpcv_splits,
            n_test_splits=n_test_splits,
            reports_dir=str(reports_dir),
            record_to_history_db=False,
        )
        report = harness.run(
            start_date=str(r.index[0].date()),
            end_date=str(r.index[-1].date()),
            X=X,
            y=r,
            strategy_name=name,
        )
        summary = report.to_summary_dict()
        keep = ("deployable", "sharpe", "dsr", "max_drawdown", "report_date")
        out = {k: summary.get(k) for k in keep}
        # PBO ranks the in-sample best of several configurations against the
        # out-of-sample median. An arm is one configuration, so the best is
        # the median and PBO is 0 by construction: it is reported as not
        # measurable, never as a pass (lab_README.md dated note, 2026-11-25).
        out["pbo"] = None
        out["pbo_note"] = "not measurable: one configuration per arm, so the harness's PBO is 0 by construction"
        out["harness_pbo"] = summary.get("pbo")
        out["n_trials"] = 1
        # The harness's own verdict (30% absolute drawdown) is kept for the record;
        # the lab reads its rule 4 with the relative drawdown leg.
        out["harness_deployable"] = summary.get("deployable")
        out.update(lab_gate_verdict(summary, r, benchmark))
        out["gate_basis"] = LAB_GATE_BASIS
        out["dsr_single_trial_correction_enabled"] = dsr_single_trial_setting()
        return out
    except Exception as exc:  # noqa: BLE001 -- a gate failure is a result, not a crash
        logger.error("gate failed for %s: %s", name, exc, exc_info=True)
        return {"deployable": False, "error": str(exc),
                "dsr_single_trial_correction_enabled": dsr_single_trial_setting()}


def dsr_single_trial_setting() -> Optional[bool]:
    """``settings.VALIDATION_DSR_SINGLE_TRIAL_CORRECTION_ENABLED`` as the harness
    saw it: it changes a one-trial arm's DSR (``validation/metrics.py``), so every
    gate block records it. ``None`` when settings cannot be read (never a guess)."""
    try:
        from settings import settings

        return bool(settings.VALIDATION_DSR_SINGLE_TRIAL_CORRECTION_ENABLED)
    except Exception:  # noqa: BLE001 -- a record, never a reason to fail the gate
        return None


def run_l1(data: Dict[str, Any], vix: pd.Series, exclusions: Iterable[str], exclusions_sha: Optional[str],
           cost_model: Any, *, seed: int = lab_stats.DEFAULT_SEED,
           n_draws: int = lab_stats.DEFAULT_N_DRAWS, gate: Optional[Callable[..., Dict[str, Any]]] = None,
           rule: UniverseRule = UniverseRule(),
           ew_universe: Optional[Dict[str, Any]] = None,
           guard_start: Optional[pd.Timestamp] = None) -> Dict[str, Any]:
    """Build L1's books from loaded bars and compute its read. With
    ``ew_universe`` (``price_universe``'s result) it also reports guard B's
    input, ``guard_inputs.e_t_vs_equal_weight``."""
    u = l1_universe(data, exclusions, exclusions_sha, rule)
    calendar = u["calendar"]
    closes = data["adj_close"].reindex(calendar)
    raw = data["raw_close"]
    # The crash filter reads SPY's price level, as the study registers it,
    # so it gets the as-traded closes; the adjusted series is the calendar.
    spy_price = raw[CALENDAR_SYMBOL].reindex(calendar)
    trade_prices = raw.reindex(calendar)
    universe, uni_diag = u["universe"], u["diagnostics"]
    built = lab_books.build_l1_books(closes, universe, spy_price, vix, cost_model, sleeve_cash=SLEEVE_CASH,
                                     trade_prices=trade_prices)
    books: Dict[str, lab_books.BookResult] = built["books"]
    t0 = built["comparison_start"]
    sub0 = max(pd.Timestamp(SUBPERIOD_START), t0) if t0 is not None else None

    report: Dict[str, Any] = {
        "study": "l1_momentum",
        "labels": {"treatment": "managed", "control": "raw"},
        "primary": "d_t = managed - raw, net daily return",
        "comparison_start": str(t0.date()) if t0 is not None else None,
        "primary_read": compare(books["managed"].returns, books["raw"].returns, t0, seed, n_draws),
        "subperiod_2015": compare(books["managed"].returns, books["raw"].returns, sub0, seed, n_draws),
        "exploratory": {
            "managed_vs_control": compare(books["managed"].returns, books["control"].returns, t0, seed, n_draws),
            "raw_vs_control": compare(books["raw"].returns, books["control"].returns, t0, seed, n_draws),
            "band_only_vs_raw": compare(books["band_only"].returns, books["raw"].returns, t0, seed, n_draws),
            "crash_filter_months": built["crash_filter_months"],
            "vix_unknown_months": built["vix_unknown_months"],
        },
        # Every arm summarized over the comparison window, like the read.
        "arms": {k: b.summary(t0) for k, b in books.items()},
        "params": asdict(built["params"]),
        "universe": {
            "rule": asdict(rule),
            "exclusions_sha256": exclusions_sha,
            "rebalances": len(uni_diag),
            "short_rebalances": int(sum(1 for d in uni_diag if d["short_by"] > 0)),
            "min_size": int(min((d["size"] for d in uni_diag), default=0)),
            "by_rebalance": uni_diag,
        },
        "exposure_log": built["exposure_log"],
    }
    if ew_universe is not None:
        report["guard_inputs"] = {"e_t_vs_equal_weight": equal_weight_guard_input(
            books["managed"], equal_weight_book(data, ew_universe, cost_model), t0, guard_start,
            seed=seed, n_draws=n_draws)}
    if gate is not None:
        report["gate"] = {arm: gate(books[arm], t0) for arm in ("raw", "managed", "control")}
    return report


def lab_calendar(data: Dict[str, Any], extra_sessions: Iterable[Any] = ()) -> pd.DatetimeIndex:
    """The trading calendar: the sessions SPY's adjusted closes cover, plus
    ``extra_sessions`` (dates with no prices). Only the live lab sleeves pass
    ``extra_sessions`` (``scripts/lab_sleeve_build.py``): the next NYSE session
    after the last bar, so the last bar's month or week is seen as complete and
    its fill day is known. No price is ever added for those dates. Raises when
    SPY is missing."""
    adj = data["adj_close"]
    if CALENDAR_SYMBOL not in adj.columns or adj[CALENDAR_SYMBOL].dropna().empty:
        raise RuntimeError("SPY bars are missing; they are the trading calendar")
    cal = pd.DatetimeIndex(adj[CALENDAR_SYMBOL].dropna().index)
    extra = pd.DatetimeIndex([pd.Timestamp(d).normalize() for d in extra_sessions])
    if len(extra):
        cal = cal.union(extra)
    return pd.DatetimeIndex(sorted(cal.unique()))


def l1_universe(data: Dict[str, Any], exclusions: Iterable[str], exclusions_sha: Optional[str],
                rule: UniverseRule = UniverseRule(), *, extra_sessions: Iterable[Any] = (),
                results_out: Optional[Dict[pd.Timestamp, Any]] = None) -> Dict[str, Any]:
    """L1's calendar, monthly signal days and point-in-time universe. The
    first signal day needs a full universe window and 12-1 momentum."""
    raw = data["raw_close"]
    calendar = lab_calendar(data, extra_sessions)
    if CALENDAR_SYMBOL not in raw.columns or raw[CALENDAR_SYMBOL].dropna().empty:
        raise RuntimeError("SPY's as-traded closes are missing; the crash filter reads SPY's price level")
    first_ok = calendar[min(len(calendar) - 1, max(rule.window, 252))]
    signals = lab_books.month_end_signal_days(calendar, start=first_ok)
    universe, diag = lab_books.pit_universe(
        data["raw_close"], data["raw_volume"], calendar, signals,
        rule=rule, exclusions=exclusions, exclusions_sha256=exclusions_sha, results_out=results_out,
    )
    members = sorted({m for v in universe.values() for m in v})
    return {"calendar": calendar, "signals": signals, "universe": universe, "diagnostics": diag,
            "members": members, "rule": rule, "exclusions_sha256": exclusions_sha}


def l3_universe(data: Dict[str, Any], exclusions: Iterable[str], exclusions_sha: Optional[str],
                rule: UniverseRule = UniverseRule(), *, extra_sessions: Iterable[Any] = (),
                results_out: Optional[Dict[pd.Timestamp, Any]] = None) -> Dict[str, Any]:
    """L3's calendar, quarterly signal days and point-in-time universe.

    Separate from :func:`run_l3` because the EDGAR facts are fetched only for
    the names that are ever in the universe, which needs the universe first.
    """
    calendar = lab_calendar(data, extra_sessions)
    first_ok = calendar[min(len(calendar) - 1, max(rule.window, lab_quality.L3Params().low_vol_window + 1))]
    signals = lab_books.month_end_signal_days(calendar, months=lab_quality.REBALANCE_MONTHS, start=first_ok)
    universe, diag = lab_books.pit_universe(
        data["raw_close"], data["raw_volume"], calendar, signals,
        rule=rule, exclusions=exclusions, exclusions_sha256=exclusions_sha, results_out=results_out,
    )
    members = sorted({m for v in universe.values() for m in v})
    return {"calendar": calendar, "signals": signals, "universe": universe, "diagnostics": diag,
            "members": members, "rule": rule, "exclusions_sha256": exclusions_sha}


def _universe_block(u: Dict[str, Any]) -> Dict[str, Any]:
    diag = u["diagnostics"]
    return {
        "rule": asdict(u["rule"]),
        "exclusions_sha256": u["exclusions_sha256"],
        "rebalances": len(diag),
        "short_rebalances": int(sum(1 for d in diag if d["short_by"] > 0)),
        "min_size": int(min((d["size"] for d in diag), default=0)),
        "names_ever_in": len(u["members"]),
        "by_rebalance": diag,
    }


def _sector_coverage(members: Sequence[str], sector_of: Dict[str, str]) -> Dict[str, Any]:
    labelled = [m for m in members if sector_of.get(m)]
    counts: Dict[str, int] = {}
    for m in labelled:
        counts[str(sector_of[m])] = counts.get(str(sector_of[m]), 0) + 1
    return {"names": len(members), "with_sector": len(labelled), "by_sector": dict(sorted(counts.items()))}


def run_l3(data: Dict[str, Any], u: Dict[str, Any], edgar_facts: Dict[str, pd.DataFrame],
           fundamentals: Dict[str, pd.DataFrame], sector_of: Dict[str, str], cost_model: Any, *,
           seed: int = lab_stats.DEFAULT_SEED, n_draws: int = lab_stats.DEFAULT_N_DRAWS,
           gate: Optional[Callable[..., Dict[str, Any]]] = None, coverage_only: bool = False,
           peer_groups_fn: Optional[Callable[..., Any]] = None,
           ew_universe: Optional[Dict[str, Any]] = None,
           guard_start: Optional[pd.Timestamp] = None) -> Dict[str, Any]:
    """Build L3's books and compute its read. With ``coverage_only`` the
    report holds the input coverage and the universe, and no returns."""
    closes = data["adj_close"].reindex(u["calendar"])
    raw_close = data["raw_close"].reindex(u["calendar"])
    built = lab_quality.build_l3_books(
        closes, raw_close, u["universe"], edgar_facts, fundamentals, sector_of, cost_model,
        sleeve_cash=SLEEVE_CASH, peer_groups_fn=peer_groups_fn, min_start=pd.Timestamp(L3_STUDY_START),
        coverage_only=coverage_only,
    )
    report: Dict[str, Any] = {
        "study": "l3_quality",
        "labels": {"treatment": "quality", "control": "multifactor"},
        "primary": "d_t = quality - multifactor, net daily return",
        "coverage_by_year": lab_quality.coverage_by_year(built["coverage"]),
        "sectors": _sector_coverage(u["members"], sector_of),
        "params": asdict(built["params"]),
        "universe": _universe_block(u),
    }
    if coverage_only:
        report["coverage_only"] = True
        return report
    books: Dict[str, lab_books.BookResult] = built["books"]
    t0 = built["comparison_start"]
    sub0 = max(pd.Timestamp(SUBPERIOD_START), t0) if t0 is not None else None
    report.update({
        "comparison_start": str(t0.date()) if t0 is not None else None,
        "primary_read": compare(books["quality"].returns, books["multifactor"].returns, t0, seed, n_draws),
        "subperiod_2015": compare(books["quality"].returns, books["multifactor"].returns, sub0, seed, n_draws),
        "exploratory": {
            "quality_vs_control": compare(books["quality"].returns, books["control"].returns, t0, seed, n_draws),
            "multifactor_vs_control": compare(books["multifactor"].returns, books["control"].returns, t0, seed, n_draws),
        },
        # Every arm summarized over the comparison window, like the read.
        "arms": {k: b.summary(t0) for k, b in books.items()},
        "coverage_by_rebalance": built["coverage"],
    })
    if ew_universe is not None:
        report["guard_inputs"] = {"e_t_vs_equal_weight": equal_weight_guard_input(
            books["quality"], equal_weight_book(data, ew_universe, cost_model), t0, guard_start,
            seed=seed, n_draws=n_draws)}
    if gate is not None:
        report["gate"] = {arm: gate(books[arm], t0) for arm in ("quality", "multifactor", "control")}
    return report


def price_universe(data: Dict[str, Any], exclusions: Iterable[str], exclusions_sha: Optional[str],
                   rule: UniverseRule = UniverseRule(), *, extra_sessions: Iterable[Any] = (),
                   results_out: Optional[Dict[pd.Timestamp, Any]] = None) -> Dict[str, Any]:
    """L5 and L6's calendar and monthly point-in-time universe (as L1's)."""
    calendar = lab_calendar(data, extra_sessions)
    first_ok = calendar[min(len(calendar) - 1, rule.window)]
    signals = lab_books.month_end_signal_days(calendar, start=first_ok)
    universe, diag = lab_books.pit_universe(
        data["raw_close"], data["raw_volume"], calendar, signals,
        rule=rule, exclusions=exclusions, exclusions_sha256=exclusions_sha, results_out=results_out,
    )
    members = sorted({m for v in universe.values() for m in v})
    return {"calendar": calendar, "signals": signals, "universe": universe, "diagnostics": diag,
            "members": members, "rule": rule, "exclusions_sha256": exclusions_sha}


def run_price_study(study: str, data: Dict[str, Any], u: Dict[str, Any], cost_model: Any, *,
                    seed: int = lab_stats.DEFAULT_SEED, n_draws: int = lab_stats.DEFAULT_N_DRAWS,
                    gate: Optional[Callable[..., Dict[str, Any]]] = None,
                    coverage_only: bool = False,
                    guard_start: Optional[pd.Timestamp] = None) -> Dict[str, Any]:
    """Build L5's or L6's books against the shared equal-weight control and
    compute the read. With ``coverage_only`` the report holds each arm's
    membership counts and name turnover, and no returns."""
    if study not in PRICE_STUDIES:
        raise ValueError(f"not a price study: {study}")
    trt = PRICE_STUDIES[study]
    cal = u["calendar"]
    closes = data["adj_close"].reindex(cal)
    trade_prices = data["raw_close"].reindex(cal)
    if study == "l5":
        params: Any = lab_price_books.L5Params()
        sch = lab_price_books.l5_schedules(closes, u["universe"], params)
    else:
        params = lab_price_books.L6Params()
        sch = lab_price_books.l6_schedules(closes, u["universe"], params)
    report: Dict[str, Any] = {
        "study": STUDY_FILES[study],
        "labels": {"treatment": trt, "control": "equal_weight"},
        "control_sleeve_id": lab_price_books.EQUAL_WEIGHT_SLEEVE_ID,
        "primary": f"d_t = {trt} - equal_weight, net daily return",
        "params": asdict(params),
        "universe": _universe_block(u),
        "membership": {
            # From the first fill that holds names, as the books trade it:
            # L6's empty warm-up months are not counted (batch review #7).
            trt: lab_price_books.name_turnover(lab_price_books.from_first_holding(sch[trt])),
            "equal_weight": lab_price_books.name_turnover(
                lab_price_books.equal_weight_schedule(cal, u["universe"])),
            "by_signal": sch["log"],
        },
    }
    if coverage_only:
        report["coverage_only"] = True
        return report
    build = lab_price_books.build_l5_books if study == "l5" else lab_price_books.build_l6_books
    built = build(closes, u["universe"], cost_model, sleeve_cash=SLEEVE_CASH, params=params,
                  trade_prices=trade_prices)
    books: Dict[str, lab_books.BookResult] = built["books"]
    t0 = built["comparison_start"]
    sub0 = max(pd.Timestamp(SUBPERIOD_START), t0) if t0 is not None else None
    exploratory: Dict[str, Any] = {
        "gross_d_t": compare(books[trt].gross_returns, books["equal_weight"].gross_returns, t0, seed, n_draws),
        f"{trt}_vs_control": compare(books[trt].returns, books["control"].returns, t0, seed, n_draws),
    }
    if study == "l5":
        exploratory["earnings_week_cut"] = (
            "not computed: needs the FMP /earnings events cache that L7's coverage pass (lab PR 2) builds")
    else:
        exploratory["beta_alpha_vs_equal_weight"] = lab_price_books.beta_alpha(
            books[trt].returns, books["equal_weight"].returns, t0)
        exploratory["overlap_with_l3_multifactor"] = (
            "not computed: needs L3's books, which this run does not build")
    report.update({
        "comparison_start": str(t0.date()) if t0 is not None else None,
        "primary_read": compare(books[trt].returns, books["equal_weight"].returns, t0, seed, n_draws),
        "subperiod_2015": compare(books[trt].returns, books["equal_weight"].returns, sub0, seed, n_draws),
        "exploratory": exploratory,
        "arms": {k: b.summary(t0) for k, b in books.items()},
        "guard_inputs": {"e_t_vs_equal_weight": equal_weight_guard_input(
            books[trt], books["equal_weight"], t0, guard_start, seed=seed, n_draws=n_draws)},
    })
    if gate is not None:
        report["gate"] = {arm: gate(books[arm], t0) for arm in (trt, "equal_weight", "control")}
    return report


def run_l12(data: Dict[str, Any], u: Dict[str, Any], cost_model: Any, *,
            seed: int = lab_stats.DEFAULT_SEED, n_draws: int = lab_stats.DEFAULT_N_DRAWS,
            gate: Optional[Callable[..., Dict[str, Any]]] = None, coverage_only: bool = False,
            guard_start: Optional[pd.Timestamp] = None) -> Dict[str, Any]:
    """L12's read: ``residual`` (treatment) against L1's ``raw`` rule (control),
    primary d_t = residual - raw (``l12_residual_momentum.md``). With
    ``coverage_only`` the report holds each arm's membership counts and name
    turnover from the names alone, and no returns."""
    params = lab_residual_momentum.L12Params()
    cal = u["calendar"]
    closes = data["adj_close"].reindex(cal)
    trade_prices = data["raw_close"].reindex(cal)
    sch = lab_residual_momentum.l12_schedules(closes, u["universe"], params)
    report: Dict[str, Any] = {
        "study": STUDY_FILES["l12"],
        "wave": 2,
        "labels": {"treatment": "residual", "control": "raw"},
        "control_sleeve_id": "l1_momentum/raw",
        "primary": "d_t = residual - raw, net daily return",
        "params": asdict(params),
        "universe": _universe_block(u),
        "membership": {
            "residual": lab_price_books.name_turnover(lab_price_books.from_first_holding(sch["residual"])),
            "raw": lab_price_books.name_turnover(lab_price_books.from_first_holding(sch["raw"])),
            "by_signal": sch["log"],
        },
    }
    if coverage_only:
        report["coverage_only"] = True
        return report
    built = lab_residual_momentum.build_l12_books(closes, u["universe"], cost_model, sleeve_cash=SLEEVE_CASH,
                                                  params=params, trade_prices=trade_prices)
    books: Dict[str, lab_books.BookResult] = built["books"]
    t0 = built["comparison_start"]
    sub0 = max(pd.Timestamp(SUBPERIOD_START), t0) if t0 is not None else None
    res, raw = books["residual"], books["raw"]
    report.update({
        "comparison_start": str(t0.date()) if t0 is not None else None,
        "primary_read": compare(res.returns, raw.returns, t0, seed, n_draws),
        "subperiod_2015": compare(res.returns, raw.returns, sub0, seed, n_draws),
        "exploratory": {
            "residual_vs_equal_weight": compare(res.returns, books["equal_weight"].returns, t0, seed, n_draws),
            "raw_vs_equal_weight": compare(raw.returns, books["equal_weight"].returns, t0, seed, n_draws),
            "residual_vs_control": compare(res.returns, books["control"].returns, t0, seed, n_draws),
            "raw_vs_control": compare(raw.returns, books["control"].returns, t0, seed, n_draws),
            "beta_alpha_residual_on_raw": lab_price_books.beta_alpha(res.returns, raw.returns, t0),
            "worst_five_raw_months": lab_residual_momentum.worst_months(raw.returns, res.returns, 5, t0),
            "overlap_residual_in_raw": lab_residual_momentum.book_overlap(
                built["schedules"]["residual"], built["schedules"]["raw"], t0),
        },
        "arms": {k: b.summary(t0) for k, b in books.items()},
        "guard_inputs": {"e_t_vs_equal_weight": equal_weight_guard_input(
            res, books["equal_weight"], t0, guard_start, seed=seed, n_draws=n_draws)},
    })
    # Wave 2's guard B (lab_README.md, 2026-12-08 (c) and 2026-12-17 item 3): residual's alpha
    # against the shared equal-weight book, whatever its primary control (raw), against the 200
    # registered draws' alpha against the same book, built on that book's universe and bars (this
    # read's monthly universe). A failure building them raises: the read errors, nothing freezes.
    ew = books["equal_weight"]
    lot_books = wave2_lottery_books(data, u, cost_model)
    report["guard_inputs"]["wave2_lottery"] = wave2_lottery_block(
        lab_lottery.alpha_vs_equal_weight(res, ew, t0), lot_books, ew, t0)
    report[EXPLORATORY_REVIEW_KEY] = {
        "note": EXPLORATORY_REVIEW_NOTE,
        "lottery_null_diagnostics": isolated_exploratory(
            "L12 lottery-null diagnostics", wave2_lottery_diagnostics, res, ew, lot_books,
            report["guard_inputs"]["wave2_lottery"], t0),
    }
    del lot_books
    if gate is not None:
        report["gate"] = {arm: gate(books[arm], t0) for arm in ("residual", "raw")}
    return report


# ---------------------------------------------------------------------------
# Study L2: the ML ranker (validation/lab_ml_ranker.py). Registered on the
# operator's OK of 2026-11-30; every rule is an item of the dated note of that
# day in docs/experiments/l2_ml_ranker.md. Appended as its own block so the
# entries above stay untouched (as L9's are, and held #1568's L4).
#
# Same candidates, bars (the from2009 family L3 and L8 use), monthly
# point-in-time universe, costs, read and gate as L1. Its extra inputs are the
# point-in-time ``fundamentals_history`` rows L3 reads (for L3's quality
# inputs), the sector snapshot, and EDGAR companyfacts fetched by a STRICT
# loader (a fetch that failed is a failure, never an empty answer, so a read
# never freezes on a partial fetch: item 12): book-to-market reads them on L8's
# market-value path (amendment item 1), and L3's quality ratios are derived
# from them. The read adds the IC gate (the study's "Extra gate before any
# paper cash"), the coverage floor (amendment item 3), the model's fit
# diagnostics, and on ``--freeze`` a registry record of every fit
# (``ml/lgbm_ranker_panel_registry.py``, amendment item 4). ``--coverage-only``
# computes no label, no return and no fit, and records nothing.
# ---------------------------------------------------------------------------
STUDIES += ("l2",)
STUDY_FILES["l2"] = "l2_ml_ranker"
DEFAULT_STARTS["l2"] = "2009-01-01"
COVERAGE_STUDIES += ("l2",)
#: The cache kind of L2's strict, trimmed EDGAR companyfacts (never L3's or L8's file).
#: ``_v2``: also the equity-including-minority and average-share concepts
#: (2026-12-22), so an older cache is never read as "no average".
L2_FACTS_KIND = "edgar_l2_companyfacts_v2"


def l2_universe(data: Dict[str, Any], exclusions: Iterable[str], exclusions_sha: Optional[str],
                rule: UniverseRule = UniverseRule(), *, extra_sessions: Iterable[Any] = (),
                results_out: Optional[Dict[pd.Timestamp, Any]] = None) -> Dict[str, Any]:
    """L2's calendar, monthly signal days and point-in-time universe: from the
    first month end with a full universe window and 252 sessions of history
    (as L1's), with no SPY price-level requirement (L2 has no crash filter)."""
    calendar = lab_calendar(data, extra_sessions)
    first_ok = calendar[min(len(calendar) - 1, max(rule.window, 252))]
    signals = lab_books.month_end_signal_days(calendar, start=first_ok)
    universe, diag = lab_books.pit_universe(
        data["raw_close"], data["raw_volume"], calendar, signals,
        rule=rule, exclusions=exclusions, exclusions_sha256=exclusions_sha, results_out=results_out,
    )
    members = sorted({m for v in universe.values() for m in v})
    return {"calendar": calendar, "signals": signals, "universe": universe, "diagnostics": diag,
            "members": members, "rule": rule, "exclusions_sha256": exclusions_sha}


def edgar_fetch_l2_facts(symbol: str) -> Dict[str, Any]:
    """One symbol's EDGAR companyfacts, trimmed to the concepts L2 reads
    (``lab_ml_ranker.trim_l2_companyfacts``: L3's quality concepts, book
    equity, L8's share counts), fetched STRICTLY through
    ``data/edgar_fundamentals.py`` (its SEC throttle): a definite answer that
    the symbol has no CIK or no XBRL facts (HTTP 404) is ``{}``, a data gap;
    anything else that goes wrong raises, so ``load_symbol_cache`` records a
    failure and the read refuses to freeze (``l2_ml_ranker.md`` item 12)."""
    import urllib.error

    from data import edgar_fundamentals as ef
    from validation.lab_ml_ranker import trim_l2_companyfacts

    sym = str(symbol).upper()
    cik = ef.get_cik(sym)
    if not cik:
        # get_cik answers None both for an unknown symbol and when the SEC
        # ticker map could not be loaded; only the first is a definite answer.
        if not ef._cik_cache:
            raise RuntimeError("the SEC ticker map is unavailable")
        return {}
    try:
        payload = ef._http_get(ef.SEC_FACTS_URL_TEMPLATE.format(cik=cik))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return {}
        raise
    return trim_l2_companyfacts(json.loads(payload.decode("utf-8")))


def read_l2_fundamentals(conn: sqlite3.Connection, symbols: Iterable[str]) -> Dict[str, pd.DataFrame]:
    """:func:`read_fundamentals`'s rows (L3's quality inputs). Unlike that
    reader it raises when the table cannot be read, so an unreadable table is a
    failed input, never "no rows" (item 12). An empty table is not refused
    here: the coverage floor decides (amendment item 3)."""
    wanted = {str(s).upper() for s in symbols}
    rows = conn.execute(
        "SELECT symbol, report_date, substr(as_of, 1, 10), eps, debt_to_equity, market_cap "
        "FROM fundamentals_history WHERE report_date IS NOT NULL"
    ).fetchall()
    frame = pd.DataFrame(rows, columns=["symbol", *lab_quality.FUNDAMENTALS_COLUMNS])
    frame["symbol"] = frame["symbol"].astype(str).str.upper()
    frame = frame[frame["symbol"].isin(wanted)]
    if frame.empty:
        return {}
    frame["report_date"] = pd.to_datetime(frame["report_date"].astype(str).str[:10], errors="coerce")
    frame["as_of_day"] = pd.to_datetime(frame["as_of_day"], errors="coerce")
    for c in ("eps", "debt_to_equity", "market_cap"):
        frame[c] = pd.to_numeric(frame[c], errors="coerce")
    frame = frame.dropna(subset=["report_date", "as_of_day"])
    return {s: g.drop(columns="symbol").reset_index(drop=True) for s, g in frame.groupby("symbol")}


def l2_input_problems(u: Dict[str, Any], data: Dict[str, Any], edgar_facts: Mapping[str, Any],
                      fundamentals: Mapping[str, Any], sector_of: Mapping[str, Any]) -> List[str]:
    """Item 12's partial-fetch checks, before anything is built: every reason
    the read (or the coverage pass) must not run. Empty = inputs complete."""
    from validation import lab_ml_ranker

    problems: List[str] = []
    missing = lab_ml_ranker.missing_return_bars(u["universe"], data["adj_close"])
    if missing:
        problems.append(f"{len(missing)} universe members have no dividend-adjusted bars: "
                        f"{', '.join(missing[:10])}{' ...' if len(missing) > 10 else ''}")
    failed = [s for s in u["members"] if edgar_facts.get(s) is None]
    if failed:
        problems.append(f"the EDGAR fetch failed for {len(failed)} universe members (retried next run): "
                        f"{', '.join(failed[:10])}{' ...' if len(failed) > 10 else ''}")
    if not sector_of:
        problems.append("the sector map is empty")
    return problems


def run_l2(data: Dict[str, Any], u: Dict[str, Any], edgar_facts: Mapping[str, Any],
           fundamentals: Mapping[str, pd.DataFrame], sector_of: Mapping[str, str], cost_model: Any, *,
           seed: int = lab_stats.DEFAULT_SEED, n_draws: int = lab_stats.DEFAULT_N_DRAWS,
           gate: Optional[Callable[..., Dict[str, Any]]] = None, coverage_only: bool = False,
           peer_groups_fn: Optional[Callable[..., Any]] = None,
           ew_universe: Optional[Dict[str, Any]] = None,
           guard_start: Optional[pd.Timestamp] = None,
           params: Any = None,
           record_fits: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Build L2's books and compute its read: d_t = gbm - blend, the IC gate,
    the coverage floor, the fit diagnostics, the gate and guard B's input.
    With ``coverage_only`` the report holds the feature coverage, the floor
    check and the universe only (no label, no return, no fit). Raises
    ``lab_ml_ranker.L2DataError`` on incomplete inputs or a coverage floor not
    met and ``L2FitError`` on a failed fit, so ``main`` exits 1 and freezes
    nothing. ``record_fits`` (``main`` passes it on ``--freeze`` only) gets the
    built result and records every fit in the model registry; if it raises,
    nothing freezes."""
    from validation import lab_ml_ranker

    params = params or lab_ml_ranker.L2Params()
    problems = l2_input_problems(u, data, edgar_facts, fundamentals, sector_of)
    if problems:
        raise lab_ml_ranker.L2DataError("; ".join(problems))
    cal = u["calendar"]
    closes = data["adj_close"].reindex(cal)
    raw_close = data["raw_close"].reindex(cal)
    facts = {s: v for s, v in edgar_facts.items() if v is not None}
    built = lab_ml_ranker.build_l2_books(
        closes, raw_close, u["universe"], fundamentals, facts, sector_of, cost_model,
        sleeve_cash=SLEEVE_CASH, params=params, peer_groups_fn=peer_groups_fn, coverage_only=coverage_only)
    report: Dict[str, Any] = {
        "study": STUDY_FILES["l2"],
        "labels": {"treatment": "gbm", "control": "blend"},
        "primary": "d_t = gbm - blend, net daily return",
        "feature_coverage": lab_ml_ranker.coverage_by_year(built["coverage"]),
        "panel": {"rows": built["panel_rows"], "months": built["panel_signals"]},
        "sectors": _sector_coverage(u["members"], sector_of),
        "l2_inputs": {
            "edgar_symbols_with_rows": int(sum(1 for f in facts.values() if f)),
            "edgar_symbols_without_facts": int(sum(1 for f in facts.values() if not f)),
            "fundamentals_symbols": int(len(fundamentals)),
        },
        "params": lab_ml_ranker.params_dict(params),
        "universe": _universe_block(u),
        "coverage_floor": built["coverage_floor"],
    }
    if coverage_only:
        report["coverage_only"] = True
        return report
    books: Dict[str, lab_books.BookResult] = built["books"]
    t0 = built["comparison_start"]
    sub0 = max(pd.Timestamp(SUBPERIOD_START), t0) if t0 is not None else None
    report.update({
        "comparison_start": str(t0.date()) if t0 is not None else None,
        "primary_read": compare(books["gbm"].returns, books["blend"].returns, t0, seed, n_draws),
        # The walk-forward starts in 2017, so the 2015-on check is the same window.
        "subperiod_2015": compare(books["gbm"].returns, books["blend"].returns, sub0, seed, n_draws),
        "ic_gate": {k: v for k, v in built["ic_gate"].items()},
        "model": {"walk_forward": built["walk_forward"], "fits": built["fits"], "cv": built["cv"],
                  "importance_stability": built["importance_stability"],
                  "lightgbm_version": lab_ml_ranker.lightgbm_version(), "seed": params.random_state,
                  "registry": None},
        "exploratory": {
            "gbm_vs_control": compare(books["gbm"].returns, books["control"].returns, t0, seed, n_draws),
            "blend_vs_control": compare(books["blend"].returns, books["control"].returns, t0, seed, n_draws),
            "gross_d_t": compare(books["gbm"].gross_returns, books["blend"].gross_returns, t0, seed, n_draws),
            "missing_fundamentals": lab_ml_ranker.missing_fundamentals_summary(built["held_log"]),
        },
        "held_log": built["held_log"],
        # Every arm summarized over the comparison window, like the read.
        "arms": {k: b.summary(t0) for k, b in books.items()},
    })
    if ew_universe is not None:
        report["guard_inputs"] = {"e_t_vs_equal_weight": equal_weight_guard_input(
            books["gbm"], equal_weight_book(data, ew_universe, cost_model), t0, guard_start,
            seed=seed, n_draws=n_draws)}
    if gate is not None:
        report["gate"] = {arm: gate(books[arm], t0) for arm in ("gbm", "blend", "control")}
    if record_fits is not None:
        report["model"]["registry"] = record_fits(built)
    return report


def l2_record_fits_for_read(built: Dict[str, Any], *, bars_end: Optional[str],
                            records_dir: Optional[Path] = None,
                            registry_path: Optional[Path] = None) -> Dict[str, Any]:
    """Every walk-forward fit of a read being frozen, recorded write-once in
    the ``lgbm_ranker_panel`` registry (amendment item 4). Raises on any
    failure, so the read does not freeze."""
    from datetime import datetime, timezone

    from ml import lgbm_ranker_panel_registry as reg
    from validation import lab_ml_ranker

    out = reg.record_fits(built["fits"], built["model_strings"], params=built["params"].lgbm_params(),
                          features=lab_ml_ranker.FEATURES, source="read", bars_end=bars_end,
                          recorded_at=datetime.now(timezone.utc).isoformat(),
                          cv_dsr=(built.get("cv") or {}).get("dsr"), records_dir=records_dir,
                          registry_path=registry_path)
    return {k: v for k, v in out.items() if k != "entry"} | {"entry_trained_date": (out.get("entry") or {})
                                                            .get("trained_date")}


def l2_coverage_lines(report: Dict[str, Any]) -> List[str]:
    """L2's feature coverage by year. No label, no return, no fit."""
    from validation.lab_ml_ranker import FEATURES

    lines = [f"Study {report['study']}: feature coverage by year (no label, return or fit computed; "
             "share of universe members)",
             "year  months  eligible  panel rows  " + "  ".join(f"{f:>14}" for f in FEATURES)]
    for r in report["feature_coverage"]:
        lines.append(f"{r['year']}  {r['months']:>6}  {_fmt(r['eligible'], digits=1):>8}  {r['panel_rows']:>10}  "
                     + "  ".join(f"{_fmt(r[f], pct=True):>14}" for f in FEATURES))
    p = report["panel"]
    i = report["l2_inputs"]
    s = report["sectors"]
    lines.append(f"Panel: {p['rows']} stock-months over {p['months']} months")
    lines.extend(l2_floor_lines(report))
    lines.append(f"EDGAR: {i['edgar_symbols_with_rows']} names with facts, {i['edgar_symbols_without_facts']} "
                 f"without facts; fundamentals rows for {i['fundamentals_symbols']} names; "
                 f"{s['with_sector']} of {s['names']} names with a sector label")
    u = report["universe"]
    lines.append(f"Universe: {u['rebalances']} rebalances, {u['short_rebalances']} short of {u['rule']['size']} (smallest {u['min_size']})")
    lines.extend(_data_lines(report))
    return lines


def l2_floor_lines(report: Dict[str, Any]) -> List[str]:
    """The coverage floor (amendment item 3): pass or the reason, per year."""
    f = report.get("coverage_floor") or {}
    lines = [f"Coverage floor (B/M >= {_fmt(f.get('bm_floor'), pct=True)}, quality >= "
             f"{_fmt(f.get('quality_floor'), pct=True)} of members, every walk-forward year): "
             f"{'PASS' if f.get('passes') else 'FAIL'} ({f.get('reason')})"]
    for y in f.get("years") or []:
        lines.append(f"  {y['year']}: B/M {_fmt(y.get('book_to_market'), pct=True)}, quality "
                     f"{_fmt(y.get('quality'), pct=True)} over {y['months']} months")
    return lines


def l2_read_lines(report: Dict[str, Any]) -> List[str]:
    """L2's IC gate and the model's fit diagnostics, beside the read."""
    ic = report.get("ic_gate") or {}
    g, b = ic.get("gbm") or {}, ic.get("blend") or {}
    cv = (report.get("model") or {}).get("cv") or {}
    wf = (report.get("model") or {}).get("walk_forward") or {}
    return l2_floor_lines(report)[:1] + [
        f"IC gate: {'PASS' if ic.get('passes') else 'FAIL'} ({ic.get('reason')}); {ic.get('months')} months "
        f"{ic.get('first_month')} to {ic.get('last_month')}, {ic.get('unmeasured_months')} unmeasured",
        f"  gbm mean IC {_fmt(g.get('mean'), digits=4)}, Newey-West t {_fmt(g.get('t'), digits=2)} "
        f"({g.get('lags')} lags); blend mean IC {_fmt(b.get('mean'), digits=4)}, t {_fmt(b.get('t'), digits=2)}",
        f"Model: {wf.get('retrains')} retrains over {wf.get('months')} walk-forward months; CPCV of the model "
        f"({cv.get('n_splits')} splits): mean OOS Sharpe {_fmt(cv.get('mean_oos_sharpe'), digits=2)}, "
        f"DSR {_fmt(cv.get('dsr'))} with n_trials = {cv.get('n_trials')}, PBO not measurable "
        "(one configuration)",
    ]


# ---------------------------------------------------------------------------
# Studies L7 and L8: coverage-only passes (lab plan PR 2). No returns.
# ---------------------------------------------------------------------------

def fmp_fetch_events(symbol: str, job: Any = None) -> Optional[List[Dict[str, Any]]]:
    """One symbol's FMP ``/earnings`` rows through the shared FMP client
    (``fetch_earnings_rows``, strict: ``None`` when the fetch failed, ``[]``
    when FMP lists none). Read-only; nothing is written to the database.
    ``job`` (L13) runs the request inside an admitted ``fmp_usage`` job."""
    from data.fmp_feeds_company import fetch_earnings_rows

    if job is not None:
        return fetch_earnings_rows(symbol, strict=True, job=job)
    return fetch_earnings_rows(symbol, strict=True)


#: Budget estimate for one name's full FMP ``/earnings`` history: measured at 21.4 KB a call
#: (l7_earnings_drift.md, note of 2026-12-03), rounded up for the deepest histories.
L13_EVENTS_ESTIMATE_BYTES = 40_000
#: The reads' events-cache kind (L7's and L13's rows are the same FMP ``/earnings`` rows).
EVENTS_CACHE_KIND = "fmp_earnings_rows"


def load_l13_events(members: Sequence[str], end: str, *, fetch: Optional[EventsFetcher] = None,
                    cache: Optional[Path] = None, store: Optional[Path] = None,
                    force: bool = False, study: str = "l13",
                    peer_cache: Optional[Path] = None) -> Dict[str, Any]:
    """L13's FMP ``/earnings`` rows for ``members`` (``None`` = the fetch failed).

    In order: rows already in L13's own dated ``cache`` for this ``end`` (an earlier
    L13 run); rows the sleeve builder's reuse ``store``
    (``lab_caches/scheduler/l7_events_store.json``) holds and
    ``lab_events.l7_reuse_plan`` says may be reused for the pinned session ``end``
    (the policy L7's nightly targets use: l7_earnings_drift.md, note of
    2026-12-03); everything else fetched inside ONE admitted FMP bulk job
    (``data.fmp_usage.admit`` for the whole list, else ``NotAdmitted``: exit 75,
    nothing fetched or written, the scheduler retries on its next pass). The
    store and L7's files are only read, never written. Fetched rows (not failures)
    go into ``cache``, atomically. Returns ``{"rows": {symbol: rows | None},
    "stats": {...}}``.

    L15 reads the same rows through here with ``study="l15"`` (which names the job
    and the stats) and ``peer_cache`` = L13's dated cache, read only and only when it
    was fetched for this very ``end``, before the store is asked. For L15 (never L13)
    ``cache`` gets **every** resolved row, whatever its source, so its read uses the rows
    its coverage pass used even if the store or L13's file changed since; and what was
    resolved is also saved when an exception escapes the fetch loop."""
    from data import fmp_usage

    fetch = fetch or fmp_fetch_events
    syms = [str(m) for m in members]
    held: Dict[str, Any] = {}
    if cache is not None and Path(cache).exists():
        payload = pd.read_pickle(cache)  # nosec B301 - the operator's own cache file, written by this script
        if not (isinstance(payload, dict) and payload.get("kind") == EVENTS_CACHE_KIND):
            found = payload.get("kind") if isinstance(payload, dict) else type(payload).__name__
            raise RuntimeError(f"{cache} holds {found!r}, not {EVENTS_CACHE_KIND!r}; pass a separate cache file")
        if str(payload.get("as_of")) == str(end):
            held = {k: v for k, v in dict(payload["items"]).items() if v is not None}
    peer = read_peer_events(peer_cache, end) if peer_cache is not None else {}
    todo = [s for s in syms if s not in held and s not in peer]
    stored: Dict[str, Dict[str, Any]] = {}
    if store is not None:
        from scripts.lab_sleeve_build import read_l7_store

        stored = read_l7_store(Path(store))
    reuse, refetch = lab_events.l7_reuse_plan(todo, stored, date.fromisoformat(str(end)[:10]))
    rows: Dict[str, Any] = {s: peer[s] for s in syms if s in peer}
    rows.update({s: held[s] for s in syms if s in held})
    rows.update({s: list(stored[s]["rows"]) for s in reuse})
    fetched: Dict[str, Any] = {}
    not_requested: List[str] = []

    def save() -> None:
        new = {s: v for s, v in ({**rows, **fetched} if study != "l13" else fetched).items() if v is not None}
        if cache is not None and set(new) - set(held):
            _write_pickle_atomic(Path(cache), {"kind": EVENTS_CACHE_KIND, "items": {**held, **new}, "as_of": str(end)})

    if refetch:
        names = sorted(refetch)
        estimates = {s: L13_EVENTS_ESTIMATE_BYTES for s in names}
        allowance_mb = max(1.0, 0.1 * L13_EVENTS_ESTIMATE_BYTES * len(names) / fmp_usage.MB)
        job = fmp_usage.admit(f"lab_backtest:{study}_events", estimates, refetch_allowance_mb=allowance_mb,
                              force=force)
        print(job.describe(), file=sys.stderr)
        job.require_complete()  # NotAdmitted (exit 75) before any request
        try:
            pass_job = _accepts_job(fetch) and bool(getattr(job, "metered", False))
            for sym in names:
                if job.request_refusal():
                    fetched[sym] = None  # the reservation is used or the quota stop is on: a failed fetch
                    not_requested.append(sym)
                    continue
                try:
                    fetched[sym] = fetch(sym, job=job) if pass_job else fetch(sym)
                except Exception as exc:  # noqa: BLE001 -- per-symbol dead-letter
                    logger.warning("fmp_earnings_rows fetch failed for %s: %s", sym, exc)
                    fetched[sym] = None
        except BaseException:
            if study != "l13":
                _save_before_raising(save)
            raise
        finally:
            job.close()
    save()
    rows.update(fetched)
    kept = {s: v for s, v in fetched.items() if v is not None}
    reasons: Dict[str, int] = {}
    for why in refetch.values():
        reasons[why] = reasons.get(why, 0) + 1
    stats = {"requested": len(syms), f"from_{study}_cache": len(held), "reused_from_store": len(reuse),
             "fetched": len(refetch), "failed": len(fetched) - len(kept), "reasons": dict(sorted(reasons.items())),
             "store": str(store) if store is not None else None}
    if peer_cache is not None:
        stats["from_peer_cache"] = sum(1 for s in syms if s in peer and s not in held)
        stats["peer_cache"] = str(peer_cache)
    if not_requested and study != "l13":
        stats["not_requested"] = not_requested
    return {"rows": {s: rows.get(s) for s in syms}, "stats": stats}


def _save_before_raising(save: Callable[[], None]) -> None:
    """Keep what a loader fetched while an exception is escaping its loop; a failed save is
    logged and never hides that exception."""
    try:
        save()
    except Exception as exc:  # noqa: BLE001 -- the original exception is the one to raise
        logger.warning("the rows fetched before the failure were not saved: %s", exc)


def read_peer_events(path: Path, end: str, kind: str = EVENTS_CACHE_KIND,
                     row_type: type = list) -> Dict[str, Any]:
    """A dated per-symbol rows cache (by default another study's ``/earnings`` rows), read only:
    its rows when it was fetched for exactly ``end``, else ``{}``. It only saves requests, so a
    missing, unreadable or foreign file means a fetch, never an error."""
    path = Path(path)
    if not path.exists():
        return {}
    try:
        payload = pd.read_pickle(path)  # nosec B301 - the operator's own cache file, written by this script
        if not (isinstance(payload, dict) and payload.get("kind") == kind
                and str(payload.get("as_of")) == str(end)):
            return {}
        return {str(k): v for k, v in dict(payload["items"]).items() if isinstance(v, row_type)}
    except Exception as exc:  # noqa: BLE001 -- a cache problem is a fetch
        logger.warning("rows cache %s unreadable (%s); not used", path, exc)
        return {}


#: Budget estimate for one name's full FMP ``/dividends`` history. An ESTIMATE, not a measurement of
#: L16's own calls: the ledger's full-history calls averaged about 21 to 24 KB (docs/FMP_INTEGRATION.md
#: §15, 121 calls / 2.84 MB, and §19, 265 / 5.67 MB, over names that may include non-payers), a row is about
#: 224 bytes (the dividends-calendar probe there: ~165 rows, ~37 KB), so 60 KB covers about 265 rows, or 66 years
#: of quarterly payments.
L16_DIVIDENDS_ESTIMATE_BYTES = 60_000
#: L16's own dated cache of FMP ``/dividends`` rows.
DIVIDENDS_CACHE_KIND = "fmp_dividend_rows"


def fmp_fetch_dividends(symbol: str, job: Any = None) -> Optional[List[Dict[str, Any]]]:
    """One symbol's full FMP ``/dividends`` rows (``fmp_client.dividends``, the shared client).
    ``None`` when the fetch failed or the payload is not a list of rows; ``[]`` when FMP lists none."""
    from data import fmp_client

    try:
        payload = fmp_client.dividends(symbol, job=job)
    except Exception as exc:  # noqa: BLE001 -- per-symbol dead-letter
        logger.warning("no FMP dividends for %s: %s", symbol, exc)
        return None
    if not isinstance(payload, list) or not all(isinstance(r, dict) for r in payload):
        logger.warning("FMP dividends for %s: unexpected payload", symbol)
        return None
    return payload


def load_l16_dividends(members: Sequence[str], end: str, *, fetch: Optional[EventsFetcher] = None,
                       cache: Optional[Path] = None, force: bool = False) -> Dict[str, Any]:
    """L16's FMP ``/dividends`` rows for ``members``, one call a name (``None`` = the fetch failed).

    Rows already in L16's own dated ``cache`` for this ``end`` are reused; everything else is
    fetched inside ONE admitted FMP bulk job for the whole missing list (else ``NotAdmitted``: exit
    75, nothing fetched or written). A failure is never cached, FMP's empty list is a real answer
    and is. The cache is written atomically, also when an exception escapes the fetch loop.
    Returns ``{"rows", "stats"}`` like :func:`load_l13_events`."""
    from data import fmp_usage

    fetch = fetch or fmp_fetch_dividends
    syms = [str(m) for m in members]
    held: Dict[str, Any] = {}
    if cache is not None and Path(cache).exists():
        payload = pd.read_pickle(cache)  # nosec B301 - the operator's own cache file, written by this script
        if not (isinstance(payload, dict) and payload.get("kind") == DIVIDENDS_CACHE_KIND):
            found = payload.get("kind") if isinstance(payload, dict) else type(payload).__name__
            raise RuntimeError(f"{cache} holds {found!r}, not {DIVIDENDS_CACHE_KIND!r}; pass a separate cache file")
        if str(payload.get("as_of")) == str(end):
            held = {k: v for k, v in dict(payload["items"]).items() if v is not None}
    names = sorted(s for s in syms if s not in held)
    fetched: Dict[str, Any] = {}
    not_requested: List[str] = []

    def save() -> None:
        new = {s: v for s, v in fetched.items() if v is not None}
        if cache is not None and new:
            _write_pickle_atomic(Path(cache), {"kind": DIVIDENDS_CACHE_KIND, "items": {**held, **new},
                                               "as_of": str(end)})

    if names:
        estimates = {s: L16_DIVIDENDS_ESTIMATE_BYTES for s in names}
        allowance_mb = max(1.0, 0.1 * L16_DIVIDENDS_ESTIMATE_BYTES * len(names) / fmp_usage.MB)
        job = fmp_usage.admit("lab_backtest:l16_dividends", estimates, refetch_allowance_mb=allowance_mb,
                              force=force)
        print(job.describe(), file=sys.stderr)
        job.require_complete()  # NotAdmitted (exit 75) before any request
        try:
            pass_job = _accepts_job(fetch) and bool(getattr(job, "metered", False))
            for sym in names:
                if job.request_refusal():
                    fetched[sym] = None  # the reservation is used or the quota stop is on: a failed fetch
                    not_requested.append(sym)
                    continue
                try:
                    fetched[sym] = fetch(sym, job=job) if pass_job else fetch(sym)
                except Exception as exc:  # noqa: BLE001 -- per-symbol dead-letter
                    logger.warning("%s fetch failed for %s: %s", DIVIDENDS_CACHE_KIND, sym, exc)
                    fetched[sym] = None
        except BaseException:
            _save_before_raising(save)
            raise
        finally:
            job.close()
    save()
    kept = {s: v for s, v in fetched.items() if v is not None}
    rows = {**held, **fetched}
    stats = {"requested": len(syms), "from_l16_cache": len(syms) - len(names), "fetched": len(names),
             "failed": len(fetched) - len(kept)}
    if not_requested:
        stats["not_requested"] = not_requested
    return {"rows": {s: rows.get(s) for s in syms}, "stats": stats}


#: L8's facts cache kind. ``_v2``: also the average-share concepts (2026-12-22).
L8_FACTS_KIND = "edgar_l8_value_facts_v2"


def edgar_fetch_value_facts(symbol: str, trim: Optional[Callable[[Any], Dict[str, Any]]] = None
                            ) -> Optional[Dict[str, Any]]:
    """One symbol's EDGAR company facts, trimmed to L8's concepts, through
    ``data/edgar_fundamentals.py`` (its SEC throttle and breaker).

    ``{}`` when EDGAR answered that there is nothing: the symbol is not in
    SEC's (loaded) ticker map, or its company facts are a 404. ``None`` when
    the fetch failed (the ticker map did not load, the breaker is open, a
    429/5xx or a transport error), so a failure is never read as "no facts"
    (operator decision 4(a), 2026-11-30; review lr009/lr024).

    ``trim`` picks the concepts kept (default L8's, ``lab_value.trim_companyfacts``);
    L11 passes its own share-only trim."""
    import urllib.error

    from data import edgar_fundamentals as ef

    cik = ef.get_cik(symbol)
    if not cik:
        if not ef._cik_cache:  # the ticker map did not load: a failure, not an answer
            logger.warning("SEC ticker map unavailable; %s's facts not fetched", symbol)
            return None
        logger.warning("no CIK for %s", symbol)
        return {}
    try:
        payload = json.loads(ef._http_get(ef.SEC_FACTS_URL_TEMPLATE.format(cik=cik)).decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return {}
        logger.warning("EDGAR facts for %s failed: HTTP %s", symbol, exc.code)
        return None
    except Exception as exc:  # noqa: BLE001 -- per-symbol dead-letter: a failure, retried next run
        logger.warning("EDGAR facts for %s failed: %s", symbol, exc)
        return None
    return (trim or lab_value.trim_companyfacts)(payload)


def fetch_failures(results: Mapping[str, Any], requested: Sequence[str]) -> Dict[str, Any]:
    """How many of ``requested`` came back failed (``None``), as distinct from
    the vendor's real empty answer (``[]`` / ``{}``). Recorded in every L7 and
    L8 read (``report["fetch"]``); a ``--freeze`` with any failure is refused."""
    failed = sorted(str(s) for s in requested if results.get(s) is None)
    return {"requested": int(len(requested)), "failed": int(len(failed)), "failed_symbols": failed}


def load_symbol_cache(symbols: Sequence[str], fetch: Callable[[str], Any], cache: Optional[Path], *,
                      kind: str, as_of: Optional[str], keep: Callable[[Any], bool]) -> Dict[str, Any]:
    """Per-symbol fetch results for ``symbols``, from ``cache`` when it holds
    them, as :func:`load_edgar_facts` does for L3 (one at a time; a cache
    fetched before ``as_of`` is refetched whole; a fetched result is cached
    only when ``keep(result)``, so a failure is retried on the next run).

    The cache names its ``kind``. A file of another kind (L3's facts, say) is
    refused, never overwritten. Written atomically. A symbol whose fetch
    failed maps to ``None``.
    """
    held: Dict[str, Any] = {}
    if cache is not None and Path(cache).exists():
        payload = pd.read_pickle(cache)  # nosec B301 - the operator's own cache file, written by this script
        if not (isinstance(payload, dict) and payload.get("kind") == kind):
            found = payload.get("kind") if isinstance(payload, dict) else type(payload).__name__
            raise RuntimeError(f"{cache} holds {found!r}, not {kind!r}; pass a separate cache file")
        cached_as_of = payload.get("as_of")
        if as_of is not None and (cached_as_of is None or str(cached_as_of) < str(as_of)):
            logger.info("%s cache %s was fetched for %s, before %s; refetching",
                        kind, cache, cached_as_of or "an unknown day", as_of)
        else:
            held = dict(payload["items"])
            as_of = cached_as_of if as_of is None else max(str(as_of), str(cached_as_of))
    missing = [s for s in symbols if s not in held]
    fetched: Dict[str, Any] = {}
    for i, sym in enumerate(missing, 1):
        try:
            fetched[sym] = fetch(sym)
        except Exception as exc:  # noqa: BLE001 -- per-symbol dead-letter
            logger.warning("%s fetch failed for %s: %s", kind, sym, exc)
            fetched[sym] = None
        if i % 50 == 0:
            logger.info("%s: %d of %d fetched", kind, i, len(missing))
    kept = {s: v for s, v in fetched.items() if keep(v)}
    if len(kept) < len(missing):
        logger.warning("%s: %d of %d symbols came back failed or empty; they are retried on the next run",
                       kind, len(missing) - len(kept), len(missing))
    if cache is not None and kept:
        Path(cache).parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(cache) + ".tmp")
        pd.to_pickle({"kind": kind, "items": {**held, **kept}, "as_of": as_of}, tmp)
        tmp.replace(cache)
    merged = {**held, **fetched}
    return {s: merged.get(s) for s in symbols}


def l8_universe(data: Dict[str, Any], exclusions: Iterable[str], exclusions_sha: Optional[str],
                rule: UniverseRule = UniverseRule(), *, extra_sessions: Iterable[Any] = (),
                results_out: Optional[Dict[pd.Timestamp, Any]] = None) -> Dict[str, Any]:
    """L8's calendar, quarterly signal days (last session of March, June,
    September and December) and point-in-time universe. ``extra_sessions`` as
    in :func:`lab_calendar` (the live builder's next session, no prices)."""
    calendar = lab_calendar(data, extra_sessions)
    first_ok = calendar[min(len(calendar) - 1, rule.window)]
    signals = lab_books.month_end_signal_days(calendar, months=lab_value.REBALANCE_MONTHS, start=first_ok)
    universe, diag = lab_books.pit_universe(
        data["raw_close"], data["raw_volume"], calendar, signals,
        rule=rule, exclusions=exclusions, exclusions_sha256=exclusions_sha, results_out=results_out,
    )
    members = sorted({m for v in universe.values() for m in v})
    return {"calendar": calendar, "signals": signals, "universe": universe, "diagnostics": diag,
            "members": members, "rule": rule, "exclusions_sha256": exclusions_sha}


def last_bar_day(data: Dict[str, Any]) -> pd.Timestamp:
    """The last session with a SPY bar (the live builder's calendar may end
    with one more session that has no prices)."""
    return pd.Timestamp(data["adj_close"][CALENDAR_SYMBOL].dropna().index.max())


def l7_event_inputs(data: Dict[str, Any], u: Dict[str, Any],
                    events_by_symbol: Mapping[str, Optional[List[Dict[str, Any]]]],
                    params: lab_events.L7Params = lab_events.L7Params(), *,
                    bounded_split: bool = False, require_estimate: bool = True,
                    split_cutoffs: bool = True) -> Dict[str, Any]:
    """L7's usable events as the coverage pass reads them (registered rules,
    the split check and its cutoffs), dated no later than the last bar.
    ``split_cutoffs=False`` (EXPLORATORY, L13 only, 2026-12-21) keeps a flagged
    name's events before a later split: the cutoff reads the first post-split EPS,
    which is future information for those events; the split check is still
    reported (``split_rows``/``cutoffs``) but not applied.
    ``bounded_split`` is the exploratory split flag of decision 4(c) (never the
    registered read). ``require_estimate=False`` is L13's event set (L7's rules
    without the two estimate rules; l13_announcement_return.md)."""
    cal = u["calendar"]
    as_of = last_bar_day(data)
    members = [m for m in u["members"]]
    fetched = {s: events_by_symbol.get(s) for s in members if events_by_symbol.get(s) is not None}
    # L7's call is unchanged (no extra keyword); only L13 passes require_estimate=False.
    extra = {} if require_estimate else {"require_estimate": False}
    es = lab_events.usable_events(fetched, as_of=as_of, params=params, **extra)
    cols = [m for m in members if m in data["raw_close"].columns and m in data["adj_close"].columns]
    splits = lab_events.split_days(data["raw_close"].reindex(cal)[cols], data["adj_close"].reindex(cal)[cols],
                                   params.split_threshold)
    split_rows, cutoffs = lab_events.split_check(es.usable, splits, bounded=bounded_split)
    if split_cutoffs:
        es = lab_events.apply_split_cutoffs(es, cutoffs)
    return {"as_of": as_of, "members": members, "fetched": fetched, "event_set": es,
            "split_rows": split_rows, "cutoffs": cutoffs}


def run_l7_coverage(data: Dict[str, Any], u: Dict[str, Any],
                    events_by_symbol: Dict[str, Optional[List[Dict[str, Any]]]],
                    params: lab_events.L7Params = lab_events.L7Params()) -> Dict[str, Any]:
    """L7's coverage pass: usable events, the split check, coverage by year
    and the registered window. No book, no return."""
    inp = l7_event_inputs(data, u, events_by_symbol, params)
    as_of, members, fetched, es = inp["as_of"], inp["members"], inp["fetched"], inp["event_set"]
    split_rows, cutoffs = inp["split_rows"], inp["cutoffs"]
    usable = es.usable
    table = lab_events.coverage_by_year(usable, u["universe"], end=as_of)
    first = usable.groupby("symbol")["event_date"].min() if not usable.empty else pd.Series(dtype="datetime64[ns]")
    return {
        "study": STUDY_FILES["l7"],
        "coverage_only": True,
        "labels": {"treatment": "top_surprise", "control": "all_reporters"},
        "events_coverage": table,
        "window": lab_events.window_start(table, end=as_of, params=params),
        "drops_by_year": es.drops_by_year(),
        "split_check": split_rows,
        "split_flagged": sorted(cutoffs),
        "events": {
            "symbols_requested": len(members),
            "symbols_fetched": len(fetched),
            "fetch_failed": len(members) - len(fetched),
            "symbols_with_rows": int(sum(1 for v in fetched.values() if v)),
            "rows": int(len(es.rows)),
            "usable": int(len(usable)),
            "symbols_with_usable": int(usable["symbol"].nunique()) if not usable.empty else 0,
            # A shallow history here (a recent median first event) would mean
            # the vendor returned only recent rows, not that names lack events.
            "first_usable_event_min": first.min().strftime("%Y-%m-%d") if len(first) else None,
            "first_usable_event_median": (first.sort_values().iloc[len(first) // 2].strftime("%Y-%m-%d")
                                          if len(first) else None),
        },
        "params": asdict(params),
        "universe": _universe_block(u),
    }


def run_l13_coverage(data: Dict[str, Any], u: Dict[str, Any],
                     events_by_symbol: Mapping[str, Optional[List[Dict[str, Any]]]],
                     params: lab_events.L7Params = lab_events.L7Params(),
                     l13_params: lab_announcement.L13Params = lab_announcement.L13Params()) -> Dict[str, Any]:
    """L13's coverage pass (l13_announcement_return.md, dated note of
    2026-12-21): usable events (L7's rules without the estimate rules), the
    split check, coverage by year, the window (L7's start unless L13's own 80%
    rule gives a later one) and each arm's scheduled cash days. No book, no
    return; no EAR, rank or threshold is printed or kept."""
    inp = l7_event_inputs(data, u, events_by_symbol, params, require_estimate=False)
    as_of, members, fetched, es = inp["as_of"], inp["members"], inp["fetched"], inp["event_set"]
    cal = u["calendar"]
    cov = lab_announcement.l13_coverage(es, data["adj_close"].reindex(cal), cal, u["universe"], end=as_of,
                                        params=l13_params, l7_params=params)
    usable = es.usable
    first = usable.groupby("symbol")["event_date"].min() if not usable.empty else pd.Series(dtype="datetime64[ns]")
    return {
        "study": STUDY_FILES["l13"],
        "coverage_only": True,
        "labels": {"treatment": "top_ear", "control": "all_reporters_ear"},
        "announcement_coverage": cov["events_coverage"],
        "window": cov["window"],
        "drops_by_year": es.drops_by_year(),
        "estimate_rows_kept": cov["estimate_rows_kept"],
        "split_check": inp["split_rows"],
        "split_flagged": sorted(inp["cutoffs"]),
        "events_by_year": cov["events_by_year"],
        "by_status": cov["by_status"],
        "arm_events": cov["arm_events"],
        "comparison_start": cov["comparison_start"],
        "cash_days": cov["cash_days"],
        "events": {
            "symbols_requested": len(members),
            "symbols_fetched": len(fetched),
            "fetch_failed": len(members) - len(fetched),
            "symbols_with_rows": int(sum(1 for v in fetched.values() if v)),
            "rows": int(len(es.rows)),
            "usable": int(len(usable)),
            "symbols_with_usable": int(usable["symbol"].nunique()) if not usable.empty else 0,
            "first_usable_event_min": first.min().strftime("%Y-%m-%d") if len(first) else None,
            "first_usable_event_median": (first.sort_values().iloc[len(first) // 2].strftime("%Y-%m-%d")
                                          if len(first) else None),
        },
        "params": asdict(params),
        "l13_params": asdict(l13_params),
        "universe": _universe_block(u),
    }


def l13_no_split_cutoff_block(data: Dict[str, Any], u: Dict[str, Any],
                              events_by_symbol: Mapping[str, Optional[List[Dict[str, Any]]]], cost_model: Any,
                              t0: pd.Timestamp, *,
                              seed: int = lab_stats.DEFAULT_SEED, n_draws: int = lab_stats.DEFAULT_N_DRAWS,
                              params: lab_events.L7Params = lab_events.L7Params(),
                              l13_params: lab_announcement.L13Params = lab_announcement.L13Params()
                              ) -> Dict[str, Any]:
    """EXPLORATORY (decides nothing): L13's pair rebuilt with no split cutoff, its raw
    d_t and beta/alpha from the registered read's comparison start."""
    cal = u["calendar"]
    closes = data["adj_close"].reindex(cal)
    raw = data["raw_close"].reindex(cal)
    nc = l13_no_split_cutoff_schedules(data, u, events_by_symbol, params, l13_params)
    sch = nc["built"]["schedules"]
    nc_books = {arm: lab_books.simulate_book(f"{arm}_no_split_cutoff", closes, sch[arm], cost_model, SLEEVE_CASH,
                                             raw) for arm in ("top_ear", "all_reporters_ear")}
    nt, na = nc_books["top_ear"], nc_books["all_reporters_ear"]
    usable_nc = nc["inputs"]["event_set"].usable
    no_cut: Dict[str, Any] = {
        "what": ("top_ear vs all_reporters_ear built with no split cutoff (the registered read keeps it; the "
                 "cutoff uses the first post-split EPS, future information, and EAR reads no EPS)"),
        "split_flagged_kept": sorted(nc["inputs"]["cutoffs"]),
        "usable_events": int(len(usable_nc)),
    }
    if nt.start is None or na.start is None:
        no_cut["d_t"] = {"d_t": {"reason": "unavailable: an arm never held a name"}}
        no_cut["beta_alpha_top_ear_on_all_reporters_ear"] = {"beta": None, "alpha_annualized": None, "days": 0}
    else:
        no_cut["d_t"] = compare(nt.returns, na.returns, t0, seed, n_draws)
        no_cut["beta_alpha_top_ear_on_all_reporters_ear"] = lab_price_books.beta_alpha(nt.returns, na.returns, t0)
        no_cut["arms"] = {k: b.summary(t0) for k, b in nc_books.items()}
    return no_cut


def l13_alpha_bootstrap(top: pd.Series, allr: pd.Series, t0: pd.Timestamp, seed: int,
                        n_draws: int) -> Dict[str, Any]:
    """EXPLORATORY (decides nothing): the alpha bootstrap of top_ear on all_reporters_ear from ``t0``."""
    return lab_stats.alpha_vs_control_bootstrap(_window(top, t0), _window(allr, t0), seed=seed, n_draws=n_draws)


def l13_design_review_block(data: Dict[str, Any], u: Dict[str, Any],
                            events_by_symbol: Mapping[str, Optional[List[Dict[str, Any]]]], cost_model: Any,
                            books: Mapping[str, "lab_books.BookResult"], t0: pd.Timestamp, *,
                            seed: int = lab_stats.DEFAULT_SEED, n_draws: int = lab_stats.DEFAULT_N_DRAWS,
                            params: lab_events.L7Params = lab_events.L7Params(),
                            l13_params: lab_announcement.L13Params = lab_announcement.L13Params()
                            ) -> Dict[str, Any]:
    """L13's EXPLORATORY design-review block (decides nothing): the registered pair's
    beta/alpha and alpha bootstrap (top_ear on all_reporters_ear), and the pair rebuilt
    with no split cutoff, from the same comparison start. Each computation is isolated
    (:func:`isolated_exploratory`): one failing leaves the others and the read alone."""
    top, allr = books["top_ear"].returns, books["all_reporters_ear"].returns
    return {
        "note": EXPLORATORY_REVIEW_NOTE,
        "beta_alpha_top_ear_on_all_reporters_ear": isolated_exploratory(
            "L13 beta/alpha", lab_price_books.beta_alpha, top, allr, t0),
        "alpha_vs_control_bootstrap": isolated_exploratory(
            "L13 alpha bootstrap", l13_alpha_bootstrap, top, allr, t0, seed, n_draws),
        "no_split_cutoff": isolated_exploratory(
            "L13 no-split-cutoff pair", l13_no_split_cutoff_block,
            {k: data[k] for k in ("adj_close", "raw_close")}, u, events_by_symbol, cost_model, t0,
            seed=seed, n_draws=n_draws, params=params, l13_params=l13_params),
    }


def run_l13(data: Dict[str, Any], u: Dict[str, Any],
            events_by_symbol: Mapping[str, Optional[List[Dict[str, Any]]]], cost_model: Any, *,
            seed: int = lab_stats.DEFAULT_SEED, n_draws: int = lab_stats.DEFAULT_N_DRAWS,
            gate: Optional[Callable[..., Dict[str, Any]]] = None,
            guard_start: Optional[pd.Timestamp] = None,
            params: lab_events.L7Params = lab_events.L7Params(),
            l13_params: lab_announcement.L13Params = lab_announcement.L13Params(),
            lottery_strategies: Optional[Sequence[Any]] = None) -> Dict[str, Any]:
    """L13's books and read (``docs/experiments/l13_announcement_return.md``):
    top_ear against all_reporters_ear, raw net d_t (the note of 2026-12-08,
    later), from the 2005-01-01 start the coverage note fixed. Both arms are
    gated. Exploratory: gross d_t, the 2015 sub-period, each arm against the
    shared equal-weight and random books, the overlap with L7's top_surprise
    events and the books of the events where L7 and L13 disagree. Guard inputs:
    e_t against equal weight, and wave 2's 200-draw lottery
    (``guard_inputs.wave2_lottery``: top_ear's alpha against the equal-weight
    book vs the registered table, with the table's provenance;
    ``lottery_strategies`` replaces the table in tests only). The wave-2 Holm
    family is attached by ``scripts/lab_guards.py``."""
    cal = u["calendar"]
    inp = l7_event_inputs(data, u, events_by_symbol, params, require_estimate=False)
    es = inp["event_set"]
    usable = es.usable
    closes = data["adj_close"].reindex(cal)
    raw = data["raw_close"].reindex(cal)
    built = lab_announcement.l13_schedules(usable, closes, u["universe"], params=l13_params)
    sch = built["schedules"]
    arms = ("top_ear", "all_reporters_ear")
    books: Dict[str, lab_books.BookResult] = {
        arm: lab_books.simulate_book(arm, closes, sch[arm], cost_model, SLEEVE_CASH, raw) for arm in arms}
    books["control"] = lab_books.simulate_book("control", closes, lab_price_books.random_schedule(cal, u["universe"]),
                                               cost_model, SLEEVE_CASH, raw)
    books["equal_weight"] = lab_books.simulate_book(
        "equal_weight", closes, lab_price_books.equal_weight_schedule(cal, u["universe"]), cost_model,
        SLEEVE_CASH, raw)
    # L7's events and selection on the same rows, for the overlap (exploratory).
    l7_inp = l7_event_inputs(data, u, events_by_symbol, params)
    l7_built = lab_events.l7_schedules(l7_inp["event_set"].usable, raw, closes, u["universe"],
                                       split_threshold=params.split_threshold)
    ev = built["events"]
    overlap = lab_announcement.l7_overlap(ev, l7_built["events"])
    for key in ("top_ear_not_top_surprise", "top_surprise_not_top_ear"):
        books[key] = lab_books.simulate_book(key, closes, lab_announcement.subset_schedule(ev, overlap[key], cal,
                                                                                           l13_params),
                                             cost_model, SLEEVE_CASH, raw)
    t0 = _comparison_start([books["top_ear"], books["all_reporters_ear"]], cal, l13_params.l7_study_start)
    sub0 = max(pd.Timestamp(SUBPERIOD_START), t0) if t0 is not None else None
    table = lab_events.coverage_by_year(usable, u["universe"], end=inp["as_of"])
    window = lab_announcement.l13_window(table, end=inp["as_of"], params=l13_params, l7_params=params)
    report: Dict[str, Any] = {
        "study": STUDY_FILES["l13"],
        "wave": 2,
        "labels": {"treatment": "top_ear", "control": "all_reporters_ear"},
        "control_sleeve_id": "lab/l13_announcement_return/all_reporters_ear (backtest only, no sleeve)",
        "primary": "d_t = top_ear - all_reporters_ear, net daily return (raw d_t, not alpha)",
        "comparison_start": str(t0.date()) if t0 is not None else None,
        "registered_start": l13_params.l7_study_start,
        "window_recomputed": window,
        "window_matches_registered": window.get("study_start") == l13_params.l7_study_start,
        "params": asdict(params),
        "l13_params": asdict(l13_params),
        "universe": _universe_block(u),
        "events": {
            "rows": int(len(es.rows)),
            "usable": int(len(usable)),
            "split_flagged": sorted(inp["cutoffs"]),
            "by_status": {st: int((ev["status"] == st).sum()) if len(ev) else 0
                          for st in lab_announcement.EAR_STATUSES},
            "top_ear": int(ev["top_ear"].sum()) if len(ev) and "top_ear" in ev else 0,
            "holding_intervals": built["interval_counts"],
        },
        "events_by_year": built["events_by_year"],
        "drops_by_year": es.drops_by_year(),
        "estimate_rows_kept": lab_announcement.estimate_rows_kept(es),
    }
    overlap_counts = {k: v for k, v in overlap.items() if not isinstance(v, set)}
    overlap_counts["top_ear_not_top_surprise"] = len(overlap["top_ear_not_top_surprise"])
    overlap_counts["top_surprise_not_top_ear"] = len(overlap["top_surprise_not_top_ear"])
    if t0 is None:
        report["primary_read"] = {"d_t": {"reason": "unavailable: an arm never held a name"}, "years": None,
                                  "rho": None, "detectable_sharpe_gain": None, "sharpe_treatment": None,
                                  "sharpe_control": None, "max_drawdown_treatment": None,
                                  "max_drawdown_control": None}
        report["subperiod_2015"] = {"d_t": {}}
        report["exploratory"] = {"overlap_with_l7_top_surprise": overlap_counts}
        return report
    cash = lab_announcement.cash_days(cal, built["intervals"], t0)

    def vs(a: str, b: str, start: Optional[pd.Timestamp] = t0) -> Dict[str, Any]:
        return compare(books[a].returns, books[b].returns, start, seed, n_draws)

    def maybe(a: str, b: str) -> Dict[str, Any]:
        if books[a].start is None:
            return {"d_t": {"reason": f"unavailable: {a} never held a name"}}
        return vs(a, b)

    report.update({
        "primary_read": vs("top_ear", "all_reporters_ear"),
        "subperiod_2015": vs("top_ear", "all_reporters_ear", sub0),
        "exploratory": {
            "gross_d_t": compare(books["top_ear"].gross_returns, books["all_reporters_ear"].gross_returns, t0,
                                 seed, n_draws),
            "top_ear_vs_control": vs("top_ear", "control"),
            "all_reporters_ear_vs_control": vs("all_reporters_ear", "control"),
            "top_ear_vs_equal_weight": vs("top_ear", "equal_weight"),
            "all_reporters_ear_vs_equal_weight": vs("all_reporters_ear", "equal_weight"),
            "overlap_with_l7_top_surprise": overlap_counts,
            "disagreement_top_ear_not_top_surprise_vs_all_reporters_ear":
                maybe("top_ear_not_top_surprise", "all_reporters_ear"),
            "disagreement_top_surprise_not_top_ear_vs_all_reporters_ear":
                maybe("top_surprise_not_top_ear", "all_reporters_ear"),
            "cash_days": cash,
        },
        "arms": {k: b.summary(t0) for k, b in books.items()},
        "guard_inputs": {"e_t_vs_equal_weight": equal_weight_guard_input(
            books["top_ear"], books["equal_weight"], t0, guard_start, seed=seed, n_draws=n_draws)},
    })
    # EXPLORATORY (decides nothing), built before the 200 lottery books so both are never in memory at once.
    review = l13_design_review_block(data, u, events_by_symbol, cost_model, books, t0, seed=seed, n_draws=n_draws,
                                     params=params, l13_params=l13_params)
    # Guard B (wave 2): top_ear's alpha against the equal-weight book and the 200 registered random
    # strategies, on that control's universe and bars (as L11). A failure building the books raises:
    # the read errors and nothing is frozen.
    group_alpha = lab_lottery.alpha_vs_equal_weight(books["top_ear"], books["equal_weight"], t0)
    lot_books = wave2_lottery_books(data, u, cost_model, strategies=lottery_strategies)
    report["guard_inputs"]["wave2_lottery"] = wave2_lottery_block(
        group_alpha, lot_books, books["equal_weight"], t0, strategies=lottery_strategies)
    review["lottery_null_diagnostics"] = isolated_exploratory(
        "L13 lottery-null diagnostics", wave2_lottery_diagnostics, books["top_ear"], books["equal_weight"],
        lot_books, report["guard_inputs"]["wave2_lottery"], t0)
    report[EXPLORATORY_REVIEW_KEY] = review
    del lot_books
    if gate is not None:
        report["gate"] = {arm: gate(books[arm], t0) for arm in arms}
    return report


def _share_check_block(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The share-class screen's per-year table and its pre-registered coverage
    verdict (l8_value.md, note of 2026-12-22)."""
    return {"share_check_by_year": lab_value.share_check_by_year(rows), "pit_check": lab_value.pit_verdict(rows)}


def run_l8_coverage(data: Dict[str, Any], u: Dict[str, Any], facts: Dict[str, Any], sector_of: Dict[str, str], *,
                    peer_groups_fn: Optional[Callable[..., Any]] = None,
                    params: lab_value.L8Params = lab_value.L8Params()) -> Dict[str, Any]:
    """L8's coverage pass: E/P status per name per quarterly signal day, by
    year and by sector, with the share-class screen. No book, no return."""
    cal = u["calendar"]
    rows = lab_value.l8_coverage(data["raw_close"].reindex(cal), data["adj_close"].reindex(cal), u["universe"],
                                 facts, sector_of, params=params, peer_groups_fn=peer_groups_fn)
    return {
        **_share_check_block(rows),
        "study": STUDY_FILES["l8"],
        "coverage_only": True,
        "labels": {"treatment": "cheap", "control": "equal_weight"},
        "value_coverage": lab_value.coverage_by_year(rows),
        "value_by_sector": lab_value.coverage_by_sector(rows),
        "multi_class_names": sorted({n for r in rows for n in r["multi_class_names"]}),
        "ifrs_no_dei_names": sorted({n for r in rows for n in r["ifrs_no_dei_names"]}),
        "share_mismatch_names": sorted({n for r in rows for n in r.get("share_mismatch_names", ())}),
        "share_class_screen": f"same-filing average share count, factor {params.share_band:g}",
        "coverage_by_rebalance": rows,
        "sectors": _sector_coverage(u["members"], sector_of),
        "l8_inputs": {"edgar_symbols_with_facts": int(sum(1 for f in facts.values() if f))},
        "params": asdict(params),
        "universe": _universe_block(u),
    }


def edgar_fetch_issuance_facts(symbol: str) -> Optional[Dict[str, Any]]:
    """One symbol's EDGAR company facts, trimmed to L11's share-count concepts
    (same client, throttle, ``{}`` for "EDGAR has nothing" and ``None`` for a
    failed fetch as :func:`edgar_fetch_value_facts`)."""
    return edgar_fetch_value_facts(symbol, trim=lab_issuance.trim_companyfacts)


def l11_universe(data: Dict[str, Any], exclusions: Iterable[str], exclusions_sha: Optional[str],
                 rule: UniverseRule = UniverseRule(), *, extra_sessions: Iterable[Any] = (),
                 results_out: Optional[Dict[pd.Timestamp, Any]] = None) -> Dict[str, Any]:
    """L11's calendar, quarterly signal days (last session of March, June,
    September and December: the same days as L8) and point-in-time universe."""
    return l8_universe(data, exclusions, exclusions_sha, rule, extra_sessions=extra_sessions,
                       results_out=results_out)


def run_l11_coverage(data: Dict[str, Any], u: Dict[str, Any], facts: Dict[str, Any], sector_of: Dict[str, str], *,
                     peer_groups_fn: Optional[Callable[..., Any]] = None,
                     params: lab_issuance.L11Params = lab_issuance.L11Params()) -> Dict[str, Any]:
    """L11's coverage pass: net-issuance status per name per quarterly signal
    day, by year and by sector, the usable years and the study file's STOP
    verdict. No book, no return."""
    cal = u["calendar"]
    rows = lab_issuance.l11_coverage(data["raw_close"].reindex(cal), data["adj_close"].reindex(cal),
                                     u["universe"], facts, sector_of, params=params,
                                     peer_groups_fn=peer_groups_fn)
    return {
        "study": STUDY_FILES["l11"],
        "coverage_only": True,
        "labels": {"treatment": "low_issuance", "control": "equal_weight"},
        "issuance_coverage": lab_issuance.coverage_by_year(rows, params),
        "issuance_by_sector": lab_issuance.coverage_by_sector(rows),
        "stop_rule": lab_issuance.stop_verdict(rows, params),
        "outlier_names": sorted({n for r in rows for n in r["outlier_names"]}),
        "multi_class_names": sorted({n for r in rows for n in r["multi_class_names"]}),
        "coverage_by_rebalance": rows,
        "sectors": _sector_coverage(u["members"], sector_of),
        "l11_inputs": {"edgar_symbols_with_facts": int(sum(1 for f in facts.values() if f))},
        "params": asdict(params),
        "universe": _universe_block(u),
    }


#: The wave-2 reads' design-review block (operator request of 2026-12-21, after an
#: independent design review, before any wave-2 read existed). EXPLORATORY: it decides
#: nothing. No guard, Holm family, gate, freeze check or decision reads it (pinned in
#: tests/test_lab_wave2_exploratory.py); the registered primary, arms and guards are unchanged.
EXPLORATORY_REVIEW_KEY = "exploratory_design_review"
EXPLORATORY_REVIEW_NOTE = ("exploratory, decides nothing: added 2026-12-21 at the operator's request after a "
                           "design review, before any wave-2 read existed; no guard, Holm, gate or decision "
                           "reads this block")
#: The lottery draws "matched" to the wave-2 groups' own holding shape: a 63-session
#: hold and a 100-name book, where the registered table has them.
MATCHED_DRAW_HOLD = 63
MATCHED_DRAW_TOP_N = 100


def _private_copy(x: Any) -> Any:
    """A copy of an exploratory computation's input that shares no mutable data with the
    original: frames and series are deep-copied, containers and books rebuilt. Anything
    else (timestamps, calendars, frozen params, the cost model) is passed as is."""
    if isinstance(x, (pd.DataFrame, pd.Series)):
        return x.copy(deep=True)
    if isinstance(x, lab_books.BookResult):
        # holdings' values are tuples of names, so a new dict is a full copy.
        return replace(x, returns=_private_copy(x.returns), gross_returns=_private_copy(x.gross_returns),
                       costs=_private_copy(x.costs), exposure=_private_copy(x.exposure),
                       turnover=_private_copy(x.turnover), holdings=dict(x.holdings))
    if isinstance(x, Mapping):
        return {k: _private_copy(v) for k, v in x.items()}
    if type(x) in (list, tuple, set):
        return type(x)(_private_copy(v) for v in x)
    return x


def isolated_exploratory(what: str, fn: Callable[..., Dict[str, Any]], *args: Any, **kwargs: Any) -> Dict[str, Any]:
    """Run one EXPLORATORY computation so that it can never stop or change a registered read
    (batch review of #1755, 2026-12-21; the precedent is :func:`wave2_draw_window`).

    It works on private copies of its inputs, so a bug in it cannot alter the bars, books or
    report the registered read still uses, and any exception (or a result that would not
    serialize when the read is frozen) is logged and returned as ``{"status": "unavailable",
    "reason": ...}``. Never wrap a registered computation in this: the primary read, the
    200-book build, the guard and the gate must raise."""
    try:
        out = fn(*_private_copy(args), **_private_copy(kwargs))
        json.dumps(_jsonable(out), sort_keys=True)
        return out
    except Exception as exc:  # noqa: BLE001 - an exploratory number must never fail a read
        logger.warning("exploratory computation unavailable (%s); the registered read is unaffected", what,
                       exc_info=True)
        return {"status": "unavailable", "reason": f"{type(exc).__name__}: {exc}"}


def _gross_alpha_vs(book: "lab_books.BookResult", control: "lab_books.BookResult",
                    start: Optional[pd.Timestamp], end: Optional[pd.Timestamp] = None) -> Optional[float]:
    """``lab_lottery.alpha_vs_equal_weight`` on the books' gross (pre-cost) returns;
    None when unmeasurable (too few common days, a degenerate control)."""
    def cut(x: pd.Series) -> pd.Series:
        x = pd.Series(x, dtype=float).dropna()
        return x.loc[pd.Timestamp(start) if start is not None else None:
                     pd.Timestamp(end) if end is not None else None]

    g = getattr(book, "gross_returns", None)
    c = getattr(control, "gross_returns", None)
    if not isinstance(g, pd.Series) or not isinstance(c, pd.Series):
        return None
    frame = pd.concat([cut(g).rename("r"), cut(c).rename("c")], axis=1, join="inner").dropna()
    if len(frame) < lab_stats.MIN_OBS:
        return None
    a = lab_price_books.beta_alpha(frame["r"], frame["c"])["alpha_annualized"]
    return float(a) if a is not None and math.isfinite(a) else None


def wave2_lottery_diagnostics(group_book: "lab_books.BookResult", control: "lab_books.BookResult",
                              books: Mapping[str, "lab_books.BookResult"], block: Mapping[str, Any],
                              start: Optional[pd.Timestamp], end: Optional[pd.Timestamp] = None) -> Dict[str, Any]:
    """EXPLORATORY diagnostics of the 200-draw null (decides nothing; the guard is
    ``guard_inputs.wave2_lottery``, unchanged):

    * ``matched_draws``: the group's alpha rank among only the draws with a
      ``MATCHED_DRAW_HOLD``-session hold and a ``MATCHED_DRAW_TOP_N``-name book (from the
      block's kept ``alphas`` and ``strategies``), with the number of draws used.
    * ``gross_guard``: the guard's rule recomputed on gross (pre-cost) alphas of the same
      books and window: the group's gross alpha against the draws' 90th percentile.

    Each is ``unavailable`` with a reason when it cannot be measured; never a filler."""
    out: Dict[str, Any] = {"note": EXPLORATORY_REVIEW_NOTE}
    specs = block.get("strategies") if isinstance(block.get("strategies"), Mapping) else {}
    ids = sorted(sid for sid, sp in specs.items()
                 if isinstance(sp, Mapping) and sp.get("hold") == MATCHED_DRAW_HOLD
                 and sp.get("top_n") == MATCHED_DRAW_TOP_N)
    matched: Dict[str, Any] = {"hold": MATCHED_DRAW_HOLD, "top_n": MATCHED_DRAW_TOP_N, "ids": ids,
                               "n_draws_matched": len(ids), "n_draws_used": 0, "status": "unavailable",
                               "group_alpha": block.get("e_t_mean_annualized"), "percentile_rank": None,
                               "reason": None}
    alphas = block.get("alphas") if isinstance(block.get("alphas"), Mapping) else None
    if not ids:
        matched["reason"] = (f"unavailable: the table has no draw with a {MATCHED_DRAW_HOLD}-session hold and "
                             f"top {MATCHED_DRAW_TOP_N}")
    elif block.get("status") != "measured" or alphas is None:
        matched["reason"] = "unavailable: the 200-draw guard is not measured, so no draw alphas are kept" + (
            f" ({block['reason']})" if block.get("reason") else "")
    else:
        vals = [float(alphas[i]) for i in ids if i in alphas and lab_lottery._finite(alphas[i])]
        matched["n_draws_used"] = len(vals)
        rank = lab_stats.percentile_rank(matched["group_alpha"], vals)
        if rank is None:
            matched["reason"] = "unavailable: the group's alpha or every matched draw's alpha is not finite"
        else:
            matched.update({"status": "measured", "percentile_rank": rank,
                            "n_draws_below": int(sum(1 for v in vals if v < float(matched["group_alpha"])))})
    out["matched_draws"] = matched

    gross: Dict[str, Any] = {"metric": "gross_alpha_vs_equal_weight", "status": "unavailable",
                             "group_gross_alpha": None, "lottery_p90": None, "passes": None,
                             "percentile_rank": None, "n_measured": 0, "n_strategies": int(len(books)),
                             "reason": None}
    registered = {st.id for st in lab_lottery.draw_wave2_strategies()}
    if start is None:
        gross["reason"] = "unavailable: no comparison start"
    else:
        ga = _gross_alpha_vs(group_book, control, start, end)
        draws = [a for a in (_gross_alpha_vs(b, control, start, end) for b in books.values()) if a is not None]
        gross.update({"group_gross_alpha": ga, "n_measured": len(draws)})
        why = []
        if set(books) != registered:
            why.append("the registered table's books")
        if ga is None:
            why.append("the group's gross alpha")
        if len(draws) < lab_lottery.WAVE2_N_STRATEGIES:
            why.append(f"{lab_lottery.WAVE2_N_STRATEGIES} draws' gross alpha (only {len(draws)} measurable)")
        if why:
            gross["reason"] = "unavailable: " + " and ".join(why)
        else:
            p90 = float(np.percentile(draws, 90))
            gross.update({"status": "measured", "lottery_p90": p90, "passes": bool(ga > p90),
                          "percentile_rank": lab_stats.percentile_rank(ga, draws)})
    out["gross_guard"] = gross
    return out


def l13_no_split_cutoff_schedules(data: Dict[str, Any], u: Dict[str, Any],
                                  events_by_symbol: Mapping[str, Optional[List[Dict[str, Any]]]],
                                  params: lab_events.L7Params = lab_events.L7Params(),
                                  l13_params: lab_announcement.L13Params = lab_announcement.L13Params()
                                  ) -> Dict[str, Any]:
    """EXPLORATORY (decides nothing; the registered L13 keeps the cutoff): L13's
    top_ear and all_reporters_ear schedules built from the raw earnings rows with
    no split cutoff. The registered cutoff drops a flagged name's events before a
    later split using the first post-split EPS, which is future information; EAR
    reads no EPS, so this pair needs no cutoff. Returns the inputs (with the split
    check as reported) and ``lab_announcement.l13_schedules``' result."""
    cal = u["calendar"]
    inp = l7_event_inputs(data, u, events_by_symbol, params, require_estimate=False, split_cutoffs=False)
    built = lab_announcement.l13_schedules(inp["event_set"].usable, data["adj_close"].reindex(cal), u["universe"],
                                           params=l13_params)
    return {"inputs": inp, "built": built}


def wave2_lottery_books(data: Dict[str, Any], control_universe: Dict[str, Any], cost_model: Any, *,
                        strategies: Optional[Sequence["lab_lottery.LotteryStrategy"]] = None
                        ) -> Dict[str, "lab_books.BookResult"]:
    """Wave 2's registered random strategies (``lab_lottery.draw_wave2_strategies``,
    200 of them), net of costs, for guard B of any wave-2 read (L11 to L13;
    lab_README.md, 2026-12-08 (c)). Study-agnostic: ``control_universe`` is the
    read's control's calendar and universe (``{"calendar", "universe"}``) and
    ``data`` its bars (``adj_close``, ``raw_close``, ``raw_volume``), so each
    group's draws run on its own control's universe and bars. Pass the result
    with the control book to ``lab_lottery.wave2_lottery_guard``.

    Built one (factor, lookback) family at a time so only one wide factor frame
    is held at once (200 strategies share at most 30 such frames)."""
    cal = control_universe["calendar"]
    cols = data["adj_close"].columns
    bars = lab_lottery.LotteryBars(
        adj_close=data["adj_close"].reindex(cal),
        raw_close=data["raw_close"].reindex(index=cal, columns=cols),
        volume=data["raw_volume"].reindex(index=cal, columns=cols),
    )
    strategies = list(strategies) if strategies is not None else lab_lottery.draw_wave2_strategies()
    families: Dict[Tuple[str, int], List[Any]] = {}
    for st in strategies:
        families.setdefault((st.factor, st.lookback), []).append(st)
    books: Dict[str, lab_books.BookResult] = {}
    for fam in families.values():
        sch = lab_lottery.lottery_schedules(bars, control_universe["universe"], fam)
        for st in fam:
            books[st.id] = lab_books.simulate_book(st.id, bars.adj_close,
                                                   lab_price_books.from_first_holding(sch["schedules"][st.id]),
                                                   cost_model, SLEEVE_CASH, bars.raw_close)
    return books


def wave2_table_provenance(strategy_ids: Iterable[str]) -> Dict[str, Any]:
    """Which random-strategy table a wave-2 guard was measured on: the count, the
    SHA-256 (first 16 hex) of the sorted ids joined by newlines, and whether that
    hash equals the registered table's (``lab_lottery.draw_wave2_strategies``)."""
    import hashlib

    def digest(ids: Iterable[str]) -> str:
        return hashlib.sha256("\n".join(sorted(str(i) for i in ids)).encode("utf-8")).hexdigest()[:16]

    ids = list(strategy_ids)
    h = digest(ids)
    return {"n_strategies": len(ids), "strategy_ids_sha256": h,
            "table_registered": h == digest(s.id for s in lab_lottery.draw_wave2_strategies())}


def _mean_turnover(book: Any, start: Optional[pd.Timestamp], end: Optional[pd.Timestamp]) -> Optional[float]:
    """A book's mean turnover per fill over ``start`` .. ``end``; None when unmeasurable."""
    t = getattr(book, "turnover", None)
    if not isinstance(t, pd.Series):
        return None
    t = t.loc[pd.Timestamp(start) if start is not None else None:pd.Timestamp(end) if end is not None else None]
    t = t.dropna()
    return float(t.mean()) if len(t) else None


def wave2_lottery_block(group_alpha: Optional[float], books: Mapping[str, "lab_books.BookResult"],
                        control: "lab_books.BookResult", start: Optional[pd.Timestamp],
                        end: Optional[pd.Timestamp] = None, *,
                        strategies: Optional[Sequence["lab_lottery.LotteryStrategy"]] = None) -> Dict[str, Any]:
    """A wave-2 read's ``guard_inputs.wave2_lottery`` (L11 to L13): the guard
    (``lab_lottery.wave2_lottery_guard``) over ``books`` (from
    :func:`wave2_lottery_books`), plus the table's provenance
    (:func:`wave2_table_provenance`), so a frozen read shows the registered R01 to
    R200 table was used. The per-strategy alphas the guard returns when measured
    (``alphas``, keyed by strategy id) are kept, with each draw's spec
    (``strategies``: factor, lookback, direction, hold, top N; ``strategies`` or the
    registered table) and its mean turnover per fill over the window (``turnover``),
    so the null can be audited later (freeze safety, 2026-12-21; they were dropped
    before). A failure building the books is raised by the caller, never recorded
    as a guard."""
    block = lab_lottery.wave2_lottery_guard(group_alpha, books, control, start, end)
    table = list(strategies) if strategies is not None else lab_lottery.draw_wave2_strategies()
    spec = {st.id: st.as_dict() for st in table}
    block["strategies"] = {sid: spec.get(sid) for sid in books}
    block["turnover"] = {sid: _mean_turnover(b, start, end) for sid, b in books.items()}
    block["table"] = wave2_table_provenance(books.keys())
    block["draw_window"] = wave2_draw_window(books, control, start, end)
    if start is None:
        # No comparison start (the arms never co-invested): the draws and the
        # group would be measured over whole histories, not the group's window
        # (batch review 32 br021). Unavailable, never a pass or a fail.
        block.update({"status": "unavailable", "measurable": False, "passes": False,
                      "reason": "unavailable: no comparison start (the arms never co-invest)"})
    return block


def wave2_draw_window(books: Mapping[str, "lab_books.BookResult"], control: "lab_books.BookResult",
                      start: Optional[pd.Timestamp], end: Optional[pd.Timestamp] = None) -> Dict[str, Any]:
    """Where each draw's alpha window starts, against the group's (batch review 32 br020).

    ``lab_lottery.alpha_vs_equal_weight`` measures each draw on the days it and the
    control both have a return inside ``start`` .. ``end``. A draw still warming up
    (a 252-day lookback, a thin early universe) starts later than the window, so its
    alpha covers fewer days than the group's. This records how many do and the latest
    start, so a frozen read shows whether the 200 alphas share the group's window. It
    is a measurement only: the guard's verdict is unchanged. Never raises.
    """
    try:
        ctrl = lab_lottery._slice(control.returns, start, end)
        if ctrl.empty:
            return {"window_first_day": None, "n_draws_start_late": None, "latest_draw_start": None,
                    "reason": "the control has no return in the window"}
        first_day = ctrl.index[0]
        late, latest = 0, None
        for b in books.values():
            r = lab_lottery._slice(b.returns, start, end)
            common = r.index.intersection(ctrl.index)
            if len(common) == 0:
                continue
            d0 = common.min()
            if d0 > first_day:
                late += 1
                latest = d0 if latest is None or d0 > latest else latest
        return {"window_first_day": str(pd.Timestamp(first_day).date()), "n_draws_start_late": int(late),
                "latest_draw_start": str(pd.Timestamp(latest).date()) if latest is not None else None,
                "reason": None}
    except Exception as exc:  # noqa: BLE001 - a diagnostic must never fail a read
        return {"window_first_day": None, "n_draws_start_late": None, "latest_draw_start": None,
                "reason": f"unavailable: {type(exc).__name__}"}


#: L11's exploratory rankable-names comparison is also read from this day (the design
#: review of 2026-12-21; the registered comparison start is unchanged).
L11_RANKABLE_ALSO_FROM = "2012-01-01"


def l11_rankable_block(closes: pd.DataFrame, raw: pd.DataFrame, rankable_schedule: Mapping[Any, Any],
                       low_returns: pd.Series, cost_model: Any, t0: pd.Timestamp, t_reg: Optional[pd.Timestamp], *,
                       seed: int = lab_stats.DEFAULT_SEED, n_draws: int = lab_stats.DEFAULT_N_DRAWS
                       ) -> Dict[str, Any]:
    """EXPLORATORY (decides nothing): low_issuance's d_t against an equal-weight book of
    every name L11 ranked at each rebalance (EDGAR-measured, sector-labelled).

    The primary window is the first usable year (operator, 2026-12-21); the registered 2010
    start and 2012-01-01 are read beside it, each only when it is a different window (else
    marked ``same_as``, never read twice)."""
    rankable = lab_books.simulate_book("rankable_equal_weight", closes,
                                       lab_price_books.from_first_holding(rankable_schedule),
                                       cost_model, SLEEVE_CASH, raw)
    r2012 = max(pd.Timestamp(L11_RANKABLE_ALSO_FROM), t0)

    def read(start: Optional[pd.Timestamp]) -> Dict[str, Any]:
        if rankable.start is None:
            return {"d_t": {"reason": "unavailable: the rankable book never held a name"}}
        if start is None:
            return {"d_t": {"reason": "unavailable: no registered-start fill held names"}}
        return compare(low_returns, rankable.returns, start, seed, n_draws)

    same = {"same_as": "from_comparison_start"}
    return {
        "what": ("low_issuance against an equal-weight book of every name L11 ranked at each quarterly "
                 "rebalance (EDGAR-measured and in a sector peer group), net of costs"),
        "from_comparison_start": read(t0),
        "from_registered_start": dict(same) if t_reg == t0 else read(t_reg),
        "from_2012": dict(same) if r2012 == t0 else read(r2012),
        "from_2012_start": str(r2012.date()),
        "rankable_arm": rankable.summary(t0),
    }


def run_l11(data: Dict[str, Any], u: Dict[str, Any], ew_universe: Dict[str, Any], facts: Dict[str, Any],
            sector_of: Dict[str, str], cost_model: Any, *,
            seed: int = lab_stats.DEFAULT_SEED, n_draws: int = lab_stats.DEFAULT_N_DRAWS,
            gate: Optional[Callable[..., Dict[str, Any]]] = None,
            peer_groups_fn: Optional[Callable[..., Any]] = None,
            guard_start: Optional[pd.Timestamp] = None,
            params: Optional[lab_issuance.L11Params] = None,
            book_params: Optional[lab_issuance.L11BookParams] = None,
            lottery_strategies: Optional[Sequence[Any]] = None) -> Dict[str, Any]:
    """L11's books and read (``docs/experiments/l11_net_issuance.md``, dated note of
    2026-12-21, later): low_issuance (quarterly, sector-neutral, 20/40 band)
    against the shared monthly ``lab/control/equal_weight``; primary raw d_t.

    The STOP rule is applied again from this read's own coverage table first:
    if it stops, no book is simulated and no return is computed. Both arms are
    gated; guard B is wave 2's 200-draw lottery (alpha against equal weight).
    The opposite tail, beta/alpha, turnover, the random control and the 2015+
    sub-period are exploratory."""
    params = params or lab_issuance.L11Params()
    book_params = book_params or lab_issuance.L11BookParams()
    cal = u["calendar"]
    closes = data["adj_close"].reindex(cal)
    raw = data["raw_close"].reindex(cal)
    rows = lab_issuance.l11_coverage(raw, closes, u["universe"], facts, sector_of, params=params,
                                     peer_groups_fn=peer_groups_fn)
    stop = lab_issuance.stop_verdict(rows, params)
    window = lab_issuance.window_from_coverage(rows, params)
    report: Dict[str, Any] = {
        "study": STUDY_FILES["l11"],
        "wave": "wave2",
        "labels": {"treatment": "low_issuance", "control": "equal_weight"},
        "control_sleeve_id": lab_price_books.EQUAL_WEIGHT_SLEEVE_ID,
        "primary": "d_t = low_issuance - equal_weight, net daily return (raw; not a risk-changing treatment)",
        "params": asdict(params),
        "book_params": asdict(book_params),
        "registered_start": book_params.study_start,
        "window_recomputed": window,
        "coverage_pass_first_usable_year": lab_issuance.COVERAGE_PASS_FIRST_USABLE_YEAR,
        "window_matches_coverage_pass": lab_issuance.window_matches_coverage_pass(window),
        "universe": _universe_block(u),
        "equal_weight_universe": _universe_block(ew_universe),
        "issuance_coverage": lab_issuance.coverage_by_year(rows, params),
        "issuance_by_sector": lab_issuance.coverage_by_sector(rows),
        "stop_rule": stop,
        "share_class_screen": "EDGAR counts only: multi-class screen, outlier rule, 400-day age limit "
                              "(no FMP cross-check; l11_net_issuance.md, 2026-12-21)",
        "sectors": _sector_coverage(u["members"], sector_of),
        "l11_inputs": {"edgar_symbols_with_facts": int(sum(1 for f in facts.values() if f))},
    }
    unavailable = {"d_t": {"reason": ""}, "years": None, "rho": None, "detectable_sharpe_gain": None,
                   "sharpe_treatment": None, "sharpe_control": None, "max_drawdown_treatment": None,
                   "max_drawdown_control": None, "metric": "raw_d_t"}
    if stop["stop"]:
        report["comparison_start"] = None
        report["primary_read"] = {**unavailable, "d_t": {"reason": "unavailable: the STOP rule stopped the group ("
                                                         + "; ".join(stop["reasons"]) + "); no return computed"}}
        report["subperiod_2015"] = {"d_t": {}}
        return report
    built = lab_issuance.build_l11_books(raw, closes, u["universe"], facts, sector_of, cost_model,
                                         sleeve_cash=SLEEVE_CASH, params=params, book_params=book_params,
                                         peer_groups_fn=peer_groups_fn)
    books: Dict[str, lab_books.BookResult] = dict(built["books"])
    books["equal_weight"] = equal_weight_book(data, ew_universe, cost_model)
    ecal = ew_universe["calendar"]
    books["control"] = lab_books.simulate_book(
        "control", data["adj_close"].reindex(ecal), lab_price_books.random_schedule(ecal, ew_universe["universe"]),
        cost_model, SLEEVE_CASH, data["raw_close"].reindex(ecal))
    sched = built["schedules"]
    # Operator decision of 2026-12-21 (the card answered after the correction note): the primary window starts at
    # the first usable year of this read's own coverage table; the literal registered start (the 2010 floor) is
    # read beside it, exploratory, in this same frozen read. Without a usable year the STOP rule has stopped above.
    primary_floor = window.get("start_date") or book_params.study_start
    t0 = lab_issuance.comparison_start(cal, sched["low_issuance"], books["equal_weight"].start,
                                       replace(book_params, study_start=primary_floor))
    t_reg = lab_issuance.comparison_start(cal, sched["low_issuance"], books["equal_weight"].start, book_params)
    report["comparison_start"] = str(t0.date()) if t0 is not None else None
    report["primary_window_rule"] = "first usable year (operator, 2026-12-21)"
    report["primary_floor"] = primary_floor
    report["registered_comparison_start"] = str(t_reg.date()) if t_reg is not None else None
    report["selection_log"] = built["log"]
    if t0 is None:
        report["primary_read"] = {**unavailable, "d_t": {"reason": "unavailable: low_issuance never held a name "
                                                         f"from {book_params.study_start}, or the equal-weight "
                                                         "arm was never invested"}}
        report["subperiod_2015"] = {"d_t": {}}
        return report
    sub0 = max(pd.Timestamp(SUBPERIOD_START), t0)
    low, ew = books["low_issuance"], books["equal_weight"]
    primary = compare(low.returns, ew.returns, t0, seed, n_draws)
    primary["metric"] = "raw_d_t"
    group_alpha = lab_lottery.alpha_vs_equal_weight(low, ew, t0)
    lot_books = wave2_lottery_books(data, ew_universe, cost_model, strategies=lottery_strategies)
    lottery = wave2_lottery_block(group_alpha, lot_books, ew, t0, strategies=lottery_strategies)
    diagnostics = isolated_exploratory("L11 lottery-null diagnostics", wave2_lottery_diagnostics, low, ew, lot_books,
                                       lottery, t0)
    del lot_books
    rankable_block = isolated_exploratory("L11 rankable-names book", l11_rankable_block, closes, raw,
                                          built.get("rankable_schedule"), low.returns, cost_model, t0, t_reg,
                                          seed=seed, n_draws=n_draws)
    report.update({
        "primary_read": primary,
        "subperiod_2015": compare(low.returns, ew.returns, sub0, seed, n_draws),
        "exploratory": {
            "gross_d_t": compare(low.gross_returns, ew.gross_returns, t0, seed, n_draws),
            "from_registered_start": (compare(low.returns, ew.returns, t_reg, seed, n_draws) if t_reg is not None
                                      else {"d_t": {"reason": "unavailable: no fill held names"}}),
            "opposite_tail_high_issuance_vs_equal_weight": compare(books["high_issuance"].returns, ew.returns, t0,
                                                                   seed, n_draws),
            "low_issuance_vs_control": compare(low.returns, books["control"].returns, t0, seed, n_draws),
            "beta_alpha_low_issuance_on_equal_weight": lab_price_books.beta_alpha(low.returns, ew.returns, t0),
            "beta_alpha_equal_weight_on_low_issuance": lab_price_books.beta_alpha(ew.returns, low.returns, t0),
            "name_turnover": {t: lab_price_books.name_turnover(sched[t]) for t in lab_issuance.TAILS},
            "us_gaap_fallback_by_rebalance": [{k: r[k] for k in ("signal_day", "ranked", "us_gaap_fallback_ranked",
                                                                 "held_low_issuance", "us_gaap_fallback_held")}
                                              for r in built["log"]],
            "overlap_with_l3_quality": "not computed: needs L3's books, which this read does not build",
            "overlap_with_l8_value": ("not computed: needs L8's books, which this read does not build "
                                      "(l11_net_issuance.md, 2026-12-21)"),
        },
        "arms": {k: b.summary(t0) for k, b in books.items()},
        "guard_inputs": {
            "e_t_vs_equal_weight": equal_weight_guard_input(low, ew, t0, guard_start, seed=seed, n_draws=n_draws),
            "wave2_lottery": lottery,
        },
        EXPLORATORY_REVIEW_KEY: {
            "note": EXPLORATORY_REVIEW_NOTE,
            "lottery_null_diagnostics": diagnostics,
            "low_issuance_vs_rankable_equal_weight": rankable_block,
        },
    })
    if gate is not None:
        report["gate"] = {arm: gate(books[arm], t0) for arm in ("low_issuance", "equal_weight")}
    return report


# ---------------------------------------------------------------------------
# Wave 3 (L14 to L16): the coverage passes and the reads. Registered in
# docs/experiments/l14_residual_reversal.md, l15_earnings_cycle.md and
# l16_dividend_month.md (2026-12-21). Every report carries ``report["stop"]``
# (the convention of :func:`wave3_stop_problems`), built from the module's own
# coverage of this run's inputs before any book is simulated.
# ---------------------------------------------------------------------------

def _wave3_report(study: str, u: Dict[str, Any], labels: Tuple[str, str], primary: str, params: Any,
                  coverage: Dict[str, Any], stop: Dict[str, Any]) -> Dict[str, Any]:
    """What a wave-3 coverage pass and read share. Counts and dates only, no return."""
    return {
        "study": STUDY_FILES[study],
        "wave": 3,
        "labels": {"treatment": labels[0], "control": labels[1]},
        "control_sleeve_id": f"{STUDY_FILES[study]}/{labels[1]}",
        "primary": primary,
        "params": asdict(params),
        "universe": _universe_block(u),
        "stop": stop,
        "wave3_coverage": coverage,
    }


def _wave3_no_read(report: Dict[str, Any], reason: str) -> Dict[str, Any]:
    """``report`` with an unavailable read: nothing was simulated or nothing could be compared."""
    keys = ("years", "rho", "detectable_sharpe_gain", "sharpe_treatment", "sharpe_control",
            "max_drawdown_treatment", "max_drawdown_control")
    report["comparison_start"] = None
    report["primary_read"] = {"metric": "raw_d_t", "d_t": {"reason": f"unavailable: {reason}"},
                              **{k: None for k in keys}}
    report["subperiod_2015"] = {"status": "unavailable", "reason": f"unavailable: {reason}", "d_t": {}}
    return report


def _side_book_compare(a: "lab_books.BookResult", b: "lab_books.BookResult", t0: pd.Timestamp, seed: int,
                       n_draws: int) -> Dict[str, Any]:
    """EXPLORATORY: ``a`` against ``b``, net and gross, from the later of ``t0`` and the session
    after both first held a name. A side book can sit in cash at a fill where it has no name;
    ``fills_without_a_name`` counts those from the start."""
    first = lab_price_books._later_start(a, b)
    if first is None:
        return {"status": "unavailable", "reason": "one of the two books never held a name"}
    start = max(t0, first)
    return {
        "start": str(start.date()),
        "net": compare(a.returns, b.returns, start, seed, n_draws),
        "gross": compare(a.gross_returns, b.gross_returns, start, seed, n_draws),
        "fills_without_a_name": {
            x.name: int(sum(1 for d, names in x.holdings.items() if pd.Timestamp(d) >= start and not names))
            for x in (a, b)},
    }


def _wave3_read(report: Dict[str, Any], data: Dict[str, Any], u: Dict[str, Any], built: Dict[str, Any],
                cost_model: Any, extra: Mapping[str, Tuple[Callable[..., Any], Tuple[Any, ...]]], *,
                seed: int, n_draws: int, gate: Optional[Callable[..., Dict[str, Any]]],
                guard_start: Optional[pd.Timestamp]) -> Dict[str, Any]:
    """The read every wave-3 group and L17 share: raw d_t, the sub-period, the listed exploratory
    items, guard B on the registered 200 draws and the gate of both arms.

    ``extra`` holds a group's own exploratory items (name -> function and arguments). Every
    exploratory item runs through :func:`isolated_exploratory`, so none can stop or change the
    registered read; the primary, the 200-draw build, the guard and the gate raise."""
    trt, ctl = report["labels"]["treatment"], report["labels"]["control"]
    books: Dict[str, lab_books.BookResult] = built["books"]
    t0 = built["comparison_start"]
    if t0 is None:
        return _wave3_no_read(report, "the two arms never both held a name with a session after it")
    t, c, ew = books[trt], books[ctl], books["equal_weight"]
    sub0 = max(pd.Timestamp(SUBPERIOD_START), t0)

    def item(name: str, fn: Callable[..., Any], *args: Any) -> Any:
        return isolated_exploratory(f"{report['study']}: {name}", fn, *args)

    primary = compare(t.returns, c.returns, t0, seed, n_draws)
    primary["metric"] = "raw_d_t"
    report.update({
        "comparison_start": str(t0.date()),
        "primary_read": primary,
        "subperiod_2015": item("2015+ sub-period", compare, t.returns, c.returns, sub0, seed, n_draws),
        "exploratory": {
            "gross_d_t": item("gross d_t", compare, t.gross_returns, c.gross_returns, t0, seed, n_draws),
            **{f"{arm}_vs_{ref}": item(f"{arm} vs {ref}", compare, books[arm].returns, books[ref].returns, t0,
                                       seed, n_draws)
               for arm in (trt, ctl) for ref in ("equal_weight", "control")},
            f"beta_alpha_{trt}_on_{ctl}": item("beta/alpha", lab_price_books.beta_alpha, t.returns, c.returns, t0),
            "turnover": {arm: item(f"{arm} turnover", _arm_turnover, built["schedules"][arm], books[arm], t0)
                         for arm in (trt, ctl)},
            **{name: item(name, fn, *args) for name, (fn, args) in extra.items()},
        },
        "arms": {k: b.summary(t0) for k, b in books.items()},
        "guard_inputs": {"e_t_vs_equal_weight": equal_weight_guard_input(
            t, ew, t0, guard_start, seed=seed, n_draws=n_draws)},
    })
    # Guard B (lab_README.md, wave 3 item 3): the treatment's alpha against lab/control/equal_weight
    # over the group's own window, against the registered 200 draws' alpha over the same window (all
    # from t0, never before the registered start). A failure building them raises: nothing freezes.
    lot_books = wave2_lottery_books(data, u, cost_model)
    lottery = wave2_lottery_block(lab_lottery.alpha_vs_equal_weight(t, ew, t0), lot_books, ew, t0)
    report["guard_inputs"]["wave2_lottery"] = lottery
    report[EXPLORATORY_REVIEW_KEY] = {
        "note": EXPLORATORY_REVIEW_NOTE,
        "lottery_null_diagnostics": isolated_exploratory(
            f"{report['study']}: lottery-null diagnostics", wave2_lottery_diagnostics, t, ew, lot_books, lottery, t0),
    }
    del lot_books
    if gate is not None:
        report["gate"] = {arm: gate(books[arm], t0) for arm in (trt, ctl)}
    return report


def _arm_turnover(schedule: Mapping[Any, Any], book: "lab_books.BookResult", t0: pd.Timestamp) -> Dict[str, Any]:
    """EXPLORATORY: names replaced per fill (from the arm's first holding) and value traded per
    fill from ``t0``."""
    return {**lab_price_books.name_turnover(lab_price_books.from_first_holding(dict(schedule))),
            "mean_value_traded_per_fill": _mean_turnover(book, t0, None)}


#: The sanity floor on each wave-3 group's vendor input: ``(what a name must have at least one of,
#: the least mean share of a month's universe members that has it)``, over every monthly universe
#: signal (:func:`mean_member_share`). NOT a registered rule, a check that the input was read at all:
#: far below any real level (the registered sector label lows are about 74% of a year's members), far
#: above a renamed column or a mostly empty download. "At any time" uses rows dated after a signal on
#: purpose: it asks whether the vendor served the name, and no schedule or window reads it.
WAVE3_INPUT_FLOORS: Dict[str, Tuple[str, float]] = {
    "l14": ("a sector label", 0.60),
    "l15": ("a usable earnings report", 0.50),
    "l16": ("a regular ex-dividend date", 0.25),
    # Wave 5 (lab_README.md, 2026-12-26, item 5).
    "l18": ("a filing with a fact this group reads", 0.50),
    "l19": ("a session with volume", 0.50),
    "l20": ("a filing with a fact this group reads", 0.50),
}


def mean_member_share(universe: Mapping[Any, Sequence[str]], usable: Iterable[str]) -> Optional[float]:
    """The mean, over the monthly universe signals, of the share of that month's members in
    ``usable``. Member-months, not names ever in: about half of the names that were ever members
    carry a sector label, because the ones that left are the ones today's map lacks."""
    have = {str(s) for s in usable}
    shares = [sum(1 for m in names if str(m) in have) / len(names) for names in universe.values() if len(names)]
    return float(np.mean(shares)) if shares else None


def _l15_events(data: Dict[str, Any], u: Dict[str, Any], events_by_symbol: Mapping[str, Any]
                ) -> Tuple[Dict[str, Any], pd.DataFrame]:
    """L15's fetched rows of members, and their usable reports dated no later than the last bar."""
    rows = {s: events_by_symbol.get(s) for s in u["members"] if events_by_symbol.get(s) is not None}
    return rows, lab_earnings_cycle.usable_reports(rows, as_of=last_bar_day(data))


def _l16_ex_dates(data: Dict[str, Any], u: Dict[str, Any], dividends_by_symbol: Mapping[str, Any]
                  ) -> Tuple[Dict[str, Any], Dict[str, pd.DatetimeIndex]]:
    """L16's fetched rows of members, and their regular ex-dates no later than the last bar."""
    end = last_bar_day(data)
    rows = {s: dividends_by_symbol.get(s) for s in u["members"] if dividends_by_symbol.get(s) is not None}
    # A row dated after the last bar (a declared future ex-date) is dropped here as well as by the rule.
    ex_dates = {s: d[d <= end] for s, d in lab_dividend_month.regular_ex_dates(rows).items()}
    return rows, {s: d for s, d in ex_dates.items() if len(d)}


def wave3_input_problems(data: Dict[str, Any], u: Dict[str, Any], start: str,
                         fetch_block: Optional[Mapping[str, Mapping[str, Any]]] = None,
                         rows: Optional[Mapping[str, Any]] = None,
                         sector_map: Optional[Mapping[str, Any]] = None,
                         study: Optional[str] = None,
                         sector_of: Optional[Mapping[str, Any]] = None) -> List[str]:
    """Why a wave-3 coverage pass or read must not be made from these inputs; empty when it may.

    The scheduler freezes a coverage pass once, and a STOP in it is permanent (the read never
    runs). So a pass on broken inputs is refused (``FREEZE_REFUSED_EXIT``, retried on the next
    pass), where a wave-2 pass is only reported: bars that start late, no universe, a failed
    vendor fetch, not one row for any name, or an empty sector map. With ``study``, also when
    the rows (or ``sector_of``) are there but hardly any of them can be used: below
    :data:`WAVE3_INPUT_FLOORS`. That floor is judged only on a complete fetch."""
    out: List[str] = []
    cal = u["calendar"]
    if not len(cal) or pd.Timestamp(cal[0]) > pd.Timestamp(start) + pd.Timedelta(days=10):
        out.append(f"the bars start {cal[0].date() if len(cal) else 'nowhere'}, not at the data start {start}")
    if not u["members"]:
        out.append("no universe member")
    for key, blk in (fetch_block or {}).items():
        if isinstance(blk, Mapping) and blk.get("failed"):
            names = [str(s) for s in blk.get("failed_symbols") or []]
            shown = ", ".join(names[:10]) + (f" and {len(names) - 10} more" if len(names) > 10 else "")
            out.append(f"{key}: {blk['failed']} of {blk['requested']} fetches failed" + (f" ({shown})" if shown else ""))
    if rows is not None and not any(rows.values()):
        out.append("no name has a single vendor row")
    if sector_map is not None and not sector_map.get("n_symbols"):
        out.append("the sector map is empty or unread")
    if out or study not in WAVE3_INPUT_FLOORS:
        return out
    if study == "l14":
        from signals.sector_quality_rank import _has_sector_label

        labels = {str(s): str(v) for s, v in (sector_of or {}).items() if _has_sector_label(v)}
        usable: Iterable[str] = labels
        if len({labels[m] for m in u["members"] if m in labels}) == 1:
            out.append("the sector map gives every labelled member the same sector")
    elif study == "l15":
        usable = _l15_events(data, u, rows or {})[1]["symbol"].unique()
    elif study == "l18":  # share counts are L20's: alone they would hide missing us-gaap figures
        usable = [s for s, f in (rows or {}).items()
                  if f and any(c in (f["facts"].get("us-gaap") or {}) for c in lab_cash_profitability.US_GAAP_CONCEPTS)]
    elif study == "l20":
        usable = [s for s, f in (rows or {}).items() if f]
    elif study == "l19":
        traded = (data["raw_volume"] > 0).any()
        usable = traded.index[traded]
    else:
        usable = _l16_ex_dates(data, u, rows or {})[1]
    what, floor = WAVE3_INPUT_FLOORS[study]
    share = mean_member_share(u["universe"], usable)
    if share is None or share < floor:
        got = "unmeasurable" if share is None else f"{share:.1%} of a month's universe members on average"
        out.append(f"names with at least {what}: {got}, below the {floor:.0%} sanity floor (a wrong or mostly "
                   "empty vendor input, not a coverage verdict)")
    return out


def released_symbol_problems(released: Sequence[str], members: Sequence[str], cache: Optional[Path], end: str,
                             kind: str, row_type: type = list) -> List[str]:
    """Why the operator's ``--released-failed-symbols`` cannot be applied: a name outside the
    universe, or one whose rows this group already holds (it did not fail)."""
    if not released:
        return []
    held = read_peer_events(cache, end, kind, row_type) if cache is not None else {}
    out = [f"released {s} is not a universe member" for s in released if s not in set(members)]
    return out + [f"released {s} did not fail: its rows are in this group's cache" for s in released if s in held]


def _refuse_wave3_coverage(study: str, reasons: Sequence[str], as_json: bool,
                           loaded: Optional[Mapping[str, Any]] = None) -> bool:
    """True (nothing reported) when :func:`wave3_input_problems` found a reason. ``loaded`` is
    the loader's result: the record names the symbols whose fetch failed, and apart from them
    those never asked for (the job's reservation was used up), which did not fail."""
    if not reasons:
        return False
    if as_json:
        skipped = set(((loaded or {}).get("stats") or {}).get("not_requested") or [])
        failed = sorted(s for s, v in ((loaded or {}).get("rows") or {}).items() if v is None and s not in skipped)
        print(json.dumps({"study": STUDY_FILES[study], "coverage_refused": True, "reasons": list(reasons),
                          "failed_symbols": failed, "not_requested_symbols": sorted(skipped)},
                         indent=2, sort_keys=True))
    print(f"--coverage-only refused for {STUDY_FILES[study]}: " + "; ".join(reasons)
          + ". A STOP in a frozen coverage is permanent, so none is judged on these inputs; retried on the "
            "next run.", file=sys.stderr)
    return True


def wave3_coverage_lines(report: Dict[str, Any]) -> List[str]:
    """A wave-3 coverage pass by year, its window and the STOP verdict. No returns."""
    cov, stop = report["wave3_coverage"], report["stop"]
    lines = [f"Study {report['study']}: coverage by year (no return computed)"]
    rows = cov.get("by_year") or cov.get("years") or []
    if rows:
        cols = [k for k, v in rows[0].items() if not isinstance(v, dict)]
        lines.append("  ".join(cols))
        for r in rows:
            lines.append("  ".join("unavailable" if r[c] is None else
                                   (f"{r[c]:.3f}" if isinstance(r[c], float) else str(r[c])) for c in cols))
    lines.append(f"Registered window starts: {stop['window_start'] or 'unavailable'}")
    lines.append("STOP rule: " + ("STOP, the read never runs (" + "; ".join(stop["reasons"]) + ")"
                                  if stop["triggered"] else "not triggered"))
    w = report["universe"]
    lines.append(f"Universe: {w['rebalances']} rebalances, {w['short_rebalances']} short of {w['rule']['size']} "
                 f"(smallest {w['min_size']})")
    lines.extend(_data_lines(report))
    return lines


# --- L14 -------------------------------------------------------------------
def run_l14(data: Dict[str, Any], u: Dict[str, Any], sector_of: Dict[str, str], cost_model: Any, *,
            seed: int = lab_stats.DEFAULT_SEED, n_draws: int = lab_stats.DEFAULT_N_DRAWS,
            gate: Optional[Callable[..., Dict[str, Any]]] = None, coverage_only: bool = False,
            guard_start: Optional[pd.Timestamp] = None, params: Any = None) -> Dict[str, Any]:
    """L14: ``sector_losers`` (treatment) against ``raw_losers`` (control), weekly, primary raw
    d_t (``l14_residual_reversal.md``). STOP: fewer than 10 full calendar years with a median
    pool of at least 250 names. With ``coverage_only``, or when it stops, no book is simulated."""
    params = params or lab_sector_reversal.L14Params()
    cal = u["calendar"]
    closes = data["adj_close"].reindex(cal)
    start = pd.Timestamp(L14_STUDY_START)
    cov = lab_sector_reversal.l14_coverage(closes, u["universe"], sector_of, params, start=start)
    sv = cov["stop"]
    reasons = ([f"{sv['qualifying_years']} full calendar years with a median pool of at least {sv['min_names']} "
                f"names, fewer than {sv['min_years']}"] if sv["stop"] else [])
    report = _wave3_report("l14", u, lab_sector_reversal.ARMS,
                           "d_t = sector_losers - raw_losers, net daily return", params, cov,
                           {**{k: v for k, v in sv.items() if k != "stop"}, "triggered": bool(sv["stop"]),
                            "reasons": reasons, "window_start": L14_STUDY_START})
    report["sectors"] = _sector_coverage(u["members"], sector_of)
    if coverage_only:
        report["coverage_only"] = True
        return report
    if report["stop"]["triggered"]:
        return _wave3_no_read(report, "the STOP rule stopped the group (" + "; ".join(reasons)
                              + "); no return computed")
    built = lab_sector_reversal.build_l14_books(closes, u["universe"], sector_of, cost_model,
                                                sleeve_cash=SLEEVE_CASH, params=params,
                                                trade_prices=data["raw_close"].reindex(cal), start=start)
    sector, raw = lab_sector_reversal.ARMS
    books, sch, t0 = built["books"], built["schedules"], built["comparison_start"]
    extra = {
        f"beta_alpha_{sector}_on_equal_weight": (lab_price_books.beta_alpha,
                                                 (books[sector].returns, books["equal_weight"].returns, t0)),
        "mean_largest_sector_share": (dict, (cov["mean_largest_sector_share"],)),
        "overlap_sector_losers_in_raw_losers": (lab_residual_momentum.book_overlap, (sch[sector], sch[raw], t0)),
    }
    return _wave3_read(report, data, u, built, cost_model, extra, seed=seed, n_draws=n_draws, gate=gate,
                       guard_start=guard_start)
# --- end L14


# --- L17 -------------------------------------------------------------------
def run_l17(data: Dict[str, Any], u: Dict[str, Any], cost_model: Any, *,
            seed: int = lab_stats.DEFAULT_SEED, n_draws: int = lab_stats.DEFAULT_N_DRAWS,
            gate: Optional[Callable[..., Dict[str, Any]]] = None, coverage_only: bool = False,
            guard_start: Optional[pd.Timestamp] = None, params: Any = None) -> Dict[str, Any]:
    """L17: ``patient_losers`` (treatment) against ``losers``, L5's own rule (control), weekly,
    primary raw d_t (``l17_low_turnover_reversal.md``). Not a wave-3 group, but its read has the
    same parts, so it goes through :func:`_wave3_read`. With ``coverage_only`` the report holds
    names ranked, names held and name turnover, and no return."""
    params = params or lab_patient_reversal.L17Params()
    cal = u["calendar"]
    closes = data["adj_close"].reindex(cal)
    patient, losers = lab_patient_reversal.ARMS
    report: Dict[str, Any] = {
        "study": STUDY_FILES["l17"],
        "wave": 4,
        "labels": {"treatment": patient, "control": losers},
        "control_sleeve_id": f"{STUDY_FILES['l5']}/{losers}",
        "primary": "d_t = patient_losers - losers, net daily return",
        "params": asdict(params),
        "universe": _universe_block(u),
    }

    def membership(sch: Mapping[str, Any], log: List[Dict[str, Any]]) -> Dict[str, Any]:
        return {**{arm: lab_price_books.name_turnover(lab_price_books.from_first_holding(sch[arm]))
                   for arm in (patient, losers)}, "by_signal": log}

    if coverage_only:
        sch = lab_patient_reversal.l17_schedules(closes, u["universe"], params)
        report["membership"] = membership(sch, sch["log"])
        report["coverage_only"] = True
        return report
    built = lab_patient_reversal.build_l17_books(closes, u["universe"], cost_model, sleeve_cash=SLEEVE_CASH,
                                                 params=params, trade_prices=data["raw_close"].reindex(cal))
    books, sch, t0 = built["books"], built["schedules"], built["comparison_start"]
    report["membership"] = membership(sch, built["log"])
    extra: Dict[str, Tuple[Callable[..., Any], Tuple[Any, ...]]] = {
        f"beta_alpha_{arm}_on_{label}": (lab_price_books.beta_alpha, (books[arm].returns, books[ref].returns, t0))
        for arm in (patient, losers) for label, ref in (("equal_weight", "equal_weight"), ("random", "control"))}
    extra.update({f"holding_time_{arm}": (lab_patient_reversal.holding_time, (sch[arm], t0))
                  for arm in (patient, losers)})
    extra[f"overlap_{patient}_in_{losers}"] = (lab_residual_momentum.book_overlap, (sch[patient], sch[losers], t0))
    return _wave3_read(report, data, u, built, cost_model, extra, seed=seed, n_draws=n_draws, gate=gate,
                       guard_start=guard_start)
# --- end L17


# --- Wave 5 (L18 to L20) ---------------------------------------------------
#: Industry groups L18 and L20 leave out: the papers' SIC 6000 to 6999.
WAVE5_EXCLUDED_SECTORS: Tuple[str, ...] = ("Financial Services", "Real Estate")
#: Each group's registered recipe (docs/experiments/l18_*.md, l19_*.md, l20_*.md).
WAVE5_RECIPES: Dict[str, lab_recipe.Recipe] = {
    "l18": lab_recipe.Recipe("cash_profitable", lab_cash_profitability.STATUSES, floor_year=2010, min_years=8,
                             exclude_sectors=WAVE5_EXCLUDED_SECTORS, flags=lab_cash_profitability.FLAGS),
    "l19": lab_recipe.Recipe("falling_volume", lab_volume_trend.STATUSES, floor_year=2007, min_years=10,
                             by_sector=False),
    "l20": lab_recipe.Recipe("profitable_low_issuance", lab_profitable_issuance.STATUSES, floor_year=2010,
                             min_years=8, exclude_sectors=WAVE5_EXCLUDED_SECTORS,
                             sides=lab_profitable_issuance.SIDES),
}
#: The kind of L18's and L20's EDGAR facts caches: one trim, so either can be copied from the other.
#: ``v2``: the trim keeps more labels (2026-12-26); a file trimmed to the first list is never reused.
WAVE5_FACTS_KIND = "edgar_wave5_facts_v2"


def trim_wave5_facts(facts: Any) -> Dict[str, Any]:
    """Only the tags L18 and L20 read, from a full EDGAR ``companyfacts`` dict; ``{}`` when there is
    none of them (a real "no facts", never a fetch failure)."""
    ns_all = facts.get("facts") if isinstance(facts, Mapping) else None
    if not isinstance(ns_all, Mapping):
        return {}
    kept: Dict[str, Dict[str, Any]] = {}
    wanted = dict.fromkeys([*(("us-gaap", c) for c in lab_cash_profitability.US_GAAP_CONCEPTS),
                            *lab_profitable_issuance.FACT_CONCEPTS])
    for ns, concept in wanted:
        src = ns_all.get(ns)
        if isinstance(src, Mapping) and concept in src:
            kept.setdefault(ns, {})[concept] = src[concept]
    return {"facts": kept} if kept else {}


def edgar_fetch_wave5_facts(symbol: str) -> Optional[Dict[str, Any]]:
    """One symbol's EDGAR company facts for L18 and L20 (same client, throttle and ``{}`` / ``None``
    meanings as :func:`edgar_fetch_value_facts`)."""
    return edgar_fetch_value_facts(symbol, trim=trim_wave5_facts)


def wave5_facts_fetch(fetch: Callable[[str], Any], peer_cache: Optional[Path], end: str) -> Callable[[str], Any]:
    """``fetch``, answered from ``peer_cache`` (the other group's dated cache, read only and only when it
    was fetched for exactly ``end``) where that holds the name. It only saves SEC requests: each group
    keeps its own cache, so what one group fetched or released never changes the other's inputs."""
    peer = read_peer_events(peer_cache, end, WAVE5_FACTS_KIND, dict) if peer_cache is not None else {}
    return lambda symbol: peer[symbol] if symbol in peer else fetch(symbol)


#: A wave-5 pass is refused when more than this share of the eligible names ends in ``error`` at any
#: signal (lab_README.md, 2026-12-26): a reader's fault must not freeze a STOP.
WAVE5_MAX_ERROR_SHARE = 0.01


def wave5_error_problems(report: Mapping[str, Any]) -> List[str]:
    """Why a wave-5 pass's own statuses say that its names were not read (empty: they were)."""
    out = [(row["status_error"] / row["eligible"], row) for row in report["wave3_coverage"]["by_signal"]
           if row["eligible"] and row["status_error"] > WAVE5_MAX_ERROR_SHARE * row["eligible"]]
    if not out:
        return []
    _share, worst = max(out, key=lambda x: x[0])
    return [f"{worst['status_error']} of {worst['eligible']} eligible names could not be read (status error) at the "
            f"{worst['signal_day']} signal, more than {WAVE5_MAX_ERROR_SHARE:.0%} ({len(out)} signals over the limit)"]


#: L19's volume must be as traded (l19_volume_trend.md, 2026-12-26): at least this many splits to judge it on, and
#: at least this median share of the jump each split should cause.
L19_MIN_SPLITS = 20
L19_MIN_SPLIT_JUMP = 0.5


def l19_volume_problems(check: Mapping[str, Any]) -> List[str]:
    """Why the vendor's volume cannot be taken as traded, from ``lab_volume_trend.volume_unit_check``."""
    if check["splits"] < L19_MIN_SPLITS:
        return [f"only {check['splits']} splits to check the volume's units on, fewer than {L19_MIN_SPLITS}"]
    if check["median"] is not None and not check["median"] >= L19_MIN_SPLIT_JUMP:
        return [f"volume moves by only {check['median']:.0%} of what {check['splits']} splits should cause (at least "
                f"{L19_MIN_SPLIT_JUMP:.0%} needed): it looks split-adjusted already"]
    return []


@dataclass
class Wave5Inputs:
    """What a wave-5 group reads beside the bars. ``built`` keeps the schedules of the first pass,
    so a read that first rechecks its own coverage does not score every name twice."""

    facts: Optional[Mapping[str, Any]] = None
    sector_of: Mapping[str, str] = field(default_factory=dict)
    built: Optional[Dict[str, Any]] = None


def _wave5_scorer(study: str, data: Dict[str, Any], cal: pd.DatetimeIndex, inputs: Wave5Inputs) -> lab_recipe.Scorer:
    raw, adj = data["raw_close"].reindex(cal), data["adj_close"].reindex(cal)
    if study == "l18":
        return lab_cash_profitability.CashProfitabilityScorer(inputs.facts or {})
    if study == "l19":
        return lab_volume_trend.VolumeTrendScorer(data["raw_volume"].reindex(cal), raw, adj)
    params = lab_profitable_issuance.L20Params()
    return lab_profitable_issuance.ProfitableIssuanceScorer(
        inputs.facts or {}, lab_quality.split_index(raw, adj, params.split_threshold), params,
        first_bar=lab_profitable_issuance.first_bars(raw, adj))


def run_wave5(study: str, data: Dict[str, Any], u: Dict[str, Any], inputs: Wave5Inputs, cost_model: Any, *,
              seed: int = lab_stats.DEFAULT_SEED, n_draws: int = lab_stats.DEFAULT_N_DRAWS,
              gate: Optional[Callable[..., Dict[str, Any]]] = None, coverage_only: bool = False,
              guard_start: Optional[pd.Timestamp] = None) -> Dict[str, Any]:
    """L18, L19 or L20: the recipe's treatment against ``ranked_pool``, quarterly, primary raw d_t.
    With ``coverage_only``, or when it stops, no book is simulated."""
    recipe = WAVE5_RECIPES[study]
    cal = u["calendar"]
    if inputs.built is None:
        inputs.built = lab_recipe.recipe_schedules(recipe, cal, u["universe"],
                                                   _wave5_scorer(study, data, cal, inputs), inputs.sector_of)
    cov = lab_recipe.recipe_coverage(recipe, inputs.built["log"])
    stop = cov.pop("stop")
    trt, pool = recipe.treatment, lab_recipe.POOL
    report = _wave3_report(study, u, (trt, pool), f"d_t = {trt} - {pool}, net daily return", recipe, cov, stop)
    report["wave"] = 5
    if recipe.by_sector:
        report["sectors"] = _sector_coverage(u["members"], inputs.sector_of)
    if coverage_only:
        report["coverage_only"] = True
        return report
    if stop["triggered"]:
        return _wave3_no_read(report, "the STOP rule stopped the group (" + "; ".join(stop["reasons"])
                              + "); no return computed")
    built = lab_recipe.build_recipe_books(recipe, data["adj_close"].reindex(cal), u["universe"],
                                          inputs.built["schedules"], cost_model, stop["window_start"],
                                          sleeve_cash=SLEEVE_CASH, trade_prices=data["raw_close"].reindex(cal))
    books, t0 = built["books"], built["comparison_start"]
    extra: Dict[str, Tuple[Callable[..., Any], Tuple[Any, ...]]] = {
        f"beta_alpha_{trt}_on_{label}": (lab_price_books.beta_alpha, (books[trt].returns, books[ref].returns, t0))
        for label, ref in (("equal_weight", "equal_weight"), ("random", "control"))}
    extra.update({f"{side}_alone_vs_{pool}": (_side_book_compare, (books[side], books[pool], t0, seed, n_draws))
                  for side in recipe.sides})
    return _wave3_read(report, data, u, built, cost_model, extra, seed=seed, n_draws=n_draws, gate=gate,
                       guard_start=guard_start)
# --- end wave 5


# --- L15 -------------------------------------------------------------------
def run_l15(data: Dict[str, Any], u: Dict[str, Any], events_by_symbol: Mapping[str, Any], cost_model: Any, *,
            seed: int = lab_stats.DEFAULT_SEED, n_draws: int = lab_stats.DEFAULT_N_DRAWS,
            gate: Optional[Callable[..., Dict[str, Any]]] = None, coverage_only: bool = False,
            guard_start: Optional[pd.Timestamp] = None, params: Any = None) -> Dict[str, Any]:
    """L15: ``skip_late`` (treatment) against ``always_in`` (control), weekly, primary raw d_t
    (``l15_earnings_cycle.md``). Reports are L13's usable rows without its split cutoff, dated no
    later than the last bar. The window (80% of members eligible in every year) and STOP (fewer
    than 10 years) come from this run's own coverage; the books take no fill before the window."""
    params = params or lab_earnings_cycle.L15Params()
    cal = u["calendar"]
    closes = data["adj_close"].reindex(cal)
    end = last_bar_day(data)
    rows, events = _l15_events(data, u, events_by_symbol)
    cov = lab_earnings_cycle.l15_coverage(events, closes, u["universe"], params, end=end)
    window = cov["window"]["start_date"]
    reasons = [cov["stop_reason"]] if cov["stop"] else []
    report = _wave3_report("l15", u, lab_earnings_cycle.ARMS, "d_t = skip_late - always_in, net daily return",
                           params, cov, {"triggered": bool(cov["stop"]), "reasons": reasons, "window_start": window,
                                         "years": cov["window"]["years"], "min_years": params.min_years})
    report["events"] = {"symbols_fetched": len(rows), "symbols_with_rows": int(sum(1 for r in rows.values() if r)),
                        "usable_reports": int(len(events))}
    if coverage_only:
        report["coverage_only"] = True
        return report
    if report["stop"]["triggered"]:
        return _wave3_no_read(report, "the STOP rule stopped the group (" + "; ".join(reasons)
                              + "); no return computed")
    built = lab_earnings_cycle.build_l15_books(events, closes, u["universe"], cost_model, sleeve_cash=SLEEVE_CASH,
                                               params=params, trade_prices=data["raw_close"].reindex(cal),
                                               start=pd.Timestamp(window))
    books, t0 = built["books"], built["comparison_start"]
    extra = {"left_out_vs_always_in": (_side_book_compare, (books["left_out"], books["always_in"], t0, seed, n_draws))}
    return _wave3_read(report, data, u, built, cost_model, extra, seed=seed, n_draws=n_draws, gate=gate,
                       guard_start=guard_start)
# --- end L15


# --- L16 -------------------------------------------------------------------
def run_l16(data: Dict[str, Any], u: Dict[str, Any], dividends_by_symbol: Mapping[str, Any], cost_model: Any, *,
            seed: int = lab_stats.DEFAULT_SEED, n_draws: int = lab_stats.DEFAULT_N_DRAWS,
            gate: Optional[Callable[..., Dict[str, Any]]] = None, coverage_only: bool = False,
            guard_start: Optional[pd.Timestamp] = None, params: Any = None) -> Dict[str, Any]:
    """L16: ``predicted`` (treatment) against ``all_payers`` (control), monthly, primary raw d_t
    (``l16_dividend_month.md``; the expected result is no effect). The window (median pool of at
    least 150 and median predicted of at least 25 in every year) and STOP (fewer than 10 years)
    come from this run's own coverage; every book takes its fills from the window on."""
    params = params or lab_dividend_month.L16Params()
    cal = u["calendar"]
    closes = data["adj_close"].reindex(cal)
    end = last_bar_day(data)
    rows, ex_dates = _l16_ex_dates(data, u, dividends_by_symbol)
    cov = lab_dividend_month.l16_coverage(ex_dates, closes, u["universe"], params, end=end)
    w = cov["window"]
    reasons = [] if w["run"] else [w["stop_reason"]]
    report = _wave3_report("l16", u, ("predicted", "all_payers"), "d_t = predicted - all_payers, net daily return",
                           params, cov, {"triggered": not w["run"], "reasons": reasons,
                                         "window_start": w["study_start"], "years": w["years"],
                                         "min_years": params.min_years})
    report["dividends"] = {"symbols_fetched": len(rows), "symbols_with_rows": int(sum(1 for r in rows.values() if r)),
                           "symbols_with_a_regular_ex_date": len(ex_dates),
                           "regular_ex_dates": int(sum(len(d) for d in ex_dates.values()))}
    if coverage_only:
        report["coverage_only"] = True
        return report
    if report["stop"]["triggered"]:
        return _wave3_no_read(report, "the STOP rule stopped the group (" + "; ".join(reasons)
                              + "); no return computed")
    built = lab_dividend_month.build_l16_books(ex_dates, closes, u["universe"], cost_model, sleeve_cash=SLEEVE_CASH,
                                               params=params, start=pd.Timestamp(w["study_start"]),
                                               trade_prices=data["raw_close"].reindex(cal))
    books, t0 = built["books"], built["comparison_start"]
    extra = {
        "predicted_vs_not_predicted": (_side_book_compare, (books["predicted"], books["not_predicted"], t0, seed,
                                                            n_draws)),
        "predictions_followed_by_an_ex_date": (dict, (cov["followup"],)),
    }
    return _wave3_read(report, data, u, built, cost_model, extra, seed=seed, n_draws=n_draws, gate=gate,
                       guard_start=guard_start)
# --- end L16


def _comparison_start(books: Sequence["lab_books.BookResult"], calendar: pd.DatetimeIndex,
                      floor: str) -> Optional[pd.Timestamp]:
    """The first session on or after ``floor`` on which every book has started."""
    starts = [b.start for b in books]
    if any(st is None for st in starts):
        return None
    cal = pd.DatetimeIndex(calendar)
    after = cal[cal >= pd.Timestamp(floor)]
    if not len(after):
        return None
    return max([pd.Timestamp(after[0])] + [pd.Timestamp(st) for st in starts])


def bounded_split_d_t(data: Dict[str, Any], u: Dict[str, Any],
                      events_by_symbol: Mapping[str, Optional[List[Dict[str, Any]]]], cost_model: Any,
                      t0: Optional[pd.Timestamp], *, params: lab_events.L7Params, book_params: lab_events.L7BookParams,
                      seed: int, n_draws: int, registered_flagged: Mapping[str, Any]) -> Dict[str, Any]:
    """EXPLORATORY, NOT GATING (operator decision 4(c), 2026-11-30): d_t with
    the bounded split flag (sqrt(f) < ratio < f * sqrt(f)), so a name whose
    EPS moved a lot across a split for real keeps its pre-split events. Same
    books, window and draws as the primary d_t; only the split cutoffs differ.
    It decides nothing: the registered read is the primary d_t."""
    cal = u["calendar"]
    inp = l7_event_inputs(data, u, events_by_symbol, params, bounded_split=True)
    closes = data["adj_close"].reindex(cal)
    raw = data["raw_close"].reindex(cal)
    built = lab_events.l7_schedules(inp["event_set"].usable, raw, closes, u["universe"], params=book_params,
                                    split_threshold=params.split_threshold)
    books = {arm: lab_books.simulate_book(arm, closes, built["schedules"][arm], cost_model, SLEEVE_CASH, raw)
             for arm in ("all_reporters", "top_surprise")}
    flagged = sorted(inp["cutoffs"])
    out: Dict[str, Any] = {
        "exploratory": True, "gating": False,
        "rule": "split flagged only when sqrt(f) < EPS ratio < f*sqrt(f) (decision 4(c), 2026-11-30)",
        "split_flagged": flagged,
        "unflagged_vs_registered": sorted(set(registered_flagged) - set(flagged)),
        "comparison_start": str(t0.date()) if t0 is not None else None,
    }
    if t0 is None:
        out["d_t"] = {"reason": "unavailable: the registered read has no comparison start"}
        return out
    out.update(compare(books["top_surprise"].returns, books["all_reporters"].returns, t0, seed, n_draws))
    return out


def run_l7(data: Dict[str, Any], u: Dict[str, Any],
           events_by_symbol: Mapping[str, Optional[List[Dict[str, Any]]]], cost_model: Any, *,
           seed: int = lab_stats.DEFAULT_SEED, n_draws: int = lab_stats.DEFAULT_N_DRAWS,
           gate: Optional[Callable[..., Dict[str, Any]]] = None,
           guard_start: Optional[pd.Timestamp] = None,
           params: lab_events.L7Params = lab_events.L7Params(),
           book_params: lab_events.L7BookParams = lab_events.L7BookParams()) -> Dict[str, Any]:
    """L7's books and read (``docs/experiments/l7_earnings_drift.md``):
    top_surprise against all_reporters, net daily, from the registered
    2005-01-01 start. The shared random and equal-weight controls are built
    for the exploratory comparisons (never gated here: the random control's
    gate is read from the monthly reads L1, L5 and L6 only, and the
    equal-weight arm's from L5, L6 and L8)."""
    cal = u["calendar"]
    inp = l7_event_inputs(data, u, events_by_symbol, params)
    es = inp["event_set"]
    usable = es.usable
    closes = data["adj_close"].reindex(cal)
    raw = data["raw_close"].reindex(cal)
    built = lab_events.l7_schedules(usable, raw, closes, u["universe"], params=book_params,
                                    split_threshold=params.split_threshold)
    sch = built["schedules"]
    books: Dict[str, lab_books.BookResult] = {
        arm: lab_books.simulate_book(arm, closes, sch[arm], cost_model, SLEEVE_CASH, raw)
        for arm in ("all_reporters", "top_surprise")}
    books["control"] = lab_books.simulate_book("control", closes, lab_price_books.random_schedule(cal, u["universe"]),
                                               cost_model, SLEEVE_CASH, raw)
    books["equal_weight"] = lab_books.simulate_book(
        "equal_weight", closes, lab_price_books.equal_weight_schedule(cal, u["universe"]), cost_model,
        SLEEVE_CASH, raw)
    t0 = _comparison_start([books["top_surprise"], books["all_reporters"]], cal, book_params.study_start)
    sub0 = max(pd.Timestamp(SUBPERIOD_START), t0) if t0 is not None else None
    table = lab_events.coverage_by_year(usable, u["universe"], end=inp["as_of"])
    window = lab_events.window_start(table, end=inp["as_of"], params=params)
    ev = built["events"]
    report: Dict[str, Any] = {
        "study": STUDY_FILES["l7"],
        "labels": {"treatment": "top_surprise", "control": "all_reporters"},
        "control_sleeve_id": "lab/l7_earnings_drift/all_reporters",
        "primary": "d_t = top_surprise - all_reporters, net daily return",
        "comparison_start": str(t0.date()) if t0 is not None else None,
        "registered_start": book_params.study_start,
        "window_recomputed": window,
        "window_matches_registered": window.get("start_date") == book_params.study_start,
        "params": asdict(params),
        "book_params": asdict(book_params),
        "universe": _universe_block(u),
        "events": {
            "rows": int(len(es.rows)),
            "usable": int(len(usable)),
            "split_flagged": sorted(inp["cutoffs"]),
            "by_status": {st: int((ev["status"] == st).sum()) if len(ev) else 0
                          for st in lab_events.EVENT_STATUSES},
            "top_surprise": int(ev["top_surprise"].sum()) if len(ev) and "top_surprise" in ev else 0,
            "holding_intervals": built["intervals"],
        },
        "events_by_year": built["events_by_year"],
        "drops_by_year": es.drops_by_year(),
    }
    if t0 is None:
        report["primary_read"] = {"d_t": {"reason": "unavailable: an arm never held a name"}, "years": None,
                                  "rho": None, "detectable_sharpe_gain": None, "sharpe_treatment": None,
                                  "sharpe_control": None, "max_drawdown_treatment": None,
                                  "max_drawdown_control": None}
        report["subperiod_2015"] = {"d_t": {}}
        return report
    report.update({
        "primary_read": compare(books["top_surprise"].returns, books["all_reporters"].returns, t0, seed, n_draws),
        "subperiod_2015": compare(books["top_surprise"].returns, books["all_reporters"].returns, sub0, seed, n_draws),
        "exploratory": {
            "gross_d_t": compare(books["top_surprise"].gross_returns, books["all_reporters"].gross_returns, t0,
                                 seed, n_draws),
            "top_surprise_vs_control": compare(books["top_surprise"].returns, books["control"].returns, t0,
                                               seed, n_draws),
            "all_reporters_vs_control": compare(books["all_reporters"].returns, books["control"].returns, t0,
                                                seed, n_draws),
            "top_surprise_vs_equal_weight": compare(books["top_surprise"].returns,
                                                    books["equal_weight"].returns, t0, seed, n_draws),
            "all_reporters_vs_equal_weight": compare(books["all_reporters"].returns,
                                                     books["equal_weight"].returns, t0, seed, n_draws),
            "d_t_bounded_split_flag": bounded_split_d_t(data, u, events_by_symbol, cost_model, t0, params=params,
                                                        book_params=book_params, seed=seed, n_draws=n_draws,
                                                        registered_flagged=inp["cutoffs"]),
            "revenue_surprise_version": "not computed: exploratory, not built in lab plan PR 4",
            "surprise_scaled_by_8_quarter_sd": "not computed: exploratory, not built in lab plan PR 4",
        },
        "arms": {k: b.summary(t0) for k, b in books.items()},
        "guard_inputs": {"e_t_vs_equal_weight": equal_weight_guard_input(
            books["top_surprise"], books["equal_weight"], t0, guard_start, seed=seed, n_draws=n_draws)},
    })
    if gate is not None:
        report["gate"] = {arm: gate(books[arm], t0) for arm in ("top_surprise", "all_reporters")}
    return report


def run_l8(data: Dict[str, Any], u: Dict[str, Any], ew_universe: Dict[str, Any], facts: Dict[str, Any],
           sector_of: Dict[str, str], cost_model: Any, *,
           seed: int = lab_stats.DEFAULT_SEED, n_draws: int = lab_stats.DEFAULT_N_DRAWS,
           gate: Optional[Callable[..., Dict[str, Any]]] = None,
           peer_groups_fn: Optional[Callable[..., Any]] = None,
           guard_start: Optional[pd.Timestamp] = None,
           params: lab_value.L8Params = lab_value.L8Params()) -> Dict[str, Any]:
    """L8's books and read (``docs/experiments/l8_value.md``): cheap (quarterly,
    sector-neutral E/P band, with the share-class screen) against the shared
    monthly ``lab/control/equal_weight``. Both arms are gated (rule 4: the
    group trades only if both pass); the random control is exploratory."""
    cal = u["calendar"]
    closes = data["adj_close"].reindex(cal)
    raw = data["raw_close"].reindex(cal)
    built = lab_value.build_l8_books(raw, closes, u["universe"], facts, sector_of, cost_model,
                                     sleeve_cash=SLEEVE_CASH, params=params, peer_groups_fn=peer_groups_fn)
    books: Dict[str, lab_books.BookResult] = dict(built["books"])
    books["equal_weight"] = equal_weight_book(data, ew_universe, cost_model)
    ecal = ew_universe["calendar"]
    books["control"] = lab_books.simulate_book(
        "control", data["adj_close"].reindex(ecal), lab_price_books.random_schedule(ecal, ew_universe["universe"]),
        cost_model, SLEEVE_CASH, data["raw_close"].reindex(ecal))
    t0 = built["comparison_start"]
    sub0 = max(pd.Timestamp(SUBPERIOD_START), t0) if t0 is not None else None
    rows = lab_value.l8_coverage(raw, closes, u["universe"], facts, sector_of, params=params,
                                 peer_groups_fn=peer_groups_fn)
    report: Dict[str, Any] = {
        **_share_check_block(rows),
        "study": STUDY_FILES["l8"],
        "labels": {"treatment": "cheap", "control": "equal_weight"},
        "control_sleeve_id": lab_price_books.EQUAL_WEIGHT_SLEEVE_ID,
        "primary": "d_t = cheap - equal_weight, net daily return",
        "comparison_start": str(t0.date()) if t0 is not None else None,
        "params": asdict(params),
        "universe": _universe_block(u),
        "equal_weight_universe": _universe_block(ew_universe),
        "value_coverage": lab_value.coverage_by_year(rows),
        "value_by_sector": lab_value.coverage_by_sector(rows),
        "share_mismatch_names": sorted({n for r in rows for n in r.get("share_mismatch_names", ())}),
        "share_class_screen": f"same-filing average share count, factor {params.share_band:g} "
                              "(l8_value.md, 2026-12-22)",
        "selection_log": built["log"],
        "sectors": _sector_coverage(u["members"], sector_of),
    }
    if t0 is None or books["equal_weight"].start is None or books["equal_weight"].start > t0:
        report["primary_read"] = {"d_t": {"reason": "unavailable: cheap never held a name from 2010, or the "
                                                    "equal-weight arm was not invested by then"},
                                  "years": None, "rho": None, "detectable_sharpe_gain": None,
                                  "sharpe_treatment": None, "sharpe_control": None,
                                  "max_drawdown_treatment": None, "max_drawdown_control": None}
        report["subperiod_2015"] = {"d_t": {}}
        return report
    report.update({
        "primary_read": compare(books["cheap"].returns, books["equal_weight"].returns, t0, seed, n_draws),
        "subperiod_2015": compare(books["cheap"].returns, books["equal_weight"].returns, sub0, seed, n_draws),
        "exploratory": {
            "gross_d_t": compare(books["cheap"].gross_returns, books["equal_weight"].gross_returns, t0, seed,
                                 n_draws),
            "cheap_vs_control": compare(books["cheap"].returns, books["control"].returns, t0, seed, n_draws),
            "fcf_yield_version": "not computed: exploratory, needs capex facts not in the cache",
            "book_to_market": "not computed: exploratory, not built in lab plan PR 4",
            "overlap_with_l3_quality": "not computed: needs L3's books, which this run does not build",
        },
        "arms": {k: b.summary(t0) for k, b in books.items()},
        "guard_inputs": {"e_t_vs_equal_weight": equal_weight_guard_input(
            books["cheap"], books["equal_weight"], t0, guard_start, seed=seed, n_draws=n_draws)},
    })
    if gate is not None:
        report["gate"] = {arm: gate(books[arm], t0) for arm in ("cheap", "equal_weight")}
    return report


def l10_universe(data: Dict[str, Any], exclusions: Iterable[str], exclusions_sha: Optional[str],
                 rule: UniverseRule = UniverseRule(),
                 params: lab_insider.L10Params = lab_insider.L10Params()) -> Dict[str, Any]:
    """L10's calendar, rebalance days (first session on or after each calendar
    quarter end plus 45 days) and the lab universe rebuilt on those days (lab
    rule 1: top 500 by 60-session dollar volume). Dollar volume is not a return."""
    calendar = lab_calendar(data)
    first_ok = calendar[min(len(calendar) - 1, rule.window)]
    signals = lab_insider.rebalance_days(calendar, min_lag_days=params.min_lag_days, start=first_ok)
    universe, diag = lab_books.pit_universe(
        data["raw_close"], data["raw_volume"], calendar, signals,
        rule=rule, exclusions=exclusions, exclusions_sha256=exclusions_sha,
    )
    members = sorted({m for v in universe.values() for m in v})
    return {"calendar": calendar, "signals": signals, "universe": universe, "diagnostics": diag,
            "members": members, "rule": rule, "exclusions_sha256": exclusions_sha}


def run_l10_coverage(export: pd.DataFrame, u: Dict[str, Any], *, export_sha256: Optional[str] = None,
                     sha256_verified: bool = False, export_path: Optional[str] = None,
                     params: lab_insider.L10Params = lab_insider.L10Params()) -> Dict[str, Any]:
    """L10's coverage pass over a frozen insider-count export: junk-filter
    drops, coverage and flags by year, the fetch-date distribution, whether FMP
    omits no-transaction quarters, and the STOP rule. No book, no return, no
    momentum, and no database is opened."""
    cal = u["calendar"]
    as_of = pd.Timestamp(cal[-1])
    reasons = lab_insider.classify_rows(export, as_of, params)
    rows = lab_insider.coverage_by_rebalance(export, u["universe"], params)
    by_year = lab_insider.coverage_by_year(rows)
    return {
        "study": STUDY_FILES["l10"],
        "coverage_only": True,
        "labels": {"treatment": "net_buying", "control": "matched"},
        "insider_coverage": by_year,
        "insider_by_rebalance": rows,
        "drops_by_year": lab_insider.drops_by_year(export, reasons),
        "drops_total": {why: int((reasons == why).sum()) for why in lab_insider.DROP_REASONS},
        "kept_rows": int((reasons == "").sum()),
        "duplicate_kept_rows": lab_insider.duplicate_count(export, as_of, params),
        "fetch_distribution": lab_insider.fetch_distribution(export, reasons),
        "omission": lab_insider.omission_check(export, as_of, params),
        "stop": lab_insider.stop_rule(rows, by_year),
        "insider_export": {"path": export_path, "sha256": export_sha256, "sha256_verified": bool(sha256_verified),
                           "drop_as_of": as_of.strftime("%Y-%m-%d"),
                           **lab_insider.export_summary(export)},
        "params": asdict(params),
        "universe": _universe_block(u),
    }


def insider_coverage_lines(report: Dict[str, Any]) -> List[str]:
    """L10's coverage tables and the STOP verdict. No returns."""
    e = report["insider_export"]
    lines = [f"Study {report['study']}: insider-count coverage (no returns computed)",
             f"Export: {e['rows']} rows, {e['symbols']} symbols, {e['sentinel_rows']} sentinel rows; "
             f"SHA-256 {e['sha256']} ({'matched the expected hash' if e['sha256_verified'] else 'NOT checked against an expected hash'})",
             "By year (share of names: any real row, measured; share of measured symbol-quarters: purchase, "
             "net buying, abnormal selling; flagged names per rebalance: net-buying mean/median, selling mean/median)",
             "year  rebal  any-row  measured  purchase  net-buy  ab-sell  nb mean/med  sell mean/med"]
    for r in report["insider_coverage"]:
        lines.append(
            f"{r['year']}  {r['rebalances']:>5}  {_fmt(r['with_real_row'], pct=True):>7}  "
            f"{_fmt(r['measured_share'], pct=True):>8}  {_fmt(r['purchase'], pct=True):>8}  "
            f"{_fmt(r['net_buying'], pct=True):>7}  {_fmt(r['abnormal_selling'], pct=True):>7}  "
            f"{r['net_buying_per_rebalance_mean']:>6.1f}/{r['net_buying_per_rebalance_median']:<5.1f}  "
            f"{r['abnormal_selling_per_rebalance_mean']:>6.1f}/{r['abnormal_selling_per_rebalance_median']:<5.1f}")
    heads = ("rows", "kept") + lab_insider.DROP_REASONS
    lines.append("Junk-filter drops by row year (each row under the first rule it fails; rule 4 judged at the "
                 f"last bar, {e['drop_as_of']}): year  " + "  ".join(heads))
    for r in report["drops_by_year"]:
        lines.append(f"{r['year']}  " + "  ".join(str(r[h]) for h in heads))
    t = report["drops_total"]
    lines.append("Drops in total: " + ", ".join(f"{k} {v}" for k, v in t.items())
                 + f"; kept {report['kept_rows']} (repeated symbol-quarters among them: {report['duplicate_kept_rows']})")
    lines.append("Fetch dates (fetched_at by month): month  rows  kept")
    for r in report["fetch_distribution"]:
        lines.append(f"{r['month']}  {r['rows']}  {r['kept']}")
    o = report["omission"]
    lines.append(f"Quarters inside each symbol's own span ({o['symbols']} symbols): {o['in_span']} in span, "
                 f"{o['present']} with a row, {o['missing']} with none ({_fmt(o['missing_share'], pct=True)}); "
                 f"{o['present_zero']} rows state zero purchases and zero sales "
                 f"({_fmt(o['present_zero_share'], pct=True)} of rows); {o['present_nan_counts']} rows have a NULL count")
    lines.append("FMP omits quarters with no transactions: "
                 + ("cannot tell (no symbol has a row)" if not o["symbols"] else
                    "yes, the missing quarters are not stored as zero rows" if o["missing"] and not o["present_zero"] else
                    "partly: zero-count rows exist and so do missing quarters" if o["missing"] else
                    "no missing quarters inside any span"))
    s = report["stop"]
    lines.append(f"Usable years (every rebalance has a measured name): {s['usable_years']} "
                 f"({', '.join(str(y) for y in s['usable_year_list'])}); registered minimum {s['min_usable_years']}")
    lines.append(f"Median flagged names per quarter over {s['rebalances']} rebalances: net buying "
                 f"{_fmt(s['net_buying_median_per_quarter'], digits=1)} "
                 f"({'below' if s['entry_flag_median_below_25'] else 'at or above'} {s['min_flagged_median']}), "
                 f"abnormal selling {_fmt(s['abnormal_selling_median_per_quarter'], digits=1)} "
                 f"({'below' if s['exit_flag_median_below_25'] else 'at or above'} {s['min_flagged_median']}, "
                 "informational: the registered 25 is the entry tilt's)")
    lines.append(f"Flag rates (share of measured symbol-quarters): net buying {_fmt(s['net_buying_rate'], pct=True)}, "
                 f"abnormal selling {_fmt(s['abnormal_selling_rate'], pct=True)} "
                 f"(exit flag kill rule: outside 1% to 25%: {'yes' if s['exit_flag_rate_outside_1_to_25_percent'] else 'no'})")
    lines.append("STOP: " + ("YES, " + "; ".join(s["reasons"]) if s["stop"] else
                             "no (8 or more usable years and a net-buying median of 25 or more)"))
    u = report["universe"]
    lines.append(f"Universe: {u['rebalances']} rebalances, {u['short_rebalances']} short of {u['rule']['size']} (smallest {u['min_size']})")
    lines.extend(_data_lines(report))
    return lines


def events_coverage_lines(report: Dict[str, Any]) -> List[str]:
    """L7's coverage table, window, drops and split check. No returns."""
    lines = [f"Study {report['study']}: usable-event coverage by year (no returns computed)",
             "year   names  with event  coverage  events"]
    for r in report["events_coverage"]:
        lines.append(f"{r['year']}  {r['names']:>6}  {r['with_event']:>10}  "
                     f"{_fmt(r['coverage'], pct=True):>8}  {r['events']:>6}")
    w = report["window"]
    if w.get("start_date"):
        lines.append(f"Backtest start (80% rule, not before 2005): {w['start_date']}, "
                     f"{_fmt(w['years'], digits=1)} years; paper trading: {'yes' if w['paper'] else 'no'}"
                     + (f" ({w['reason']})" if w.get("reason") else ""))
    else:
        lines.append(f"Backtest start: none ({w.get('reason')}); paper trading: no")
    heads = ("rows", "usable") + lab_events.DROP_REASONS
    lines.append("Rows by event year: year  " + "  ".join(heads))
    for r in report["drops_by_year"]:
        lines.append(f"{r['year'] if r['year'] is not None else 'none'}  " + "  ".join(str(r[h]) for h in heads))
    checks = report["split_check"]
    undetermined = sum(1 for c in checks if c["status"] == "undetermined")
    lines.append(f"Split check: {len(checks)} splits on {len({c['symbol'] for c in checks})} names; "
                 f"{len(report['split_flagged'])} names flagged (events before the split dropped); "
                 f"{undetermined} undetermined")
    for c in checks:
        if c["flagged"] or c["status"] == "undetermined":
            lines.append(f"  {c['symbol']} {c['split_day']} factor {_fmt(c['factor'], digits=3)}: "
                         f"{c['status']} (ratio {_fmt(c['ratio'], digits=3)})")
    e = report["events"]
    lines.append(f"Events: {e['symbols_fetched']} of {e['symbols_requested']} names fetched "
                 f"({e['fetch_failed']} failed, retried next run), {e['usable']} usable of {e['rows']} rows; "
                 f"first usable event earliest {e['first_usable_event_min']}, median {e['first_usable_event_median']}")
    u = report["universe"]
    lines.append(f"Universe: {u['rebalances']} rebalances, {u['short_rebalances']} short of {u['rule']['size']} (smallest {u['min_size']})")
    lines.extend(_data_lines(report))
    return lines


def announcement_coverage_lines(report: Dict[str, Any]) -> List[str]:
    """L13's coverage table, window, drops, split check and cash days. Counts
    only: no return, EAR, rank or threshold."""
    lines = [f"Study {report['study']}: usable-event coverage by year (no returns computed; "
             "no EAR printed)",
             "year   names  with event  coverage  events"]
    for r in report["announcement_coverage"]:
        lines.append(f"{r['year']}  {r['names']:>6}  {r['with_event']:>10}  "
                     f"{_fmt(r['coverage'], pct=True):>8}  {r['events']:>6}")
    w = report["window"]
    own = w["own"]
    lines.append(f"L13's own 80% start: {own.get('start_date') or 'none'}"
                 + (f" ({own['reason']})" if own.get("reason") and not own.get("start_date") else ""))
    lines.append(f"Study start: {w['study_start'] or 'none'} ({w['start_source']}; L7's registered start "
                 f"{w['l7_registered_start']}), {_fmt(w['years'], digits=1)} years to the last bar")
    heads = ("rows", "usable") + lab_announcement.L13_DROP_REASONS
    lines.append("Rows by event year: year  " + "  ".join(heads))
    for r in report["drops_by_year"]:
        lines.append(f"{r['year'] if r['year'] is not None else 'none'}  " + "  ".join(str(r[h]) for h in heads))
    lines.append("Usable L13 events L7's estimate rules would drop: year  usable  null_estimate  filled_estimate")
    for r in report["estimate_rows_kept"]:
        lines.append(f"{r['year']}  {r['usable']}  {r['null_estimate']}  {r['filled_estimate']}")
    checks = report["split_check"]
    undetermined = sum(1 for c in checks if c["status"] == "undetermined")
    lines.append(f"Split check: {len(checks)} splits on {len({c['symbol'] for c in checks})} names; "
                 f"{len(report['split_flagged'])} names flagged (events before the split dropped); "
                 f"{undetermined} undetermined")
    for c in checks:
        if c["flagged"] or c["status"] == "undetermined":
            lines.append(f"  {c['symbol']} {c['split_day']} factor {_fmt(c['factor'], digits=3)}: "
                         f"{c['status']} (ratio {_fmt(c['ratio'], digits=3)})")
    st = report["by_status"]
    lines.append("Events by status: " + ", ".join(f"{k} {v}" for k, v in st.items()))
    lines.append("Events by year: year  events  " + "  ".join(lab_announcement.EAR_STATUSES) + "  top_ear")
    for r in report["events_by_year"]:
        lines.append(f"{r['year']}  {r['events']}  " + "  ".join(str(r[s]) for s in lab_announcement.EAR_STATUSES)
                     + f"  {r['top_ear']}")
    ae = report["arm_events"]
    cd = report["cash_days"]
    lines.append(f"Arm events: all_reporters_ear {ae['all_reporters_ear']}, top_ear {ae['top_ear']}; "
                 f"comparison start {report['comparison_start'] or 'none'}, {cd['sessions']} sessions")
    for arm in lab_announcement.ARMS[::-1]:
        a = cd["arms"].get(arm) or {}
        lines.append(f"Cash days {arm}: {a.get('cash_days')} of {cd['sessions']} "
                     f"({a.get('holding_intervals', 0)} holding intervals); by year: "
                     + ", ".join(f"{r['year']} {r['cash_days']}/{r['sessions']}" for r in a.get("by_year", [])))
    e = report["events"]
    lines.append(f"Events: {e['symbols_fetched']} of {e['symbols_requested']} names fetched "
                 f"({e['fetch_failed']} failed, retried next run), {e['usable']} usable of {e['rows']} rows; "
                 f"first usable event earliest {e['first_usable_event_min']}, median {e['first_usable_event_median']}")
    u = report["universe"]
    lines.append(f"Universe: {u['rebalances']} rebalances, {u['short_rebalances']} short of {u['rule']['size']} (smallest {u['min_size']})")
    lines.extend(_data_lines(report))
    return lines


def _share_check_lines(report: Mapping[str, Any]) -> List[str]:
    """L8's share check by year (empty for a report without it)."""
    rows = report.get("share_check_by_year") or []
    if not rows:
        return []
    out = ["Share-class screen by year (l8_value.md 2026-12-22):",
           "year  checked  mismatch  mismatch%  no_average  no_avg%  excused"]
    for r in rows:
        out.append(f"{r['year']}  {r['checked']:>7}  {r['share_mismatch']:>8}  "
                   f"{_fmt(r['mismatch_rate'], pct=True):>9}  {r['no_share_check']:>10}  "
                   f"{_fmt(r['no_check_rate'], pct=True):>7}  {r['share_excused']:>7}")
    return out


def value_coverage_lines(report: Dict[str, Any]) -> List[str]:
    """L8's E/P coverage by year and by sector. No returns."""
    heads = {"ranked": "ranked", "with_sector": "sector", "negative_ep": "neg E/P", "error": "error",
             "no_facts": "no facts", "multi_class": "multi-cls", "ifrs_no_dei_shares": "IFRS no dei",
             "no_net_income": "no NI", "stale_net_income": "stale NI", "no_shares": "no shares",
             "stale_shares": "stale sh", "no_split_data": "no split", "no_price": "no price",
             "no_share_check": "no average", "share_mismatch": "sh mismatch", "ok": "has E/P"}
    cols = ("ranked", "with_sector", "negative_ep") + lab_value.STATUSES
    lines = [f"Study {report['study']}: E/P coverage by year (no returns computed; share of members)",
             "year  " + "  ".join(f"{heads.get(c, c):>11}" for c in cols)]
    for r in report["value_coverage"]:
        lines.append(f"{r['year']}  " + "  ".join(f"{_fmt(r[c], pct=True):>11}" for c in cols))
    lines.append("By sector (all rebalances pooled): sector, member-rebalances, ranked, multi-class, IFRS without dei")
    for r in report["value_by_sector"]:
        lines.append(f"  {r['sector']}: {r['member_rebalances']}, {_fmt(r['ranked'], pct=True)}, "
                     f"{r['multi_class']}, {r['ifrs_no_dei_shares']}")
    lines.append(f"Not ranked in this PR: {len(report['multi_class_names'])} multi-class filers, "
                 f"{len(report['ifrs_no_dei_names'])} IFRS filers without a dei share count, "
                 f"{len(report.get('share_mismatch_names') or [])} names whose share count disagreed with the "
                 f"filing's average (share-class screen: {report.get('share_class_screen', 'not applied')})")
    lines.extend(_share_check_lines(report))
    pit = report.get("pit_check")
    if pit:
        lines.append(f"Point-in-time check verdict: {pit.get('verdict')}"
                     + (f" ({'; '.join(pit.get('reasons') or [])})" if pit.get("reasons") else ""))
    s = report["sectors"]
    lines.append(f"Names ever in the universe: {s['names']}, with a sector label: {s['with_sector']}")
    u = report["universe"]
    lines.append(f"Universe: {u['rebalances']} rebalances, {u['short_rebalances']} short of {u['rule']['size']} (smallest {u['min_size']})")
    lines.extend(_data_lines(report))
    return lines


def issuance_coverage_lines(report: Dict[str, Any]) -> List[str]:
    """L11's net-issuance coverage by year and by sector, the usable years and
    the STOP verdict. No returns."""
    heads = {"measured": "measured", "ranked": "ranked", "with_sector": "sector", "error": "error",
             "fetch_failed": "fetch fail", "no_facts": "no facts", "multi_class": "multi-cls", "no_shares": "no shares",
             "stale_shares": "stale sh", "no_prior_shares": "no prior", "no_split_data": "no split",
             "outlier": "outlier"}
    cols = ("measured", "ranked", "with_sector") + tuple(c for c in lab_issuance.STATUSES if c != "ok")
    lines = [f"Study {report['study']}: net-issuance coverage by year (no returns computed; share of members)",
             "year  " + "  ".join(f"{heads.get(c, c):>9}" for c in cols) + "  lowest  usable  median"]
    for r in report["issuance_coverage"]:
        lines.append(f"{r['year']}  " + "  ".join(f"{_fmt(r[c], pct=True):>9}" for c in cols)
                     + f"  {_fmt(r['min_measured_share'], pct=True):>6}  {'yes' if r['usable'] else 'no':>6}"
                     + f"  {_fmt(r['issuance_median'], digits=3):>6}")
    lines.append("(lowest = the year's lowest measured share at any signal, the number the usable-year rule reads; "
                 "median = median ln(S_new / S_old adjusted) of measured names, a plumbing check)")
    lines.append("By sector (all rebalances pooled): sector, member-rebalances, ranked, outliers")
    for r in report["issuance_by_sector"]:
        lines.append(f"  {r['sector']}: {r['member_rebalances']}, {_fmt(r['ranked'], pct=True)}, {r['outlier']}")
    stop = report["stop_rule"]
    lines.append(f"Usable years ({stop['n_usable_years']}): "
                 + (", ".join(str(y) for y in stop["usable_years"]) or "none"))
    mr = stop["median_ranked_in_usable_quarters"]
    lines.append(f"Names ranked in the median usable quarter: {_fmt(mr, digits=0) if mr is not None else 'unavailable'}")
    lines.append(f"STOP rule (fewer than {stop['thresholds']['min_usable_years']} usable years, or fewer than "
                 f"{stop['thresholds']['min_ranked_median']} ranked in the median quarter): "
                 + ("STOP (" + "; ".join(stop["reasons"]) + ")" if stop["stop"] else "not triggered"))
    if stop.get("provisional"):
        lines.append(f"PROVISIONAL: {stop['fetch_failed_member_quarters']} member-quarters had a failed EDGAR "
                     "fetch (counted as unmeasured); re-run the pass with none before reading the verdict")
    lines.append(f"Names dropped as outliers at some signal: {len(report['outlier_names'])}; "
                 f"multi-class filers left unmeasured: {len(report['multi_class_names'])}")
    s = report["sectors"]
    lines.append(f"Names ever in the universe: {s['names']}, with a sector label: {s['with_sector']}")
    u = report["universe"]
    lines.append(f"Universe: {u['rebalances']} rebalances, {u['short_rebalances']} short of {u['rule']['size']} (smallest {u['min_size']})")
    lines.extend(_data_lines(report))
    return lines


# ---------------------------------------------------------------------------
# L9: the random-strategy lottery (validation/lab_lottery.py)
# ---------------------------------------------------------------------------

def lottery_group_windows(output_dir: Path) -> List[Dict[str, Any]]:
    """The comparison window of every real group (L1 to L8) whose backtest
    read is frozen under ``output_dir/lab_studies``. Only the window's dates
    are read, never a result. A file that cannot be read is listed with the
    reason, never skipped silently."""
    out: List[Dict[str, Any]] = []
    for name in LOTTERY_GROUP_FILES:
        path = Path(output_dir) / "lab_studies" / f"{name}_backtest.json"
        if not path.exists():
            continue
        try:
            rep = json.loads(path.read_text(encoding="utf-8"))
            start = rep.get("comparison_start")
            end = ((rep.get("primary_read") or {}).get("d_t") or {}).get("end")
            if not start:
                raise ValueError("no comparison_start")
            out.append({"group": name, "start": str(start), "end": str(end) if end else None})
        except Exception as exc:  # noqa: BLE001 -- one bad file never stops the run
            out.append({"group": name, "start": None, "end": None, "error": str(exc)})
    return out


def run_lottery_study(data: Dict[str, Any], u: Dict[str, Any], cost_model: Any, *,
                      gate: Optional[Callable[..., Dict[str, Any]]] = None, coverage_only: bool = False,
                      group_windows: Sequence[Dict[str, Any]] = (),
                      only_group_windows: bool = False) -> Dict[str, Any]:
    """L9's 20 registered strategies against ``lab/control/equal_weight``.

    With ``coverage_only`` the report holds each strategy's membership counts
    and name turnover, and no returns. Otherwise: each strategy's summary over
    the full window (from the session after the latest first fill among the 20
    and the control),
    and the null distribution, with every strategy gated on that window's own
    days, over the full window, 2015 on, and each frozen real group's own
    window. Never a verdict: L9 is a benchmark.
    """
    cal = u["calendar"]
    bars = lab_lottery.LotteryBars(
        adj_close=data["adj_close"].reindex(cal),
        raw_close=data["raw_close"].reindex(index=cal, columns=data["adj_close"].columns),
        volume=data["raw_volume"].reindex(index=cal, columns=data["adj_close"].columns),
    )
    strategies = lab_lottery.draw_strategies()
    report: Dict[str, Any] = {
        "study": STUDY_FILES["l9"],
        "benchmark_only": "L9 is never adopted; no strategy is a sleeve or a paper arm",
        "seed": lab_lottery.SEED,
        "strategies": [s.as_dict() for s in strategies],
        "control_sleeve_id": lab_price_books.EQUAL_WEIGHT_SLEEVE_ID,
        "primary": "e_t = strategy - equal_weight, net daily return; reported: the 90th percentile "
                   "of the 20 annualized mean e_t values per window",
        "universe": _universe_block(u),
    }
    if coverage_only:
        sch = lab_lottery.lottery_schedules(bars, u["universe"], strategies)
        membership = lab_lottery.membership_summary(sch["schedules"], sch["log"])
        ew_sch = lab_price_books.equal_weight_schedule(cal, u["universe"])
        membership["equal_weight"] = lab_price_books.name_turnover(ew_sch)
        report["membership"] = membership
        report["common_start"] = lottery_common_start(
            cal, [lab_price_books.from_first_holding(sch["schedules"][s.id]) for s in strategies] + [ew_sch])
        report["coverage_only"] = True
        return report
    built = lab_lottery.build_lottery_books(bars, u["universe"], cost_model, strategies=strategies,
                                            sleeve_cash=SLEEVE_CASH, trade_prices=bars.raw_close)
    books: Dict[str, lab_books.BookResult] = built["books"]
    control = books["equal_weight"]
    rbooks = {s.id: books[s.id] for s in strategies}
    t0 = built["common_start"]

    def window(label: str, start: Optional[pd.Timestamp], end: Optional[pd.Timestamp] = None) -> Dict[str, Any]:
        verdicts = None
        if gate is not None:
            # Each window is gated on its own days (the study's "same
            # statistics"), under its own report name.
            verdicts = {}
            for sid, b in rbooks.items():
                wb = b if label == "full" else replace(
                    b, name=f"{sid}_{label}", returns=b.returns.loc[:end] if end is not None else b.returns)
                verdicts[sid] = gate(wb, start)
        dist = lab_lottery.lottery_distribution(rbooks, control, start, end, gate=verdicts)
        if verdicts is not None:
            dist["gate_verdicts"] = verdicts
        return dist

    windows: Dict[str, Any] = {}
    if not only_group_windows:  # --lottery-window-for needs only the group's own window
        windows["full"] = window("full", t0)
        sub0 = max(pd.Timestamp(SUBPERIOD_START), t0) if t0 is not None else pd.Timestamp(SUBPERIOD_START)
        windows["2015+"] = window("from2015", sub0)
    skipped: List[Dict[str, Any]] = []
    for w in group_windows:
        if not w.get("start"):
            skipped.append(w)
            continue
        start = pd.Timestamp(w["start"])
        if t0 is not None:
            start = max(start, t0)
        windows[w["group"]] = window(w["group"], start, pd.Timestamp(w["end"]) if w.get("end") else None)
    report.update({
        "comparison_start": str(t0.date()) if t0 is not None else None,
        "first_fills": {k: (str(v.date()) if v is not None else None) for k, v in built["starts"].items()},
        "arms": {k: b.summary(t0) for k, b in books.items()},
        "windows": windows,
        "group_windows_skipped": skipped,
    })
    if gate is not None and "full" in windows:
        report["lottery_gate"] = windows["full"]["gate_verdicts"]
    return report


def lottery_common_start(calendar: pd.DatetimeIndex, schedules: Sequence[Mapping[Any, Any]]) -> Optional[str]:
    """L9's common start from its schedules alone (no return computed): the
    session after the latest first fill. ``simulate_book`` starts a book on
    its first scheduled fill day, so this is the ``common_start`` the read's
    books give (``lab_lottery.build_lottery_books``; a test pins the match)."""
    cal = pd.DatetimeIndex(calendar)
    firsts = []
    for sch in schedules:
        days = sorted(pd.Timestamp(d) for d in sch if pd.Timestamp(d) in cal)
        if not days:
            return None
        firsts.append(days[0])
    later = cal[cal > max(firsts)]
    return str(later[0].date()) if len(later) else None


def lottery_lines(report: Dict[str, Any]) -> List[str]:
    """L9's terminal read: membership only with ``--coverage-only``, else the
    distribution per window. Never an adopt or drop verdict."""
    lines = [f"Study {report['study']}: the luck benchmark (never adopted, never a sleeve)"]
    if report.get("coverage_only"):
        lines[0] = f"Study {report['study']}: membership and turnover (no returns computed)"
        for s in report["strategies"]:
            m = report["membership"][s["id"]]
            lines.append(
                f"{s['id']} {s['factor']} L={s['lookback']} {s['direction']} H={s['hold']} N={s['top_n']}: "
                f"{m['fills']} fills from {m['first_signal_day'] or 'unavailable'}, "
                f"{_fmt(m['mean_names_held'], digits=1)} names held on average, "
                f"{_fmt(m['mean_name_turnover_per_fill'], pct=True)} replaced per fill")
        ew = report["membership"]["equal_weight"]
        lines.append(f"equal_weight: {ew['fills']} fills, {_fmt(ew['mean_names_held'], digits=1)} names held on average")
    else:
        lines.append(f"Full window from {report.get('comparison_start') or 'unavailable'} "
                     "(the session after the latest first fill among the 20 and the control)")
        for label, w in report["windows"].items():
            e = w["statistics"]["e_t_mean_annualized"]
            sh = w["statistics"]["sharpe"]
            g = w.get("gate")
            gate_txt = (f"; gate passed by {g['passed']} of {len(w['strategies'])}"
                        f" ({g['did_not_run']} did not run)") if g else ""
            lines.append(
                f"{label} ({w['start'] or 'start'} to {w['end'] or 'end'}): mean e_t median "
                f"{_fmt(e['median'], pct=True)}, 90th percentile {_fmt(e['p90'], pct=True)} a year "
                f"(n={e['n']}); net Sharpe median {_fmt(sh['median'], digits=2)}, 90th percentile "
                f"{_fmt(sh['p90'], digits=2)}{gate_txt}")
        for w in report.get("group_windows_skipped") or []:
            lines.append(f"{w['group']}: frozen read not usable for a window ({w.get('error')})")
    u = report["universe"]
    lines.append(f"Universe: {u['rebalances']} rebalances, {u['short_rebalances']} short of {u['rule']['size']} (smallest {u['min_size']})")
    lines.extend(_data_lines(report))
    return lines


# ---------------------------------------------------------------------------
# L4: ETF trend vs 60/40 (validation/lab_etf_trend.py; operator OK 2026-11-30)
# ---------------------------------------------------------------------------

L4_CONTROL_SLEEVE_ID = "lab/l4_etf_trend/sixty_forty"


def _l4_universe_block(cov: Dict[str, Any], missing_etfs: Sequence[str]) -> Dict[str, Any]:
    """L4 has no stock universe: its "universe" is the study file's ten ETFs. A
    rebalance with a data gap, or no complete month at all, counts as short, so
    the scheduler holds the read for the operator as it does a short universe."""
    n = len(lab_etf_trend.L4_ETFS)
    sizes = [n - len(r["missing"]) - (0 if r["traded"] else 1) for r in cov["by_rebalance"]]
    short = int(cov["short_rebalances"])
    if cov["start_signal_day"] is None:
        short = max(short, 1)
    return {
        "rule": {"size": n, "etfs": list(lab_etf_trend.L4_ETFS),
                 "note": "the study file's ten ETFs, fixed; L4 does not use the lab stock universe"},
        "exclusions_sha256": None,
        "rebalances": int(cov["rebalances"]),
        "short_rebalances": short,
        "min_size": int(min(sizes)) if sizes else 0,
        "etfs_without_bars": list(missing_etfs),
        "by_rebalance": cov["by_rebalance"],
    }


def run_l4(data: Dict[str, Any], etf: Dict[str, Any], cost_model: Any, *,
           seed: int = lab_stats.DEFAULT_SEED, n_draws: int = lab_stats.DEFAULT_N_DRAWS,
           gate: Optional[Callable[..., Dict[str, Any]]] = None, coverage_only: bool = False,
           ew_universe: Optional[Dict[str, Any]] = None,
           guard_start: Optional[pd.Timestamp] = None) -> Dict[str, Any]:
    """L4's read: trend against sixty_forty on the ten ETFs' bars (``etf``), with
    guard B's e_t against ``lab/control/equal_weight`` built on the stock bars
    (``data``, ``ew_universe``) like every other group. With ``coverage_only`` the
    report holds each ETF's bar coverage and the start month, and no returns."""
    cal = lab_calendar(etf)
    etfs = list(lab_etf_trend.L4_ETFS)
    adj = etf["adj_close"]
    missing = [s for s in etfs if s not in adj.columns or adj[s].dropna().empty]
    closes = adj.reindex(index=cal, columns=etfs)
    trade_prices = etf["raw_close"].reindex(index=cal, columns=etfs)
    params = lab_etf_trend.L4Params()
    cov = lab_etf_trend.coverage(closes, params)
    report: Dict[str, Any] = {
        "study": STUDY_FILES["l4"],
        "labels": {"treatment": "trend", "control": "sixty_forty"},
        "control_sleeve_id": L4_CONTROL_SLEEVE_ID,
        "primary": "d_t = trend - sixty_forty, net daily return",
        "params": asdict(params),
        "universe": _l4_universe_block(cov, missing),
        "etf_coverage": {k: v for k, v in cov.items() if k != "by_rebalance"},
        "etf_data": {"symbols_requested": etf.get("requested"), "symbols_with_return_bars": etf.get("fetched_returns"),
                     "symbols_with_trade_price_bars": etf.get("fetched_universe"), "end": etf.get("end"),
                     "survivorship": lab_etf_trend.SURVIVORSHIP_NOTE},
    }
    if coverage_only:
        report["coverage_only"] = True
        return report
    if str(etf.get("end")) != str(data.get("end")):
        raise RuntimeError(f"the ETF bars end {etf.get('end')} and the stock bars {data.get('end')}: pass "
                           "caches made for the same --end")
    built = lab_etf_trend.build_l4_books(closes, cost_model, sleeve_cash=SLEEVE_CASH, params=params,
                                         trade_prices=trade_prices,
                                         random_rules=lab_etf_trend.RANDOM_RULES_N)
    books: Dict[str, lab_books.BookResult] = built["books"]
    raw6040 = built["secondary_books"]["sixty_forty_raw"]
    t0 = built["comparison_start"]
    sub0 = max(pd.Timestamp(SUBPERIOD_START), t0) if t0 is not None else None
    spy = closes["SPY"].where(closes["SPY"] > 0)
    spy_ret = spy / spy.shift(1) - 1.0
    exploratory: Dict[str, Any] = {
        "gross_d_t": compare(books["trend"].gross_returns, books["sixty_forty"].gross_returns, t0, seed, n_draws),
        "spy_worst_months": lab_etf_trend.worst_spy_months(
            spy_ret, {"trend": books["trend"].returns, "sixty_forty": books["sixty_forty"].returns,
                      "sixty_forty_raw": raw6040.returns}, cal, t0,
            last_month_complete=_l4_last_month_complete(cal)),
        "correlation_with_stock_groups": ("only against lab/control/equal_weight here (below); the other "
                                          "groups' arms are not built by this run"),
    }
    scales = [r["control_scale"] for r in built["log"] if r.get("control_scale") is not None]
    report.update({
        "comparison_start": str(t0.date()) if t0 is not None else None,
        "start_signal_day": (str(built["start_signal_day"].date())
                             if built["start_signal_day"] is not None else None),
        "primary": "d_t = trend - sixty_forty (60/40 diluted with BIL to trend's trailing volatility), net daily",
        "primary_read": compare(books["trend"].returns, books["sixty_forty"].returns, t0, seed, n_draws),
        "subperiod_2015": compare(books["trend"].returns, books["sixty_forty"].returns, sub0, seed, n_draws),
        # Decision 2: the unscaled 60/40 difference, disclosed, deciding nothing.
        "secondary_read_raw_sixty_forty": {
            "note": "d_t = trend - the unscaled 60/40 (60% SPY, 40% IEF); disclosed secondary, decides nothing",
            **compare(books["trend"].returns, raw6040.returns, t0, seed, n_draws),
            "control_summary": raw6040.summary(t0),
        },
        "control_risk_match": {
            "rule": ("60/40 scaled by min(1, vol(trend book) / vol(60/40)) at each signal day, the rest in BIL; "
                     "vol = sample sd of the last 60 daily log returns of the book at its new weights, closes up "
                     "to the signal day only"),
            "months": len(scales),
            "mean_scale": float(np.mean(scales)) if scales else None,
            "min_scale": float(np.min(scales)) if scales else None,
            "months_at_cap": int(sum(1 for x in scales if x >= 1.0)),
        },
        "exploratory": exploratory,
        # Every arm summarized over the comparison window (max drawdown included).
        "arms": {k: b.summary(t0) for k, b in books.items()},
    })
    # Guard B (decision 1): 20 seeded random in/out rules against the same control.
    report["guard_inputs"] = {"random_etf_rules": {
        **lab_etf_trend.random_rule_guard(books["trend"], books["sixty_forty"], built["random_books"], t0),
        "in_share": built["random_rules"]["in_share"], "seeds": built["random_rules"]["seeds"],
    }}
    if ew_universe is not None:
        ew = equal_weight_book(data, ew_universe, cost_model)
        # Kept for L9's benchmark window only; L4's guard B is the random rules above.
        report["guard_inputs"]["e_t_vs_equal_weight"] = equal_weight_guard_input(
            books["trend"], ew, t0, guard_start, seed=seed, n_draws=n_draws)
        a, b = _window(books["trend"].returns, t0), _window(ew.returns, t0)
        both = pd.concat([a.rename("t"), b.rename("e")], axis=1, join="inner").dropna()
        exploratory["trend_vs_equal_weight_rho"] = (lab_stats.return_correlation(both["t"], both["e"])
                                                    if len(both) else None)
    if gate is not None:
        report["gate"] = {arm: gate(books[arm], t0) for arm in ("trend", "sixty_forty")}
    return report


def _l4_last_month_complete(cal: pd.DatetimeIndex) -> bool:
    """Whether the calendar's last day is its month's last NYSE session (the
    final month is then complete; review finding lr041). False when the
    holiday calendar cannot say."""
    if not len(cal):
        return False
    from shared.market_hours import is_nyse_trading_day

    last = pd.Timestamp(cal[-1]).date()
    d = last
    for _ in range(15):
        d = d + timedelta(days=1)
        ok = is_nyse_trading_day(d)
        if ok is None:
            return False
        if ok:
            return (d.year, d.month) != (last.year, last.month)
    return False


def l4_read_lines(report: Dict[str, Any]) -> List[str]:
    """L4's control rule, its disclosed secondary and guard B's random rules."""
    rm = report.get("control_risk_match") or {}
    sec = report.get("secondary_read_raw_sixty_forty") or {}
    sd = sec.get("d_t") or {}
    rr = (report.get("guard_inputs") or {}).get("random_etf_rules") or {}
    return [
        f"Control: 60/40 diluted with BIL to trend's trailing volatility (mean scale "
        f"{_fmt(rm.get('mean_scale'), digits=2)}, lowest {_fmt(rm.get('min_scale'), digits=2)}, "
        f"{rm.get('months_at_cap')} of {rm.get('months')} months at 100% 60/40)",
        f"Secondary (decides nothing): d_t against the unscaled 60/40 {_fmt(sd.get('mean_annualized'), pct=True)} "
        f"a year, one-sided p = {_fmt(sd.get('p_better'), digits=4)}",
        f"Guard B (20 random in/out rules vs the same control): trend {_fmt(rr.get('e_t_mean_annualized'), pct=True)} "
        f"vs their 90th percentile {_fmt(rr.get('lottery_p90'), pct=True)}, beats {rr.get('n_beaten')} of "
        f"{rr.get('n_rules')}: {'PASS' if rr.get('passes') else 'FAIL'}"
        + (f" ({rr['reason']})" if rr.get("reason") else ""),
    ]


def l4_coverage_lines(report: Dict[str, Any]) -> List[str]:
    """L4's bar coverage and start month. No returns."""
    c = report["etf_coverage"]
    lines = [f"Study {report['study']}: ETF coverage (no returns computed)"]
    for e in c["etfs"]:
        lines.append(f"{e['symbol']}: {e['bars']} bars, {e['first_bar'] or 'none'} to {e['last_bar'] or 'none'}")
    lines.append(f"First month-end with all ten complete: {c['start_signal_day'] or 'none'} "
                 f"(first fill {c['first_fill'] or 'none'}); {c['rebalances']} monthly rebalances, "
                 f"{c['short_rebalances']} with a data gap")
    for g in c["gaps"]:
        lines.append(f"  gap {g['signal_day']}: missing {', '.join(g['missing']) or 'none'}"
                     + ("" if g["traded"] else f"; no fill ({g.get('reason')})"))
    lines.append(f"Risk ETFs in trend per month: {_fmt(c['mean_risk_etfs_in_trend'], digits=1)} of 9 on average")
    lines.extend(_data_lines(report))
    return lines


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def _fmt(value: Any, pct: bool = False, digits: int = 3) -> str:
    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        return "unavailable"
    if pct:
        return f"{100.0 * float(value):.2f}%"
    return f"{float(value):.{digits}f}"


def summary_lines(report: Dict[str, Any]) -> List[str]:
    """A short plain-text read for the terminal."""
    if report.get("study") == STUDY_FILES["l9"]:
        return lottery_lines(report)
    if report.get("coverage_only") and report.get("study") == STUDY_FILES["l4"]:
        return l4_coverage_lines(report)
    if report.get("coverage_only"):
        if "wave3_coverage" in report:
            return wave3_coverage_lines(report)
        if "events_coverage" in report:
            return events_coverage_lines(report)
        if "announcement_coverage" in report:
            return announcement_coverage_lines(report)
        if "value_coverage" in report:
            return value_coverage_lines(report)
        if "issuance_coverage" in report:
            return issuance_coverage_lines(report)
        if "insider_coverage" in report:
            return insider_coverage_lines(report)
        if "feature_coverage" in report:
            return l2_coverage_lines(report)
        return membership_lines(report) if "membership" in report else coverage_lines(report)
    trt, ctl = report["labels"]["treatment"], report["labels"]["control"]
    p = report["primary_read"]
    d = p["d_t"]
    lines = [
        f"Study {report['study']}: backtest read (dry run unless frozen)",
        f"Comparison window: {d.get('start')} to {d.get('end')} ({_fmt(p['years'], digits=1)} years, n={d.get('n')})",
        f"Primary d_t ({trt} - {ctl}): {_fmt(d.get('mean_annualized'), pct=True)} a year, "
        f"one-sided p = {_fmt(d.get('p_better'), digits=4)} "
        f"(90% interval {_fmt(d.get('ci90_low_annualized'), pct=True)} to {_fmt(d.get('ci90_high_annualized'), pct=True)})",
        f"Arms' correlation rho = {_fmt(p['rho'])}; this backtest detects a Sharpe gain of about "
        f"{_fmt(p['detectable_sharpe_gain'], digits=2)} with 80% power",
        f"Sharpe {ctl} {_fmt(p['sharpe_control'], digits=2)}, {trt} {_fmt(p['sharpe_treatment'], digits=2)}; "
        f"max drawdown {ctl} {_fmt(p['max_drawdown_control'], pct=True)}, {trt} {_fmt(p['max_drawdown_treatment'], pct=True)}",
    ]
    s = report["subperiod_2015"].get("d_t") or {}  # wave 3's sub-period may be "unavailable"
    lines.append(
        f"2015+ check: d_t {_fmt(s.get('mean_annualized'), pct=True)} a year, one-sided p = {_fmt(s.get('p_better'), digits=4)}"
    )
    u = report["universe"]
    lines.append(f"Universe: {u['rebalances']} rebalances, {u['short_rebalances']} short of {u['rule']['size']} (smallest {u['min_size']})")
    lines.extend(_data_lines(report))
    if report.get("study") == STUDY_FILES["l4"]:
        lines.extend(l4_read_lines(report))
    for arm, g in (report.get("gate") or {}).items():
        if "error" in g:
            lines.append(f"Gate {arm}: did not run ({g['error']})")
        else:
            rel = g.get("drawdown_relative_pass")
            rel_txt = (f"window DD {_fmt(g.get('drawdown_window'), pct=True)} vs SPY "
                       f"{_fmt(g.get('benchmark_drawdown'), pct=True)}: {'within' if rel else 'beyond'} 15 points"
                       if rel is not None else f"relative leg not measured ({g.get('drawdown_relative_reason')})")
            lines.append(
                f"Gate {arm}: {'PASS' if g.get('deployable') else 'FAIL'} on DSR, Sharpe and max drawdown "
                f"(Sharpe {_fmt(g.get('sharpe'), digits=2)}, DSR {_fmt(g.get('dsr'))}, "
                f"max DD {_fmt(g.get('max_drawdown'), pct=True)} [below 30%: "
                f"{'yes' if g.get('drawdown_absolute_pass') else 'no'}; {rel_txt}]; "
                f"PBO not measurable with one configuration)"
            )
    if report.get("study") == STUDY_FILES["l2"]:
        lines.extend(l2_read_lines(report))
    guards = report.get("guards")
    if isinstance(guards, dict) and "error" in guards:
        lines.append(f"Multiple-testing guard: did not run ({guards['error']})")
    elif isinstance(guards, dict):
        lines.extend(lab_guards.guard_lines(guards, only=report["study"]))
    return lines


def membership_lines(report: Dict[str, Any]) -> List[str]:
    """L5's or L6's membership counts and name turnover. No returns."""
    trt = report["labels"]["treatment"]
    lines = [f"Study {report['study']}: membership and turnover (no returns computed)"]
    for arm in (trt, report["labels"]["control"]):
        m = report["membership"][arm]
        lines.append(
            f"{arm}: {m['fills']} fills, {_fmt(m['mean_names_held'], digits=1)} names held on average "
            f"(fewest {m['min_names_held'] if m['min_names_held'] is not None else 'unavailable'}), "
            f"{_fmt(m['mean_name_turnover_per_fill'], pct=True)} of names replaced per fill")
    by = report["membership"]["by_signal"]
    ranked = [r["ranked"] for r in by if "ranked" in r]
    if ranked:
        lines.append(f"{trt}: names ranked per signal {min(ranked)} to {max(ranked)} over {len(ranked)} signals")
    for arm in (trt, report["labels"]["control"]):  # L12 logs each arm's own ranked count
        per_arm = [r[f"ranked_{arm}"] for r in by if f"ranked_{arm}" in r]
        if per_arm:
            lines.append(f"{arm}: names ranked per signal {min(per_arm)} to {max(per_arm)} over {len(per_arm)} signals")
    u = report["universe"]
    lines.append(f"Universe: {u['rebalances']} rebalances, {u['short_rebalances']} short of {u['rule']['size']} (smallest {u['min_size']})")
    lines.extend(_data_lines(report))
    return lines


def coverage_lines(report: Dict[str, Any]) -> List[str]:
    """L3's input coverage by year: the share of universe members that had
    each input, averaged over the year's rebalances. No returns."""
    cols = ("in_sector_group",) + lab_quality.QUALITY_INPUTS + lab_quality.MULTIFACTOR_INPUTS + ("quality_ranked",)
    heads = ("sector", "gross prof", "accruals", "leverage", "eps vol", "low vol", "size", "ranked")
    lines = [
        f"Study {report['study']}: input coverage by year (no returns computed)",
        "year  " + "  ".join(f"{h:>10}" for h in heads),
    ]
    for row in report["coverage_by_year"]:
        lines.append(f"{row['year']}  " + "  ".join(f"{_fmt(row[c], pct=True):>10}" for c in cols))
    lines.extend(_share_check_lines(report))
    pit = report.get("pit_check")
    if pit:
        lines.append(f"Point-in-time check verdict: {pit.get('verdict')}"
                     + (f" ({'; '.join(pit.get('reasons') or [])})" if pit.get("reasons") else ""))
    s = report["sectors"]
    lines.append(f"Names ever in the universe: {s['names']}, with a sector label: {s['with_sector']}")
    u = report["universe"]
    lines.append(f"Universe: {u['rebalances']} rebalances, {u['short_rebalances']} short of {u['rule']['size']} (smallest {u['min_size']})")
    lines.extend(_data_lines(report))
    return lines


def _data_lines(report: Dict[str, Any]) -> List[str]:
    """The bars' date range, so a read made from a cache says which days it saw."""
    d = report.get("data") or {}
    if not d.get("end"):
        return []
    gone = report.get("released_failed_symbols") or []
    return [f"Bars: {d.get('start')} to {d.get('end')}"] + (
        [f"Released by the operator after failed fetches, counted as having no rows: {', '.join(gone)}"] if gone else [])


def _jsonable(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, (np.floating, float)):
        f = float(obj)
        return f if math.isfinite(f) else None
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (pd.Timestamp, date)):
        return obj.isoformat()[:10]
    return obj


def freeze(report: Dict[str, Any], path: Path) -> Path:
    """Write the read once. Refuses to overwrite: a frozen read stays frozen.

    ``execution.lab_files.write_once`` (a unique temp file, fsynced, then
    hard-linked into place, which fails if the read exists): two concurrent
    runs can never both write it, and a crash leaves no partial file (lr033;
    the old exists-check then ``os.replace`` over a fixed temp name could
    overwrite a read frozen in between). Raises ``FileExistsError`` when the
    read is already frozen, whoever froze it."""
    from execution import lab_files

    path = Path(path)
    if not lab_files.write_once(path, json.dumps(_jsonable(report), indent=2, sort_keys=True)):
        raise FileExistsError(f"{path} already exists; a frozen read is never rewritten")
    return path


def _refuse_freeze(study: str, fetch_block: Mapping[str, Mapping[str, Any]], as_json: bool) -> bool:
    """Operator decision 4(a), 2026-11-30: an L7 or L8 read is never frozen on
    a partial fetch. True (refused: nothing written, no return computed) when
    any member's fetch failed; the scheduler logs the refusal and retries."""
    failed = {k: v["failed"] for k, v in fetch_block.items() if v.get("failed")}
    if not failed:
        return False
    detail = "; ".join(f"{k}: {n} of {fetch_block[k]['requested']} failed" for k, n in failed.items())
    if as_json:
        print(json.dumps(_jsonable({"study": STUDY_FILES[study], "freeze_refused": True,
                                    "reason": "a member's vendor fetch failed", "fetch": dict(fetch_block)}),
                         indent=2, sort_keys=True))
    print(f"--freeze refused for {STUDY_FILES[study]}: {detail}. Nothing written, no return computed; "
          "retried on the next run.", file=sys.stderr)
    return True


#: The gate metrics a wave-2 or wave-3 arm's gate block must carry as finite numbers to freeze
#: (``gate_book`` copies them from the harness summary; ``lab_gate_verdict`` reads them).
WAVE2_GATE_METRICS: Tuple[str, ...] = ("dsr", "sharpe", "max_drawdown")


#: Studies ranked within sectors: their read must carry ``report["sector_map"]``
#: (:func:`sector_map_record`) with at least one symbol, or its freeze is refused.
SECTOR_MAP_STUDIES: Tuple[str, ...] = ("l11", "l14", "l18", "l20")


def wave3_stop_problems(study: str, report: Mapping[str, Any]) -> List[str]:
    """Why a wave-3 read's STOP rule or registered window forbids freezing it.

    **The convention every wave-3 read (L14 to L16) follows.** ``report["stop"]`` holds
    the study file's registered window and STOP rule, applied again from the read's own
    coverage before any book is simulated::

        report["stop"] = {
            "triggered": False,            # a real bool: the study file's STOP rule
            "reasons": [],                 # list of str; why it triggered (no return in them)
            "window_start": "2008-01-01",  # ISO date of the registered window's first day,
        }                                  # or None when it cannot be measured

    Other keys (usable years, thresholds, the coverage table) are free. L15 and L16 take
    ``window_start`` from their coverage rule, L14 from its fixed start. The freeze is
    refused when the block is missing, ``triggered`` is not a bool or is true,
    ``window_start`` is not a date (unmeasurable window), or ``comparison_start`` is not a
    date on or after it (the read did not apply its window). Fails closed. L11 keeps its own
    ``stop_rule`` block, and L13 only records ``window_recomputed``; neither is read here."""
    who = str(study).upper()
    stop = report.get("stop")
    if not isinstance(stop, Mapping) or not isinstance(stop.get("triggered"), (bool, np.bool_)):
        return [f"{who}'s read has no STOP verdict (report['stop']['triggered'])"]
    why = "; ".join(map(str, stop.get("reasons") or [])) or "no reason recorded"
    out: List[str] = []
    if stop["triggered"]:
        out.append(f"{who}'s STOP rule triggered at read time ({why})")
    start = _iso_date(stop.get("window_start"))
    if start is None:
        out.append(f"{who}'s registered window is not measurable at read time ({why})")
    else:
        comparison = _iso_date(report.get("comparison_start"))
        if comparison is None and not stop["triggered"]:
            out.append(f"{who}'s read has no comparison start date")
        elif comparison is not None and comparison < start:
            out.append(f"{who}'s comparison starts {comparison}, before its registered window ({start})")
    return out


def wave3_frozen_coverage(output_dir: Path, study: str) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """``(what the read is held to, reasons)`` from a wave-3 group's **frozen** coverage pass:
    its window start, data end and released symbols. A read is frozen only beside a readable
    coverage whose STOP verdict is exactly ``False``: no coverage, an unreadable one or one
    without these fields is a reason (fail closed), as the window it fixed cannot be checked."""
    who, path = study.upper(), lab_guards.coverage_path(output_dir, STUDY_FILES[study])
    if not path.exists():
        return None, [f"{who} has no frozen coverage pass ({path.name}); the scheduler freezes it first"]
    try:
        rep = json.loads(path.read_text(encoding="utf-8"))["report"]
        stop, dates = rep["stop"], rep.get("data") or {}
        pins = {"window_start": stop.get("window_start"), "end": dates.get("end"),
                "released": sorted(str(s) for s in rep.get("released_failed_symbols") or [])}
        named, triggered = rep.get("study", STUDY_FILES[study]), stop["triggered"]
    except Exception as exc:  # noqa: BLE001 -- unreadable: refused, never assumed
        return None, [f"{who}'s frozen coverage pass is unreadable ({type(exc).__name__}: {exc})"]
    if named != STUDY_FILES[study]:
        return None, [f"{who}'s frozen coverage pass is {named}'s"]
    if triggered is True:
        return None, [f"{who}'s frozen coverage triggered the STOP rule on a short universe; with the operator "
                      f"(lab_scheduler --release-short {study} makes the STOP final)"]
    if triggered is not False:
        return None, [f"{who}'s frozen coverage has no STOP verdict"]
    if _iso_date(pins["window_start"]) is None or _iso_date(pins["end"]) is None:
        return None, [f"{who}'s frozen coverage has no window start or no data end"]
    return pins, []


def wave3_pin_problems(study: str, pins: Mapping[str, Any], *, end: Any = None,
                       coverage: Optional[Mapping[str, Any]] = None) -> List[str]:
    """How a read departs from its frozen coverage (:func:`wave3_frozen_coverage`): another data
    ``end``, or a ``coverage`` recomputed from the read's own inputs that stops or starts elsewhere."""
    who, out = study.upper(), []
    if end is not None and end != pins["end"]:
        out.append(f"{who}'s read has data to {end}, its frozen coverage to {pins['end']}")
    if coverage is not None:
        stop = coverage["stop"]
        if stop["triggered"]:
            out.append(f"{who}'s STOP rule triggers on the read's inputs ("
                       + ("; ".join(map(str, stop.get("reasons") or [])) or "no reason recorded")
                       + "), but its frozen coverage did not stop")
        if stop.get("window_start") != pins["window_start"]:
            out.append(f"{who}'s window starts {stop.get('window_start') or 'nowhere'} on the read's inputs, "
                       f"{pins['window_start']} in its frozen coverage")
    return out


def _iso_date(v: Any) -> Optional[date]:
    """``v`` as a date when it is an ISO ``YYYY-MM-DD`` string, else None."""
    try:
        return date.fromisoformat(v) if isinstance(v, str) else None
    except ValueError:
        return None


def wave2_freeze_problems(study: str, report: Mapping[str, Any],
                          released_short: Optional[int] = None) -> List[str]:
    """Why a wave-2 or wave-3 read (L11 to L16) must not be frozen yet; empty when it may.
    (The name is wave 2's; wave 3 takes the same checks plus :func:`wave3_stop_problems`.)

    Freeze safety (2026-12-21, design review of wave 2): each failure mode below
    would otherwise freeze a write-once read that can never be repaired, though it
    is transient or means the inputs changed. Refused instead, the scheduler retries
    it on its next pass. Fails closed: a missing block is a reason, never a pass.
    The reasons carry no return, alpha or p value.

    ``released_short`` is the operator's ``--release-short`` of this study's short
    coverage (the scheduler passes the frozen coverage record's own short count): a
    read-time universe short by no more than that is not a reason; a larger shortfall,
    or any shortfall without a release, still is (batch review of #1752)."""
    reasons: List[str] = []
    gates = report.get("gate")
    if not isinstance(gates, Mapping) or not gates:
        reasons.append("no gate verdict (a frozen read must be gated)")
    else:
        for arm, g in gates.items():
            if not isinstance(g, Mapping):
                reasons.append(f"the gate verdict of arm {arm} is not a record")
            elif g.get("error"):
                reasons.append(f"the gate of arm {arm} errored ({g['error']}): a harness or disk failure is "
                               "retried, never frozen as a FAIL")
            else:
                # A gate that returned normally but measured nothing (e.g. CPCV with no path ->
                # all-NaN) is not a verdict either: refused, never frozen as a FAIL.
                bad = [k for k in WAVE2_GATE_METRICS if not _finite_number(g.get(k))]
                if bad:
                    reasons.append(f"the gate of arm {arm} has no finite {', '.join(bad)}: not measured, "
                                   "retried, never frozen as a FAIL")
    lot = (report.get("guard_inputs") or {}).get("wave2_lottery")
    if not isinstance(lot, Mapping):
        reasons.append("guard_inputs.wave2_lottery is missing")
    else:
        if lot.get("status") != "measured":
            reasons.append(f"the 200-draw lottery guard is {lot.get('status')!s}, not measured"
                           + (f" ({lot['reason']})" if lot.get("reason") else ""))
        if (lot.get("table") or {}).get("table_registered") is not True:
            reasons.append("the lottery's strategy table is not the registered R01 to R200 table")
    p, why = lab_guards.read_p_value(dict(report))
    if p is None or not math.isfinite(p):
        reasons.append("the primary d_t has no finite one-sided p" + (f" ({why})" if why else ""))
    for key in ("universe", "equal_weight_universe"):
        blk = report.get(key)
        if key == "universe" and not isinstance(blk, Mapping):
            reasons.append("the read has no universe block")
        elif isinstance(blk, Mapping) and int(blk.get("short_rebalances") or 0) > 0:
            short = int(blk["short_rebalances"])
            if released_short is not None and short <= int(released_short):
                continue  # the operator released a shortfall at least this large
            size = (blk.get("rule") or {}).get("size")
            reasons.append(f"{key}: {short} rebalances short of {size} at read time ("
                           + ("no --release-short for this study" if released_short is None
                              else f"more than the {int(released_short)} the operator released") + ")")
    if study == "l11":
        stop = report.get("stop_rule")
        if not isinstance(stop, Mapping):
            reasons.append("L11's read has no STOP verdict")
        elif stop.get("stop"):
            why_stop = "; ".join(map(str, stop.get("reasons") or []))
            reasons.append(f"L11's STOP rule triggered at read time ({why_stop}); the 2026-12-21 coverage "
                           "pass did not stop, so the inputs changed")
    if lab_guards.family_of(STUDY_FILES.get(study)) in lab_guards.STOP_FAMILIES:
        reasons.extend(wave3_stop_problems(study, report))
    if study in SECTOR_MAP_STUDIES:
        sm = report.get("sector_map")
        if not isinstance(sm, Mapping) or not sm.get("n_symbols"):
            reasons.append("the sector map is empty or unread (data/sneqr_quality_facts.py::load_ticker_sectors "
                           "returns {} on a read error)")
    return reasons


def _finite_number(v: Any) -> bool:
    try:
        return v is not None and not isinstance(v, bool) and math.isfinite(float(v))
    except (TypeError, ValueError):
        return False


def _refuse_freeze_wave2(study: str, report: Mapping[str, Any], as_json: bool,
                         released_short: Optional[int] = None) -> Optional[int]:
    """``FREEZE_REFUSED_EXIT`` (nothing written, the reasons on stderr and, with
    ``--json``, a ``freeze_refused`` record instead of the read) when
    :func:`wave2_freeze_problems` finds any reason; ``None`` (freeze) otherwise.
    Only for the studies of :func:`takes_prefreeze_check` (waves 2 and 3)."""
    if not takes_prefreeze_check(study):
        return None
    reasons = wave2_freeze_problems(study, report, released_short)
    return _print_freeze_refusal(study, reasons, as_json) if reasons else None


def _print_freeze_refusal(study: str, reasons: Sequence[str], as_json: bool) -> int:
    if as_json:
        wave = lab_guards.family_label(lab_guards.family_of(STUDY_FILES[study]) or "wave2", "-")
        print(json.dumps(_jsonable({"study": STUDY_FILES[study], "freeze_refused": True,
                                    "reason": f"a {wave} pre-freeze check failed", "reasons": list(reasons)}),
                         indent=2, sort_keys=True))
    print(f"--freeze refused for {STUDY_FILES[study]}: " + "; ".join(reasons)
          + ". Nothing written; retried on the next run.", file=sys.stderr)
    return FREEZE_REFUSED_EXIT


def sector_map_record(sectors: Mapping[str, str], injected: bool, supplement: Optional[Path] = None
                      ) -> Dict[str, Any]:
    """Which sector map a read used: the CSV's path and SHA-256 (or ``injected``)
    and how many symbols it holds (0 = empty or unread). ``supplement`` is the second
    label file of :func:`l2_sector_map`, recorded beside it."""
    import hashlib

    rec: Dict[str, Any] = {"n_symbols": int(len(sectors))}
    if injected:
        rec["source"] = "injected"
        return rec
    path = SECTOR_CSV
    rec["source"] = str(path.relative_to(REPO_ROOT)) if path.is_relative_to(REPO_ROOT) else str(path)
    try:
        rec["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        rec["sha256"] = None
        rec["sha256_reason"] = f"unreadable: {exc}"
    if supplement is not None:
        try:
            rec["supplement"] = {"source": supplement.name,
                                 "sha256": hashlib.sha256(supplement.read_bytes()).hexdigest()}
        except OSError as exc:
            rec["supplement"] = {"source": supplement.name, "sha256": None, "sha256_reason": f"unreadable: {exc}"}
    return rec


def _refuse_freeze_pit(study: str, pit: Any, as_json: bool, *, accept_coverage: bool = False,
                       check_by_year: Any = None) -> Optional[int]:
    """Operator decisions, 2026-12-02: L8's read is never frozen unless its
    point-in-time check passed. ``pass`` -> None (freeze). ``abort`` ->
    ``PIT_ABORT_EXIT``, never overridden. ``bring_to_operator`` ->
    ``PIT_REVIEW_EXIT`` unless the operator released it (``accept_coverage``).
    ``unmeasurable``, a missing check or any unknown verdict ->
    ``FREEZE_REFUSED_EXIT`` (fail closed). Thresholds are the registered
    ``lab_value.PIT_*``, unchanged."""
    pit_d = pit if isinstance(pit, Mapping) else {}
    verdict = pit_d.get("verdict")
    if verdict == "pass" or (verdict == "bring_to_operator" and accept_coverage):
        return None
    reasons = [str(r) for r in (pit_d.get("reasons") or [])]
    if verdict == "abort":
        code, why, tail = PIT_ABORT_EXIT, "point-in-time check aborted", "not retried automatically"
    elif verdict == "bring_to_operator":
        code, why, tail = (PIT_REVIEW_EXIT, "the share check flagged thin coverage",
                           "held until the operator releases it")
    else:
        code, why, tail = FREEZE_REFUSED_EXIT, "point-in-time check unavailable", "retried on the next run"
        verdict = verdict if isinstance(verdict, str) else "missing"
    detail = f"verdict {verdict}" + (": " + "; ".join(reasons) if reasons else "")
    if as_json:
        print(json.dumps(_jsonable({"study": STUDY_FILES[study], "freeze_refused": True, "reason": why,
                                    "pit_check": {"verdict": verdict, "reasons": reasons},
                                    "share_check_by_year": check_by_year or []}),
                         indent=2, sort_keys=True))
    print(f"--freeze refused for {STUDY_FILES[study]}: {why} ({detail}). Nothing written, no return or gate "
          f"computed; {tail}.", file=sys.stderr)
    return code


def write_share_check_table(report: Mapping[str, Any], path: Path) -> None:
    """The L8 share check by year as CSV, plus the verdict line."""
    import csv
    import io

    cols = ("year", "rebalances", "checked", "share_mismatch", "mismatch_rate", "no_share_check", "no_check_rate",
            "share_excused")
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(cols)
    for r in report.get("share_check_by_year") or []:
        w.writerow([r.get(c) for c in cols])
    pit = report.get("pit_check") or {}
    w.writerow([])
    w.writerow(["verdict", pit.get("verdict")])
    for reason in pit.get("reasons") or []:
        w.writerow(["reason", reason])
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(buf.getvalue(), encoding="utf-8")


def default_output_dir() -> Path:
    try:
        from settings import settings

        if getattr(settings, "OUTPUT_DIR", None):
            return Path(settings.OUTPUT_DIR)
    except Exception:  # noqa: BLE001 -- settings problems fall back to ./output
        pass
    return Path("output")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _parse_date(text: str) -> str:
    return pd.Timestamp(text).strftime("%Y-%m-%d")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="lab_backtest",
        description="Run a paper lab study's pre-registered backtest and print its read (dry run unless --freeze).",
    )
    p.add_argument("--study", choices=STUDIES, required=True)
    p.add_argument("--start", type=_parse_date, default=None,
                   help="first day of data (default: 2009-01-01 for l3 and l8, 2004-01-01 for l7 and l13 to l16, "
                        "2005-01-01 for the others)")
    p.add_argument("--end", type=_parse_date, default=None,
                   help=("last day of bars (default: the last final session; the bar store clamps a later "
                         "date to it). An injected test fetcher with --bars-cache and no --end reuses the "
                         "cached bars' end; pass --end for paired runs on the store path"))
    p.add_argument("--db", type=Path, default=None, help="local database (opened read-only)")
    p.add_argument("--candidates-file", type=Path, default=None, help="symbols to consider, instead of price_bars")
    p.add_argument("--exclude-file", type=Path, default=DEFAULT_EXCLUDE_FILE)
    p.add_argument("--bars-cache", type=Path, default=None,
                   help="atomic snapshot of the bar store's data, reused while its manifest is unchanged")
    p.add_argument("--output-dir", type=Path, default=None)
    p.add_argument("--no-gate", action="store_true", help="skip the harness gate (faster look at d_t)")
    p.add_argument("--accept-pit-coverage", action="store_true",
                   help="L8 --freeze only: accept a bring_to_operator PIT verdict (the operator's release); "
                        "never overrides abort, unmeasurable or a missing check")
    p.add_argument("--released-short-rebalances", type=int, default=None, metavar="N",
                   help="wave-2 and wave-3 --freeze only: the operator released this study's short coverage "
                        "(lab_scheduler --release-short), which recorded N short rebalances; a read-time "
                        "universe short by at most N is then not a refusal reason")
    p.add_argument("--freeze", action="store_true", help="save the read; refuses if one was saved already")
    p.add_argument("--json", action="store_true", help="print the whole read as JSON")
    p.add_argument("--facts-cache", type=Path, default=None,
                   help="l3, l8, l11, l18, l20: pickle to reuse EDGAR facts across runs (one file per study; "
                        "L18 and L20 may read each other's through --facts-peer-cache)")
    p.add_argument("--facts-peer-cache", type=Path, default=None,
                   help="l20: L18's dated EDGAR facts cache, read only (used only when it was fetched for this read's "
                        "own --end)")
    p.add_argument("--events-cache", type=Path, default=None,
                   help="l7, l13, l15: pickle to reuse FMP /earnings rows across runs (never the earnings_events "
                        "table; L13 and L15 read the same rows and cache kind as L7)")
    p.add_argument("--events-store", type=Path, default=None,
                   help=("l13, l15: the sleeve builder's L7 rows store (l7_events_store.json), read only: rows it may "
                         "reuse for --end are not fetched again (lab_events.l7_reuse_plan)"))
    p.add_argument("--events-peer-cache", type=Path, default=None,
                   help="l15: L13's dated /earnings cache, read only; used when it was fetched for the same --end")
    p.add_argument("--dividends-cache", type=Path, default=None,
                   help="l16: pickle to reuse FMP /dividends rows across runs")
    p.add_argument("--released-failed-symbols", default=None, metavar="SYM[,SYM...]",
                   help="l15, l16, l18, l20: names whose fetch keeps failing and that the operator released (lab_scheduler "
                        "--release-failed): not fetched, counted as having no rows, listed in the report. A read "
                        "takes exactly the names its frozen coverage lists")
    p.add_argument("--insider-export", type=Path, default=None, metavar="CSV",
                   help="l10: the frozen insider_stats CSV export (read as a file; no database is opened for it)")
    p.add_argument("--insider-export-sha256", default=None, metavar="HEX",
                   help="l10 (required): the export's expected SHA-256; a mismatch refuses the run before anything is read")
    p.add_argument("--coverage-only", action="store_true",
                   help="l3: print each input's coverage by year; l5, l6, l9: print each arm's membership "
                        "counts and name turnover; l7: usable-event coverage and the backtest window; "
                        "l8: E/P coverage by year and sector; l10: insider-count coverage, flags and the STOP rule; "
                        "l11: net-issuance coverage by year and sector and the STOP rule; "
                        "l13: usable-event coverage, the window and each arm's cash days (no EAR); "
                        "l14 to l16, l18 to l20: counts by year, the registered window and the STOP rule. "
                        "Stops before any return is computed")
    p.add_argument("--guard-window-start", type=_parse_date, default=None, metavar="YYYY-MM-DD",
                   help=("L9's common start (from L9's frozen coverage): guard B's e_t against "
                         "lab/control/equal_weight is computed from the later of this and the read's "
                         "comparison start, the window L9's lottery uses"))
    p.add_argument("--lottery-window-for", default=None, metavar="GROUP_FILE",
                   help=("--study l9 only: compute L9's distribution over one frozen group's window "
                         "(e.g. l5_short_term_reversal), for a group frozen after L9's own read "
                         "(l9_random_lottery.md item 14). Never frozen by this script."))
    p.add_argument("--coverage-table", type=Path, default=None, metavar="CSV",
                   help=("l8 with --coverage-only: also write the share check by year "
                         "(l8_value.md, 2026-12-22) to this CSV file"))
    p.add_argument("--force", action="store_true",
                   help="run an FMP bar fetch in daytime (04:00-20:00 ET weekdays); logged")
    p.add_argument("--n-draws", type=int, default=lab_stats.DEFAULT_N_DRAWS, help=argparse.SUPPRESS)
    p.add_argument("--etf-bars-cache", type=Path, default=None,
                   help="l4: snapshot of its ten ETFs' bars from the FMP bar store (the stock bars stay in --bars-cache)")
    return p


def main(argv: Optional[Sequence[str]] = None, *, fetch: Optional[BarsFetcher] = None,
         harness_cls: Any = None, cost_model: Any = None, facts_fetch: Optional[FactsFetcher] = None,
         sector_of: Optional[Dict[str, str]] = None, peer_groups_fn: Optional[Callable[..., Any]] = None,
         events_fetch: Optional[EventsFetcher] = None, value_facts_fetch: Optional[ValueFactsFetcher] = None,
         dividends_fetch: Optional[EventsFetcher] = None) -> int:
    args = build_parser().parse_args(argv)
    args.start = args.start or DEFAULT_STARTS[args.study]
    end_given = args.end is not None
    if not end_given:
        args.end = date.today().isoformat()
    if args.coverage_only and args.study not in COVERAGE_STUDIES:
        print(f"--coverage-only is for --study {', '.join(COVERAGE_STUDIES)}", file=sys.stderr)
        return 1
    if args.coverage_only and args.freeze:
        print("--coverage-only prints coverage; it has no read to freeze", file=sys.stderr)
        return 1
    if args.study in COVERAGE_ONLY_STUDIES and not args.coverage_only:
        print(f"--study {args.study}: the return books are not built yet (lab plan PR 4); "
              "only --coverage-only runs", file=sys.stderr)
        return 1
    if args.study == "l10" and not args.coverage_only:
        print("--study l10: only --coverage-only runs (a backtest, if any, needs a dated amendment "
              "after the coverage note)", file=sys.stderr)
        return 1
    export_sha: Optional[str] = None
    if args.study == "l10":
        if args.insider_export is None:
            print("--study l10 needs --insider-export CSV (the frozen export)", file=sys.stderr)
            return 1
        if not args.insider_export_sha256:
            # br15-007: the registration freezes one export by its hash and says the pass
            # refuses any other file; without an expected hash any file was accepted.
            print("--study l10 needs --insider-export-sha256 HEX (the frozen export's recorded hash)",
                  file=sys.stderr)
            return 1
        try:
            export_sha = lab_insider.verify_export(args.insider_export, args.insider_export_sha256)
        except lab_insider.ExportHashMismatch as exc:
            print(f"lab backtest: {exc}; nothing read", file=sys.stderr)
            return 1
        except OSError as exc:
            print(f"lab backtest: cannot read the export: {exc}", file=sys.stderr)
            return 1
    elif args.events_store is not None and args.study not in ("l13", "l15"):
        print("--events-store is for --study l13 and l15", file=sys.stderr)
        return 1
    elif args.facts_peer_cache is not None and args.study != "l20":
        print("--facts-peer-cache is for --study l20", file=sys.stderr)
        return 1
    elif args.events_peer_cache is not None and args.study != "l15":
        print("--events-peer-cache is for --study l15", file=sys.stderr)
        return 1
    elif args.released_failed_symbols is not None and args.study not in RELEASABLE_STUDIES:
        print(f"--released-failed-symbols is for --study {', '.join(RELEASABLE_STUDIES)}", file=sys.stderr)
        return 1
    elif args.dividends_cache is not None and args.study != "l16":
        print("--dividends-cache is for --study l16", file=sys.stderr)
        return 1
    elif args.insider_export is not None or args.insider_export_sha256 is not None:
        print("--insider-export and --insider-export-sha256 are for --study l10", file=sys.stderr)
        return 1
    if args.start >= args.end:
        print("--start must be before --end", file=sys.stderr)
        return 1
    if args.lottery_window_for is not None:
        if args.study != "l9" or args.freeze or args.coverage_only:
            print("--lottery-window-for is for --study l9, without --freeze or --coverage-only",
                  file=sys.stderr)
            return 1
        if args.lottery_window_for not in LOTTERY_GROUP_FILES:
            print(f"--lottery-window-for must be one of {', '.join(LOTTERY_GROUP_FILES)}", file=sys.stderr)
            return 1
    if args.freeze and args.n_draws != lab_stats.DEFAULT_N_DRAWS:
        print("a frozen read must use the registered 10,000 draws", file=sys.stderr)
        return 1
    if args.freeze and (args.study in FETCHED_INPUTS or takes_prefreeze_check(args.study)):
        # Review lr011: a frozen read is never re-run, so one with no gate or on a
        # non-registered data window could never be repaired. Waves 2 and 3 (L12
        # included, which fetches nothing) take the same guard (freeze safety, 2026-12-21).
        if args.no_gate:
            print("a frozen read must be gated: --freeze with --no-gate is refused", file=sys.stderr)
            return 1
        if args.start != DEFAULT_STARTS[args.study]:
            print(f"a frozen read uses the registered data start {DEFAULT_STARTS[args.study]}, "
                  f"not {args.start}", file=sys.stderr)
            return 1
    if args.coverage_table is not None and not (args.study == "l8" and args.coverage_only):
        print("--coverage-table is for --study l8 --coverage-only", file=sys.stderr)
        return 1
    guard_start = pd.Timestamp(args.guard_window_start) if args.guard_window_start else None
    if guard_start is not None and (args.study == "l9" or args.coverage_only):
        print("--guard-window-start is for a group's read, not L9 or --coverage-only", file=sys.stderr)
        return 1
    output_dir = args.output_dir or default_output_dir()
    frozen_path = output_dir / "lab_studies" / f"{STUDY_FILES[args.study]}_backtest.json"
    if args.freeze and frozen_path.exists():
        print(frozen_path.read_text(encoding="utf-8"))
        print(f"{frozen_path} is already frozen; printed it instead of re-running.", file=sys.stderr)
        return 0
    if args.freeze:
        # A STOP in a wave-3 group's frozen coverage is permanent: no later data can reopen it.
        stopped = lab_guards.coverage_stop(output_dir, STUDY_FILES[args.study])
        if stopped is not None:
            print(f"--freeze refused for {STUDY_FILES[args.study]}: its frozen coverage triggered the STOP rule ("
                  + "; ".join(stopped["reasons"]) + "); the read never runs. Nothing written.", file=sys.stderr)
            return FREEZE_REFUSED_EXIT
    released = sorted({s.strip().upper() for s in (args.released_failed_symbols or "").split(",") if s.strip()})
    pins: Optional[Dict[str, Any]] = None
    if args.freeze and args.study in WAVE3_INPUT_FLOORS:
        pins, why = wave3_frozen_coverage(output_dir, args.study)
        if pins is not None and released != pins["released"]:
            why = [f"{args.study.upper()}'s read releases {', '.join(released) or 'no failed symbol'}, its frozen "
                   f"coverage {', '.join(pins['released']) or 'none'}"]
        if why:
            return _print_freeze_refusal(args.study, why, args.json)

    def wave3_refused(problems: Sequence[str], loaded: Optional[Mapping[str, Any]] = None) -> bool:
        """Refuse a wave-3 coverage pass, or a read before any book, for ``problems``."""
        if args.coverage_only:
            return _refuse_wave3_coverage(args.study, problems, args.json, loaded)
        return bool(args.freeze and problems and _print_freeze_refusal(args.study, problems, args.json))

    def wave3_departs(run: Callable[..., Dict[str, Any]], inputs: Any) -> bool:
        """Refuse a read whose own coverage (counts only) is not its frozen coverage's."""
        if pins is None:
            return False
        cov = run(data, u, inputs, cost_model, coverage_only=True)
        return wave3_refused(wave3_pin_problems(args.study, pins, coverage=cov))

    fetch_block: Optional[Dict[str, Any]] = None
    try:
        db_path = args.db or default_db_path()
        conn = connect_readonly(db_path)
        try:
            candidates = read_candidates_file(args.candidates_file) if args.candidates_file else read_candidates(conn)
            vix = read_vix(conn)
            exclusions, ex_sha = read_exclusions(args.exclude_file)
            symbols = sorted((set(candidates) - exclusions) | {CALENDAR_SYMBOL})
            fundamentals = read_fundamentals(conn, symbols) if args.study == "l3" else {}
        finally:
            conn.close()
        try:
            data = load_bars(symbols, args.start, args.end, fetch, args.bars_cache, match_end=end_given,
                             force=args.force, job_name=f"lab_backtest:{args.study}")
        except BarsUnavailable as exc:
            print(f"lab backtest: {exc}; nothing built, retried next pass", file=sys.stderr)
            from data.eod_bar_store import EXIT_REFUSED

            return EXIT_REFUSED if exc.refused else 1
        asked, args.end = args.end, data.get("end") or args.end
        if args.coverage_only and end_given and args.study in WAVE3_INPUT_FLOORS and args.end < asked:
            from shared.market_hours import is_nyse_trading_day

            # The read asks for the same end later, when the store has that session: it would
            # never match a coverage frozen without it.
            if is_nyse_trading_day(date.fromisoformat(asked)) is not False:
                wave3_refused([f"bars end {args.end}, before the last session asked for ({asked})"])
                return FREEZE_REFUSED_EXIT
        if pins is not None and wave3_refused(wave3_pin_problems(args.study, pins, end=args.end)):
            return FREEZE_REFUSED_EXIT
        if cost_model is None:
            from execution.cost_model import TieredCostModel

            cost_model = TieredCostModel()
        gate = None
        if not args.no_gate:
            reports_dir = output_dir / "lab_studies" / "harness"

            # SPY's daily return (the calendar series every run loads): the
            # relative drawdown leg's benchmark. Missing SPY -> None -> only the
            # absolute leg counts (fail closed).
            adj = data.get("adj_close")
            spy_ret = (adj[CALENDAR_SYMBOL].dropna().pct_change().dropna()
                       if isinstance(adj, pd.DataFrame) and CALENDAR_SYMBOL in adj.columns else None)

            def gate(book, start):  # noqa: E306
                return gate_book(book, start, args.study, reports_dir, harness_cls=harness_cls,
                                 benchmark=spy_ret)
        if args.study == "l1":
            report = run_l1(data, vix, exclusions, ex_sha, cost_model,
                            n_draws=args.n_draws, gate=gate,
                            ew_universe=price_universe(data, exclusions, ex_sha), guard_start=guard_start)
        elif args.study == "l2":
            u = l2_universe(data, exclusions, ex_sha)
            conn = connect_readonly(db_path)
            try:
                l2_fund = read_l2_fundamentals(conn, u["members"])
            finally:
                conn.close()
            frames = load_symbol_cache(u["members"], facts_fetch or edgar_fetch_l2_facts, args.facts_cache,
                                       kind=L2_FACTS_KIND, as_of=args.end, keep=lambda v: v is not None)
            report = run_l2(data, u, frames, l2_fund,
                            sector_of if sector_of is not None else l2_sector_map(), cost_model,
                            n_draws=args.n_draws, gate=None if args.coverage_only else gate,
                            coverage_only=args.coverage_only, peer_groups_fn=peer_groups_fn,
                            ew_universe=None if args.coverage_only else price_universe(data, exclusions, ex_sha),
                            guard_start=guard_start,
                            record_fits=(lambda built: l2_record_fits_for_read(built, bars_end=args.end))
                            if args.freeze and not args.coverage_only else None)
        elif args.study == "l7":
            u = price_universe(data, exclusions, ex_sha)
            events = load_symbol_cache(u["members"], events_fetch or fmp_fetch_events, args.events_cache,
                                       kind="fmp_earnings_rows", as_of=args.end,
                                       keep=lambda rows: rows is not None)
            fetch_block = {"events": fetch_failures(events, u["members"])}
            if args.freeze and _refuse_freeze(args.study, fetch_block, args.json):
                return FREEZE_REFUSED_EXIT
            if args.coverage_only:
                report = run_l7_coverage(data, u, events)
            else:
                report = run_l7(data, u, events, cost_model, n_draws=args.n_draws, gate=gate,
                                guard_start=guard_start)
        elif args.study == "l13":
            u = price_universe(data, exclusions, ex_sha)
            loaded = load_l13_events(u["members"], args.end, fetch=events_fetch, cache=args.events_cache,
                                     store=args.events_store, force=args.force)
            events = loaded["rows"]
            fetch_block = {"events": fetch_failures(events, u["members"]), "events_sources": loaded["stats"]}
            if args.freeze and _refuse_freeze(args.study, fetch_block, args.json):
                return FREEZE_REFUSED_EXIT
            if args.coverage_only:
                report = run_l13_coverage(data, u, events)
            else:
                report = run_l13(data, u, events, cost_model, n_draws=args.n_draws, gate=gate,
                                 guard_start=guard_start)
        elif args.study == "l14":
            u = price_universe(data, exclusions, ex_sha)
            sectors = sector_of if sector_of is not None else default_sector_map()
            sector_map = sector_map_record(sectors, injected=sector_of is not None)
            if wave3_refused(wave3_input_problems(data, u, args.start, sector_map=sector_map, study="l14",
                                                  sector_of=sectors)) or wave3_departs(run_l14, sectors):
                return FREEZE_REFUSED_EXIT
            report = run_l14(data, u, sectors, cost_model, n_draws=args.n_draws, gate=gate,
                             coverage_only=args.coverage_only, guard_start=guard_start)
            report["sector_map"] = sector_map
        elif args.study == "l15":
            u = price_universe(data, exclusions, ex_sha)
            if wave3_refused(released_symbol_problems(released, u["members"], args.events_cache, args.end,
                                                      EVENTS_CACHE_KIND)):
                return FREEZE_REFUSED_EXIT
            loaded = load_l13_events([s for s in u["members"] if s not in released], args.end, fetch=events_fetch,
                                     cache=args.events_cache, store=args.events_store, force=args.force,
                                     study="l15", peer_cache=args.events_peer_cache)
            loaded["rows"].update({s: [] for s in released})
            fetch_block = {"events": fetch_failures(loaded["rows"], u["members"]), "events_sources": loaded["stats"]}
            if args.freeze and _refuse_freeze(args.study, fetch_block, args.json):
                return FREEZE_REFUSED_EXIT
            if wave3_refused(wave3_input_problems(data, u, args.start, {"events": fetch_block["events"]},
                                                  loaded["rows"], study="l15"), loaded) \
                    or wave3_departs(run_l15, loaded["rows"]):
                return FREEZE_REFUSED_EXIT
            report = run_l15(data, u, loaded["rows"], cost_model, n_draws=args.n_draws, gate=gate,
                             coverage_only=args.coverage_only, guard_start=guard_start)
        elif args.study == "l16":
            u = price_universe(data, exclusions, ex_sha)
            if wave3_refused(released_symbol_problems(released, u["members"], args.dividends_cache, args.end,
                                                      DIVIDENDS_CACHE_KIND)):
                return FREEZE_REFUSED_EXIT
            loaded = load_l16_dividends([s for s in u["members"] if s not in released], args.end,
                                        fetch=dividends_fetch, cache=args.dividends_cache, force=args.force)
            loaded["rows"].update({s: [] for s in released})
            fetch_block = {"dividends": fetch_failures(loaded["rows"], u["members"]),
                           "dividends_sources": loaded["stats"]}
            if args.freeze and _refuse_freeze(args.study, fetch_block, args.json):
                return FREEZE_REFUSED_EXIT
            if wave3_refused(wave3_input_problems(data, u, args.start, {"dividends": fetch_block["dividends"]},
                                                  loaded["rows"], study="l16"), loaded) \
                    or wave3_departs(run_l16, loaded["rows"]):
                return FREEZE_REFUSED_EXIT
            report = run_l16(data, u, loaded["rows"], cost_model, n_draws=args.n_draws, gate=gate,
                             coverage_only=args.coverage_only, guard_start=guard_start)
        elif args.study == "l10":
            u = l10_universe(data, exclusions, ex_sha)
            report = run_l10_coverage(lab_insider.read_export(args.insider_export), u,
                                      export_sha256=export_sha,
                                      sha256_verified=args.insider_export_sha256 is not None,
                                      export_path=str(args.insider_export))
        elif args.study == "l11":
            u = l11_universe(data, exclusions, ex_sha)
            facts = load_symbol_cache(u["members"], value_facts_fetch or edgar_fetch_issuance_facts,
                                      args.facts_cache, kind="edgar_l11_issuance_facts", as_of=args.end,
                                      keep=bool)
            fetch_block = {"facts": fetch_failures(facts, u["members"])}
            if args.freeze and _refuse_freeze(args.study, fetch_block, args.json):
                return FREEZE_REFUSED_EXIT
            sectors = sector_of if sector_of is not None else default_sector_map()
            if args.coverage_only:
                report = run_l11_coverage(data, u, facts, sectors, peer_groups_fn=peer_groups_fn)
            else:
                report = run_l11(data, u, price_universe(data, exclusions, ex_sha), facts, sectors, cost_model,
                                 n_draws=args.n_draws, gate=gate, peer_groups_fn=peer_groups_fn,
                                 guard_start=guard_start)
                report["sector_map"] = sector_map_record(sectors, injected=sector_of is not None)
        elif args.study == "l8":
            u = l8_universe(data, exclusions, ex_sha)
            facts = load_symbol_cache(u["members"], value_facts_fetch or edgar_fetch_value_facts,
                                      args.facts_cache, kind=L8_FACTS_KIND, as_of=args.end,
                                      keep=bool)
            fetch_block = {"facts": fetch_failures(facts, u["members"])}
            if args.freeze and _refuse_freeze(args.study, fetch_block, args.json):
                return FREEZE_REFUSED_EXIT
            sectors = sector_of if sector_of is not None else default_sector_map()
            if args.freeze:
                # 2026-12-02: the PIT check gates the freeze, before any book or gate is computed.
                pit_report = run_l8_coverage(data, u, facts, sectors, peer_groups_fn=peer_groups_fn)
                pit_code = _refuse_freeze_pit(args.study, pit_report.get("pit_check"), args.json,
                                              accept_coverage=args.accept_pit_coverage,
                                              check_by_year=pit_report.get("share_check_by_year"))
                if pit_code is not None:
                    return pit_code
            if args.coverage_only:
                report = run_l8_coverage(data, u, facts, sectors, peer_groups_fn=peer_groups_fn)
            else:
                report = run_l8(data, u, price_universe(data, exclusions, ex_sha), facts, sectors,
                                cost_model, n_draws=args.n_draws, gate=gate, peer_groups_fn=peer_groups_fn,
                                guard_start=guard_start)
        elif args.study == "l9":
            u = price_universe(data, exclusions, ex_sha)
            group_windows = lottery_group_windows(output_dir)
            if args.lottery_window_for is not None:
                group_windows = [w for w in group_windows if w["group"] == args.lottery_window_for]
                if not group_windows:
                    print(f"{args.lottery_window_for} has no frozen read, so it has no window yet",
                          file=sys.stderr)
                    return 1
            # Guard B needs only the window's e_t distribution, never a gate
            # verdict, so a --lottery-window-for run gates nothing (batch review #9).
            report = run_lottery_study(data, u, cost_model,
                                       gate=None if (args.coverage_only or args.lottery_window_for) else gate,
                                       coverage_only=args.coverage_only,
                                       group_windows=group_windows,
                                       only_group_windows=args.lottery_window_for is not None)
        elif args.study == "l4":
            # Its ten ETFs come through the FMP bar store like the stock bars
            # (fetch=None in production; never a direct FMP call), as their own job.
            try:
                etf = load_bars(list(lab_etf_trend.L4_BAR_SYMBOLS), args.start, args.end, fetch,
                                args.etf_bars_cache, match_end=end_given, force=args.force,
                                job_name="lab_backtest:l4_etf")
            except BarsUnavailable as exc:
                print(f"lab backtest: L4 ETF bars: {exc}; nothing built, retried next pass", file=sys.stderr)
                from data.eod_bar_store import EXIT_REFUSED

                return EXIT_REFUSED if exc.refused else 1
            report = run_l4(data, etf, cost_model, n_draws=args.n_draws,
                            gate=None if args.coverage_only else gate, coverage_only=args.coverage_only,
                            ew_universe=None if args.coverage_only else price_universe(data, exclusions, ex_sha),
                            guard_start=guard_start)
        elif args.study == "l12":
            u = price_universe(data, exclusions, ex_sha)
            report = run_l12(data, u, cost_model, n_draws=args.n_draws,
                             gate=None if args.coverage_only else gate,
                             coverage_only=args.coverage_only, guard_start=guard_start)
        elif args.study == "l17":
            u = price_universe(data, exclusions, ex_sha)
            report = run_l17(data, u, cost_model, n_draws=args.n_draws,
                             gate=None if args.coverage_only else gate,
                             coverage_only=args.coverage_only, guard_start=guard_start)
        elif args.study in WAVE5_RECIPES:
            u = price_universe(data, exclusions, ex_sha)
            facts, sector_map = None, None
            w5 = Wave5Inputs()
            if WAVE5_RECIPES[args.study].by_sector:
                if wave3_refused(released_symbol_problems(released, u["members"], args.facts_cache, args.end,
                                                          WAVE5_FACTS_KIND, dict)):
                    return FREEZE_REFUSED_EXIT
                facts = load_symbol_cache([s for s in u["members"] if s not in released],
                                          wave5_facts_fetch(value_facts_fetch or edgar_fetch_wave5_facts,
                                                            args.facts_peer_cache, args.end), args.facts_cache,
                                          kind=WAVE5_FACTS_KIND, as_of=args.end, keep=lambda v: v is not None)
                facts.update({s: {} for s in released})
                fetch_block = {"facts": fetch_failures(facts, u["members"])}
                if args.freeze and _refuse_freeze(args.study, fetch_block, args.json):
                    return FREEZE_REFUSED_EXIT
                w5.facts, w5.sector_of = facts, sector_of if sector_of is not None else l2_sector_map()
                sector_map = sector_map_record(w5.sector_of, injected=sector_of is not None,
                                               supplement=L2_SECTOR_SUPPLEMENT_CSV)
            unit_check = None
            if args.study == "l19":
                unit_check = lab_volume_trend.volume_unit_check(data["raw_volume"], data["raw_close"], data["adj_close"])
                if wave3_refused(l19_volume_problems(unit_check)):
                    return FREEZE_REFUSED_EXIT
            run = partial(run_wave5, args.study)
            if wave3_refused(wave3_input_problems(data, u, args.start, fetch_block, facts, sector_map,
                                                  study=args.study), {"rows": facts or {}}):
                return FREEZE_REFUSED_EXIT
            if (args.coverage_only or args.freeze) and wave3_refused(  # counts only; the schedules are kept in w5
                    wave5_error_problems(run(data, u, w5, cost_model, coverage_only=True)), {"rows": facts or {}}):
                return FREEZE_REFUSED_EXIT
            if wave3_departs(run, w5):
                return FREEZE_REFUSED_EXIT
            report = run(data, u, w5, cost_model, n_draws=args.n_draws, gate=gate,
                         coverage_only=args.coverage_only, guard_start=guard_start)
            if sector_map is not None:
                report["sector_map"] = sector_map
            if unit_check is not None:
                report["volume_unit_check"] = unit_check
        elif args.study in PRICE_STUDIES:
            u = price_universe(data, exclusions, ex_sha)
            report = run_price_study(args.study, data, u, cost_model, n_draws=args.n_draws,
                                     gate=None if args.coverage_only else gate,
                                     coverage_only=args.coverage_only, guard_start=guard_start)
        else:
            u = l3_universe(data, exclusions, ex_sha)
            facts = load_edgar_facts(u["members"], facts_fetch or edgar_fetch_facts, args.facts_cache,
                                     as_of=args.end)
            report = run_l3(data, u, facts, fundamentals,
                            sector_of if sector_of is not None else default_sector_map(), cost_model,
                            n_draws=args.n_draws, gate=None if args.coverage_only else gate,
                            coverage_only=args.coverage_only, peer_groups_fn=peer_groups_fn,
                            ew_universe=None if args.coverage_only else price_universe(data, exclusions, ex_sha),
                            guard_start=guard_start)
            report["l3_inputs"] = {
                "edgar_symbols_with_rows": int(sum(1 for f in facts.values() if f is not None and not f.empty)),
                "fundamentals_symbols": int(len(fundamentals)),
            }
        if fetch_block is not None:
            report["fetch"] = fetch_block
        if args.study in RELEASABLE_STUDIES:
            report["released_failed_symbols"] = released
        report["data"] = {
            "start": args.start,
            "end": args.end,
            "symbols_requested": data["requested"],
            "symbols_with_return_bars": data["fetched_returns"],
            "symbols_with_universe_bars": data["fetched_universe"],
            "vix_days": int(len(vix)),
            # PR 2b: which store state the read was built on (None for an injected fetcher).
            "manifest_sha": data.get("manifest_sha"),
            "epoch_sha": data.get("epoch_sha"),
            "candidates_source": str(args.candidates_file) if args.candidates_file else "price_bars",
            "survivorship": "candidates are symbols that exist today; see lab_README.md rule 1",
        }
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 -- top-level CLI error
        from data.fmp_usage import NotAdmitted

        if isinstance(exc, NotAdmitted):
            print(f"FMP job not admitted; nothing fetched or written: {exc}", file=sys.stderr)
            return exc.exit_code
        logger.error("lab backtest failed: %s", exc, exc_info=True)
        print(f"lab backtest failed: {exc}", file=sys.stderr)
        return 1

    if not report.get("coverage_only") and lab_guards.family_of(report.get("study")) is not None:
        # lab_README.md guard (2026-11-25): Holm is re-run whenever a read is
        # frozen and kept with it; both guards are printed beside every read.
        try:
            report["guards"] = lab_guards.guard_report(output_dir, current=(report["study"], report))
        except Exception as exc:  # noqa: BLE001 -- a guard problem never hides the read
            report["guards"] = {"error": str(exc)}
    if args.freeze and not report.get("coverage_only"):
        # Freeze safety (2026-12-21): a wave-2 or wave-3 read is checked before it is printed or frozen;
        # a refusal prints only the reasons, never the read.
        refused = _refuse_freeze_wave2(args.study, report, args.json, args.released_short_rebalances)
        if refused is not None:
            return refused
    if args.json:
        print(json.dumps(_jsonable(report), indent=2, sort_keys=True))
    else:
        print("\n".join(summary_lines(report)))
    if report.get("coverage_only"):
        if args.coverage_table is not None:
            write_share_check_table(report, args.coverage_table)
            print(f"Share check by year written to {args.coverage_table}", file=sys.stderr)
        return 2 if report["universe"]["short_rebalances"] > 0 else 0
    if args.freeze:
        try:
            print(f"Frozen read saved to {freeze(report, frozen_path)}")
        except FileExistsError:
            # Another run froze it while this one computed: that file stands and
            # this run's result is discarded, never written over it (lr033).
            print(f"{frozen_path} was frozen by another run while this one computed; this run's "
                  "result was discarded and the frozen read is unchanged.", file=sys.stderr)
            return 0
    gate_problem = any(not g.get("deployable") for g in (report.get("gate") or {}).values()
                       if isinstance(g, dict))
    short = report["universe"]["short_rebalances"] > 0
    return 2 if (gate_problem or short) else 0


if __name__ == "__main__":
    from scripts._bootstrap import bootstrap

    bootstrap()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    raise SystemExit(main())
