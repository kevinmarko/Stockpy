"""The paper lab's nightly read scheduler (operator decision, 2026-11-27:
"Auto-run and push"; plan ``.claude/study_automation_implementation_plan.md`` B).

Each pass, for every lab group that has code, in order (after step 5, which goes first):

1. **Coverage first.** A group with a ``--coverage-only`` pass and no frozen
   coverage runs it and freezes the output, write-once, to
   ``OUTPUT_DIR/lab_studies/<study>_coverage.json``. No return is computed.
   A coverage short of the 500-name universe holds the read for the operator
   (``--release-short <study>``): it is never read automatically. The
   operator can also hold any read by hand (``--hold <study>``, lifted with
   ``--unhold <study>``), e.g. during L2's cooling week.
2. **The read**, once the coverage has been frozen for at least
   ``settings.LAB_COVERAGE_COOLING_DAYS`` (default 0: the same pass). It runs
   ``scripts/lab_backtest.py --freeze`` exactly once; a frozen read is never
   re-run or rewritten. A study whose return books are not built waits (none
   since lab plan PR 4 built L7's and L8's). The guard-log line that fixes the
   group's read date is written in the pass that froze the read, before and
   independent of L9's window for it.
3. **L9's window for that group**, written once to
   ``lab_studies/l9_windows/<study>.json`` with the same universe and end date,
   so guard B (beat the lottery) is available whatever order the reads happen
   in (``docs/experiments/l9_random_lottery.md`` item 14).
4. **Both guards** (Holm, m = 8, and beat the lottery) recomputed from every
   frozen file and appended to ``lab_studies/lab_guards_log.jsonl`` (never
   rewritten), then a push (``alerting.notify``) and a draft dated note
   ``lab_studies/<study>_note.md`` for the agent to commit.

L9's own benchmark read is frozen once every group that can read has.

5. **The paper-lab sleeve stage** (``scripts/lab_sleeve_build.py``, lab plan C1
   PR 1): runs **before** steps 1 to 4, so a slow read never costs the sleeves
   their marks (an unmarked sleeve places no orders), and once more after them
   when a read froze in this pass. It covers eligibility on the gate only,
   target books on signal nights, dated universe snapshots, the replay twin and
   the marks, then the three safety stops (PR 2; a pause is pushed at high priority). It places no order.
6. **The F1/F2 live shadows** (:meth:`Scheduler.run_shadow_stages`, from
   2027-01-01): forecasts and price bands recorded ahead of their outcomes, in
   their own database. Measurement only.

Every run uses one universe and one end date per group: the candidate list is
snapshot once to ``lab_studies/lab_candidates.txt`` (write-once), and the end
is the last NYSE session before the pass's ET date (never a forming bar). Bars
come from the FMP bar store (``data/eod_bar_store.py``, PR 2b; the pass runs
at 02:30 ET, inside the bulk hours its admitted job needs): an incomplete
manifest fails the run (exit 75 or 1), which is retried next pass. The
per-family bar snapshots and the end-keyed facts caches live under
``LOCAL_DATA_ROOT/lab_caches/scheduler``; every group's end-keyed caches are pruned
to the newest few at the end of each pass (the one a coverage record's ``end``
names is always kept, and an unreadable record deletes nothing of its group). That
file also gets a ``.keep`` mark beside it (``lab_files.keep_dated_cache``), so a run
on another ``OUTPUT_DIR`` that shares the cache folder keeps it too. Every pass but a
dry run writes marks: at the coverage freeze (no record is frozen if a mark cannot be
written), at pass start for every record already there, and before pruning. (The
sleeve builder run on its own marks L7 only when it reaches L7's rows.) With
``--output-dir`` and no ``--cache-dir`` nothing is pruned, here or by the sleeve
stage, since the shared cache may hold files that output dir's records cannot name;
marks are still written.

Nothing here is adopted, ordered or sized: the reads write files under
``OUTPUT_DIR/lab_studies`` only, and the sleeve stage writes files under
``OUTPUT_DIR/lab_sleeves`` and its two record tables in the separate paper-lab
database. No real money, no Robinhood, no queue, no credentials, no ``.env``.

Usage::

    python -m scripts.lab_scheduler [--dry-run] [--json] [--release-short l5] [--release-pit-coverage l8]
    python -m scripts.lab_scheduler --hold l2 --reason "1990s B/M thin"   # stop a read
    python -m scripts.lab_scheduler --unhold l2                           # let it run
    python -m scripts.lab_scheduler --release-failed l15 --symbols AAA,BBB --reason "..."
    python -m scripts.lab_scheduler --release-refused l14                 # try a repeated refusal again
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import io
import json
import logging
import os
import re
import shutil
import subprocess  # nosec B404 -- two bounded, fixed git reads (code_revision)
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from execution import lab_files  # noqa: E402
from scripts import lab_backtest as bt  # noqa: E402
from scripts import lab_guards  # noqa: E402
from execution.lab_files import replace_atomic  # noqa: E402

logger = logging.getLogger("lab_scheduler")

#: Groups the scheduler drives, in the order a pass visits them.
GROUP_ORDER: Tuple[str, ...] = ("l1", "l3", "l5", "l6", "l7", "l8")
LOTTERY = "l9"

#: Which bars cache each study shares (same symbols, same start -> same bars).
BARS_FAMILY = {"l1": "from2005", "l5": "from2005", "l6": "from2005", "l9": "from2005",
               "l3": "from2009", "l8": "from2009", "l7": "from2004"}
#: Extra per-study caches: (lab_backtest flag, cache name).
EXTRA_CACHES = {"l3": ("--facts-cache", "l3_facts"), "l8": ("--facts-cache", "l8_facts_v2"),
                "l7": ("--events-cache", "l7_events")}
#: Further per-study caches beyond EXTRA_CACHES: (flag, cache name) pairs.
MORE_CACHES: Dict[str, Tuple[Tuple[str, str], ...]] = {}

# --- L4 (ETF trend vs 60/40; operator OK 2026-11-30), appended so the entries
# above stay untouched. Its stock bars (guard B's equal-weight book) are the
# from2005 cache L1, L5 and L6 share; its ten ETFs have their own cache, the
# name scripts/lab_sleeve_build.py's l4 family reads too.
GROUP_ORDER += ("l4",)
BARS_FAMILY["l4"] = "from2005"
#: Extra bars snapshots: (lab_backtest flag, snapshot family). Like ``--bars-cache``
#: these are the FMP bar store's one-per-family snapshot (PR 2b), not a dated
#: cache, so the sleeve builder's l4 family reads the same file.
SNAPSHOT_CACHES: Dict[str, Tuple[str, str]] = {"l4": ("--etf-bars-cache", "l4_etf")}
# --- end L4

# --- L2 (ML ranker; operator OK 2026-11-30), appended so the entries above stay
# untouched. Its bars are the from2009 cache L3 and L8 share; its strict EDGAR
# ratio frames have their own cache (never L3's file).
GROUP_ORDER += ("l2",)
BARS_FAMILY["l2"] = "from2009"
EXTRA_CACHES["l2"] = ("--facts-cache", "l2_facts_v2")
#: Per-study cooling days between a frozen coverage and its read, on top of
#: the global ``LAB_COVERAGE_COOLING_DAYS`` (the larger of the two applies).
#: L2: 7 calendar days, so the operator can read its coverage push first
#: (docs/experiments/l2_ml_ranker.md, amendment item 3). Every other group: none.
STUDY_COOLING_DAYS = {"l2": 7}
# --- end L2

# --- L12 (residual momentum vs L1's raw rule; operator OK to build 2026-12-21), appended so the
# entries above stay untouched. Wave 2, backtest only: the read is frozen like any group's, but L12
# is outside L9's 20-strategy lottery and the m = 8 Holm family, so the scheduler neither waits for
# it before L9's read nor asks L9 for a window (its Holm m = 3 and 200-draw guards come from lab_guards).
# Prices only, so it shares the from2005 bars snapshot with L1, L5 and L6.
GROUP_ORDER += ("l12",)
BARS_FAMILY["l12"] = "from2005"
# --- end L12

# --- L11 (net share issuance; operator go-ahead 2026-12-21, l11_net_issuance.md), appended so
# the entries above stay untouched. Its bars are the from2005 snapshot its coverage pass used;
# its trimmed EDGAR share counts have their own dated cache (never L3's or L8's file). It is in
# wave 2's Holm family (lab_guards.WAVE2_GROUP_FILES): its guard B is the 200-draw lottery its
# read carries, so it never needs L9's window, and L9's read never waits for it.
GROUP_ORDER += ("l11",)
BARS_FAMILY["l11"] = "from2005"
EXTRA_CACHES["l11"] = ("--facts-cache", "l11_facts")
# --- end L11

# --- L13 (announcement-return drift, an L7 replication; operator OK to build 2026-12-21), appended so
# the entries above stay untouched. Wave 2, backtest only (no sleeve), handled like L11 and L12: no L9
# window, its wave-2 report rides beside each guards-log line, and guard B is the 200-draw lottery its
# read carries. Bars: L7's from2004 family. Events: the same FMP /earnings rows as L7, taken first from
# the sleeve builder's reuse store (l7_events_store.json, read only, through lab_events.l7_reuse_plan),
# the rest fetched inside an admitted FMP job (a refusal exits 75: no freeze, retried next pass) into
# L13's own dated cache (l13_events_<end>.pkl). L7's and the sleeve builder's files are never written.
GROUP_ORDER += ("l13",)
BARS_FAMILY["l13"] = "from2004"
EXTRA_CACHES["l13"] = ("--events-cache", "l13_events")
#: Undated per-study inputs in the cache folder: (lab_backtest flag, file name), passed as is.
STORE_FILES: Dict[str, Tuple[Tuple[str, str], ...]] = {"l13": (("--events-store", "l7_events_store.json"),)}
# --- end L13

# --- Wave 3 (L14 to L16; registered and approved for building 2026-12-21), appended so the entries above
# stay untouched: after wave 2, backtest only (no sleeve), handled like wave 2 (no L9 window, own Holm
# family, the 200-draw lottery carried in the read), plus the permanent STOP (Scheduler.stopped).
# Bars: L7's from2004 family for all three. The registered windows can start on 2005-01-01 with no warm-up
# inside them, and the 60-session universe rule needs the bars before that; no family starts earlier and
# nothing new is downloaded. L15's 400 days of reports and L16's 24 months of ex-dates come from the FMP
# rows, not the bars.
# L15's /earnings rows are L13's: L13's dated cache (same end only) and the sleeve builder's reuse store
# are read, never written; what is left is fetched inside an admitted job into L15's own dated cache.
# L16: one admitted /dividends job into its own dated cache. A refused job exits 75: retried next pass.
GROUP_ORDER += ("l14", "l15", "l16")
BARS_FAMILY.update({"l14": "from2004", "l15": "from2004", "l16": "from2004"})
EXTRA_CACHES["l15"] = ("--events-cache", "l15_events")
MORE_CACHES["l15"] = (("--events-peer-cache", "l13_events"),)
STORE_FILES["l15"] = (("--events-store", "l7_events_store.json"),)
EXTRA_CACHES["l16"] = ("--dividends-cache", "l16_dividends")
# --- end wave 3

# --- L17 (losers kept until they recover vs L5's rule; registered 2026-12-23), appended so the entries
# above stay untouched. Prices only, on the from2005 snapshot L5 uses. Its own guard family with the
# 200-draw lottery carried in the read, so no L9 window and no wait for L9. It has a live sleeve.
GROUP_ORDER += ("l17",)
BARS_FAMILY["l17"] = "from2005"
# --- end L17

# --- Wave 5 (L18 to L20; registered and approved for building 2026-12-26), appended so the entries above stay
# untouched: last in the order, backtest only (no sleeve), handled like wave 3 (own Holm family, the 200-draw
# lottery carried in the read, the permanent STOP). All on the from2005 snapshot. L18 and L20 read the same
# trimmed EDGAR facts, each in its own dated cache; L20 copies what L18's holds for the same end (as L15 does
# from L13's), so a name is fetched once. One shared file would let one group's fetch undo the other's release.
GROUP_ORDER += ("l18", "l19", "l20")
BARS_FAMILY.update({"l18": "from2005", "l19": "from2005", "l20": "from2005"})
EXTRA_CACHES.update({"l18": ("--facts-cache", "l18_facts_v2"), "l20": ("--facts-cache", "l20_facts_v2")})
MORE_CACHES["l20"] = (("--facts-peer-cache", "l18_facts_v2"),)
# --- end wave 5

#: The F1/F2 live shadows as (module, function). F2 (seconds) and F1's bar
#: top-up go first: behind a long read they could miss the 04:00 ET bulk-job
#: cut or the 09:30 open. F1's fits (up to an hour) wait for the sleeves.
SHADOWS_EARLY = (("forecasting.forecast_band_shadow", "scheduler_stage"), ("validation.lab_vol_shadow", "prepare"))
SHADOWS_LATE = (("validation.lab_vol_shadow", "scheduler_stage"),)
#: The live groups' fidelity reads: right after the sleeve stage, while the ledger is still the marked session's book.
PAPER_READS = (("scripts.lab_paper_read", "scheduler_stage"), ("scripts.paper_study_reads", "scheduler_stage"))


def may_prune_caches(output_dir_arg: Optional[Path], cache_dir_arg: Optional[Path]) -> bool:
    """Whether a CLI run may prune its cache dir, from the raw ``--output-dir`` and ``--cache-dir``: not
    with ``--output-dir`` alone, whose coverage records say nothing about the shared default cache. An
    ``OUTPUT_DIR`` set by env or ``.env`` is not seen here; the caches' ``.keep`` marks cover that."""
    return output_dir_arg is None or cache_dir_arg is not None


def dated_stems(study: str) -> List[str]:
    """The stems of ``study``'s own end-keyed caches (``<stem>_<end>.pkl``): those it marks and
    prunes. One that another group owns (L15 reads L13's) is left to that group."""
    others = {name for other, (_, name) in EXTRA_CACHES.items() if other != study}
    stems = [name for _, name in MORE_CACHES.get(study, ()) if name not in others]
    if study in EXTRA_CACHES:
        stems.append(EXTRA_CACHES[study][1])
    return stems


def carries_own_lottery(study: str) -> bool:
    """Whether ``study`` is in a family whose reads carry their own 200-draw lottery
    (``lab_guards.OWN_LOTTERY_FAMILIES``: waves 2 to 5). Such a study needs no L9 window
    or start, takes ``--release-short`` into its pre-freeze check, and has its own
    family's report beside each guards-log line."""
    return lab_guards.carries_own_lottery(bt.STUDY_FILES.get(study))

LOG_FILE = "lab_guards_log.jsonl"
CANDIDATES_FILE = "lab_candidates.txt"
EXCLUSIONS_FILE = "lab_exclusions.txt"
RELEASES_FILE = lab_guards.RELEASES_FILE
#: The operator's ``--release-failed`` record: ``{study: {end, symbols, log}}``. The names count
#: as having no vendor rows in that group's coverage pass for that ``end``, and in its read.
FAILED_RELEASES_FILE = "lab_scheduler_failed_releases.json"
#: Groups whose coverage pass needs one vendor fetch a name, so a name can fail for good.
FAILED_RELEASE_STUDIES: Tuple[str, ...] = bt.RELEASABLE_STUDIES
#: A read refused this many passes in a row for the same reasons, on the same end, code and
#: inputs, is not run again (own-lottery families only: each run rebuilds 200 books).
REFUSALS_BEFORE_HOLD = 2
#: The last real pass's record (``OUTPUT_DIR/lab_studies/lab_scheduler_last_pass.json``):
#: ``{started_at, finished_at, exit_code, events}``, read by ``pilots/testing_health.py``.
#: Not written by a dry run, an operator command (``--release-short``) or a pass that found the lock held.
LAST_PASS_FILE = "lab_scheduler_last_pass.json"
#: Studies the operator has held (``--hold <study>``): the coverage still
#: freezes, the read waits until ``--unhold <study>``. Mainly for L2's cooling
#: week (its amendment item 3): looking at the coverage is only useful if a bad
#: one can be stopped before the read freezes.
HOLDS_FILE = "lab_scheduler_holds.json"

Runner = Callable[[Sequence[str]], int]
Notifier = Callable[[str, str, str], Any]


def file_name(study: str) -> str:
    return bt.STUDY_FILES[study]


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def pinned_end(now_utc: datetime) -> date:
    """The last NYSE session strictly before the ET date of ``now_utc``: its
    bar is final whatever time the pass runs. Raises when the holiday
    calendar is unavailable (fail closed: no read on a guessed calendar)."""
    from shared.market_hours import et_session_date, is_nyse_trading_day

    d = et_session_date(now_utc) - timedelta(days=1)
    for _ in range(15):
        ok = is_nyse_trading_day(d)
        if ok is None:
            raise RuntimeError("the NYSE holiday calendar is unavailable; no end date can be pinned")
        if ok:
            return d
        d -= timedelta(days=1)
    raise RuntimeError("no NYSE session in the 15 days before the pass")


def write_once(path: Path, text: str) -> bool:
    """Create ``path`` with ``text``, atomically; False (and nothing written)
    if it exists. The text goes to a temp file first and is hard-linked into
    place, which fails if ``path`` exists, so a crash or a full disk never
    leaves a partial "frozen" file behind (batch review #9)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        return False
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.link(tmp, path)
        except FileExistsError:
            return False
        return True
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def _read_json_object(path: Path) -> Dict[str, Any]:
    """A small state file's object; ``{}`` when it is missing or unreadable (logged)."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("%s unreadable (%s)", path, exc)
        return {}


def code_revision() -> Optional[str]:
    """The checkout's commit plus a hash of its uncommitted ``.py`` changes, or ``None`` when
    git cannot say (the caller then never treats two runs as the same code)."""
    def git(*args: str) -> bytes:
        return subprocess.run(  # nosec B603 B607 -- fixed argv, no shell
            ["git", "-C", str(bt.REPO_ROOT), *args], capture_output=True, timeout=20, check=True).stdout

    try:
        head = git("rev-parse", "HEAD").decode().strip()
        diff = git("diff", "HEAD", "--", "*.py")
    except Exception as exc:  # noqa: BLE001 -- unknown revision
        logger.warning("code revision unknown: %s", exc)
        return None
    return f"{head}+{hashlib.sha256(diff).hexdigest()[:12]}" if head else None


def parse_json_prefix(text: str) -> Optional[Dict[str, Any]]:
    """The JSON object ``lab_backtest --json`` printed first (a trailing
    "Frozen read saved to ..." line is ignored)."""
    t = text.lstrip()
    if not t.startswith("{"):
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(t)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


@dataclass
class Event:
    study: str
    kind: str          # coverage_frozen | read_frozen | guards | lottery_frozen | held | stopped | waiting | error
    detail: str
    path: Optional[str] = None
    push: bool = True

    def as_dict(self) -> Dict[str, Any]:
        return {"study": self.study, "kind": self.kind, "detail": self.detail, "path": self.path}


@dataclass
class Scheduler:
    output_dir: Path
    cache_dir: Path
    now_utc: datetime = field(default_factory=_now_utc)
    #: The wall clock, when ``now_utc`` is the real start of a pass (``main``);
    #: the sleeve builder's mark window needs it on a long pass. None otherwise.
    clock: Optional[Callable[[], datetime]] = None
    cooling_days: int = 0
    runner: Runner = bt.main
    notifier: Optional[Notifier] = None
    db: Optional[Path] = None
    exclude_file: Optional[Path] = None
    dry_run: bool = False
    candidates_reader: Optional[Callable[[], List[str]]] = None
    #: The paper-lab sleeve builder stage (``scripts/lab_sleeve_build.py``,
    #: lab plan C1 PR 1), run before the reads; None = the real one.
    sleeve_stage: Optional[Callable[["Scheduler"], List[Any]]] = None
    #: The running code's revision; ``None`` = unknown (a refused read is then always retried).
    revision: Callable[[], Optional[str]] = code_revision
    #: Off when the cache may serve another output dir's reads, whose needs this
    #: run's records cannot name; marks are still written.
    prune_caches: bool = True
    events: List[Event] = field(default_factory=list)

    # -- paths -----------------------------------------------------------
    @property
    def studies_dir(self) -> Path:
        return Path(self.output_dir) / "lab_studies"

    def coverage_path(self, study: str) -> Path:
        return lab_guards.coverage_path(self.output_dir, file_name(study))

    def read_path(self, study: str) -> Path:
        return lab_guards.frozen_path(self.output_dir, file_name(study))

    def window_path(self, study: str) -> Path:
        return lab_guards.lottery_window_path(self.output_dir, file_name(study))

    def note_path(self, study: str) -> Path:
        return self.studies_dir / f"{file_name(study)}_note.md"

    # -- inputs ----------------------------------------------------------
    def candidates_file(self) -> Path:
        """The universe every scheduled run uses, snapshot once."""
        path = self.studies_dir / CANDIDATES_FILE
        if path.exists():
            return path
        if self.candidates_reader is not None:
            names = self.candidates_reader()
        else:
            conn = bt.connect_readonly(self.db or bt.default_db_path())
            try:
                names = bt.read_candidates(conn)
            finally:
                conn.close()
        names = sorted({str(n).strip() for n in names if str(n).strip()})
        if not names:
            raise RuntimeError("no candidate symbols to snapshot")
        header = (f"# Lab universe candidates, snapshot {self.now_utc.date().isoformat()} by "
                  f"scripts/lab_scheduler.py; every scheduled read uses this list (write-once).\n")
        if not self.dry_run:
            write_once(path, header + "\n".join(names) + "\n")
        return path

    def exclusions_file(self) -> Path:
        """The exclusion list every scheduled run uses, copied once byte for
        byte (so its SHA-256 is the source's): an edit to the live file after
        a coverage freeze cannot change that study's universe (batch review #9)."""
        path = self.studies_dir / EXCLUSIONS_FILE
        if path.exists() or self.dry_run:
            return path
        source = Path(self.exclude_file or bt.DEFAULT_EXCLUDE_FILE)
        if not source.exists():
            raise FileNotFoundError(f"exclusion file {source} not found; nothing to snapshot")
        self.studies_dir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp")
        shutil.copyfile(source, tmp)
        try:
            os.link(tmp, path)
        except FileExistsError:
            pass
        finally:
            tmp.unlink(missing_ok=True)
        return path

    def releases(self) -> Dict[str, Any]:
        path = self.studies_dir / RELEASES_FILE
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except Exception as exc:  # noqa: BLE001 -- unreadable = no release (fail closed)
            logger.warning("releases file unreadable (%s): short coverages stay held", exc)
            return {}

    def operator_hold(self, study: str) -> Optional[str]:
        """The operator's hold on ``study`` (its reason), else None. An
        unreadable holds file holds every read (fail closed: a read that
        waits a night is retried; a read that freezes can never be undone)."""
        path = self.studies_dir / HOLDS_FILE
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except Exception as exc:  # noqa: BLE001
            logger.warning("holds file unreadable (%s): every read is held", exc)
            return f"the holds file is unreadable ({exc}); fix or remove {path}"
        if not isinstance(data, dict):
            return f"the holds file is not a JSON object; fix or remove {path}"
        if study not in data:
            return None
        entry = data.get(study) or {}
        return str(entry.get("reason") or "no reason given") if isinstance(entry, dict) else "no reason given"

    def argv(self, study: str, end: date, *extra: str) -> List[str]:
        e = end.isoformat()
        out = ["--study", study, "--end", e, "--json",
               "--candidates-file", str(self.candidates_file()),
               "--output-dir", str(self.output_dir),
               # PR 2b: the bars come from the FMP bar store; this is only its
               # snapshot (one per family, reused while the store's manifest is
               # unchanged), shared with the sleeve builder.
               "--bars-cache", str(Path(self.cache_dir) / f"{BARS_FAMILY[study]}_bars_snapshot.pkl")]
        if study in EXTRA_CACHES:
            flag, name = EXTRA_CACHES[study]
            out += [flag, str(Path(self.cache_dir) / f"{name}_{e}.pkl")]
        for flag, name in MORE_CACHES.get(study, ()):
            out += [flag, str(Path(self.cache_dir) / f"{name}_{e}.pkl")]
        if study in SNAPSHOT_CACHES:
            flag, family = SNAPSHOT_CACHES[study]
            out += [flag, str(Path(self.cache_dir) / f"{family}_bars_snapshot.pkl")]
        for flag, fname in STORE_FILES.get(study, ()):
            out += [flag, str(Path(self.cache_dir) / fname)]
        if self.db is not None:
            out += ["--db", str(self.db)]
        out += ["--exclude-file", str(self.exclusions_file())]
        return out + list(extra)

    def run(self, argv: Sequence[str]) -> Tuple[int, Optional[Dict[str, Any]], str]:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = self.runner(list(argv))
        out = buf.getvalue()
        return int(code), parse_json_prefix(out), out

    # -- events ----------------------------------------------------------
    def emit(self, ev: Event) -> None:
        self.events.append(ev)
        logger.info("%s %s: %s", ev.study, ev.kind, ev.detail)
        if ev.push and self.notifier is not None and not self.dry_run:
            prio = "high" if ev.kind in ("error", "held", "sleeves_paused", "fidelity_failed") else "default"
            msg = ev.detail + (f"\n{ev.path}" if ev.path else "")
            try:
                self.notifier(f"Lab {ev.study.upper()}: {ev.kind.replace('_', ' ')}", msg, prio)
            except Exception as exc:  # noqa: BLE001 -- a push never stops the pass
                logger.warning("push failed: %s", exc)

    # -- steps -----------------------------------------------------------
    def coverage_record(self, study: str) -> Optional[Dict[str, Any]]:
        path = self.coverage_path(study)
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def coverage_pending_path(self, study: str) -> Path:
        return coverage_pending_path(self.output_dir, study)

    def coverage_end(self, study: str) -> date:
        """The coverage pass's end: the one a refused pass with failed fetches pinned, so its
        retries fetch only what failed (the dated caches are named by the end), else
        :func:`pinned_end`."""
        text = _read_json_object(self.coverage_pending_path(study)).get("end")
        try:
            return date.fromisoformat(text) if text else pinned_end(self.now_utc)
        except (TypeError, ValueError):
            logger.warning("%s: the pinned end %r is not a date; pinning a new one", study, text)
            return pinned_end(self.now_utc)

    def log_coverage_refused(self, study: str, end: date, rep: Dict[str, Any]) -> None:
        """``lab_backtest`` refused a wave-3 coverage pass on broken inputs: keep which symbols
        failed (and on how many passes), and push once per distinct set of reasons (their
        numbers aside: a share that drifts is not news); every later pass logs it quietly.

        The end is pinned only while a fetch is missing. A complete download that cannot be
        used is in the dated cache of its end, so pinning that end would reuse it for good:
        the next pass takes its own end and asks the vendor again. The file goes when the
        coverage freezes."""
        path = self.coverage_pending_path(study)
        old = _read_json_object(path)
        reasons = sorted(str(r) for r in rep.get("reasons") or []) or ["no reason recorded"]
        failed = sorted(str(s) for s in rep.get("failed_symbols") or [])
        pin = bool(failed or rep.get("not_requested_symbols"))
        before = old.get("failed_symbols") if old.get("end") == end.isoformat() else None
        before = before if isinstance(before, dict) else {}
        key = hashlib.sha256(json.dumps([re.sub(r"[\d.,]+", "#", " ".join(reasons)), failed]).encode()).hexdigest()
        pushed = [str(k) for k in old.get("pushed") or []]
        replace_atomic(path, json.dumps({
            "study": file_name(study), "end": end.isoformat() if pin else None, "at": self.now_utc.isoformat(),
            "reasons": reasons, "failed_symbols": {s: int(before.get(s) or 0) + 1 for s in failed},
            "pushed": sorted({*pushed, key})}, indent=2, sort_keys=True))
        how = (f". If a name keeps failing: --release-failed {study} --symbols SYM[,SYM...]"
               if failed and study in FAILED_RELEASE_STUDIES else "")
        self.emit(Event(study, "error", push=key not in pushed, detail=(
            f"coverage refused (end {end}{', pinned' if pin else ''}): " + "; ".join(reasons) + f"; nothing frozen, retried next pass{how}")))

    def released_failed(self, study: str, end: date) -> List[str]:
        entry = _read_json_object(self.studies_dir / FAILED_RELEASES_FILE).get(study)
        if not isinstance(entry, dict) or entry.get("end") != end.isoformat():
            return []
        return sorted(str(s) for s in entry.get("symbols") or [])

    def freeze_coverage(self, study: str) -> Optional[Dict[str, Any]]:
        end = self.coverage_end(study)
        gone = self.released_failed(study, end) if study in FAILED_RELEASE_STUDIES else []
        argv = self.argv(study, end, "--coverage-only",
                         *(("--released-failed-symbols", ",".join(gone)) if gone else ()))
        if self.dry_run:
            self.emit(Event(study, "waiting", f"would run coverage: {' '.join(argv)}", push=False))
            return None
        code, rep, out = self.run(argv)
        if code == bt.FREEZE_REFUSED_EXIT and rep and rep.get("coverage_refused"):
            self.log_coverage_refused(study, end, rep)
            return None
        if code not in (0, 2) or rep is None:
            self.emit(Event(study, "error", f"coverage pass failed (exit {code}); retried next pass"))
            return None
        short = int(((rep.get("universe") or {}).get("short_rebalances")) or 0)
        record = {"study": file_name(study), "frozen_at": self.now_utc.isoformat(), "end": end.isoformat(),
                  "exit_code": code, "short_rebalances": short, "argv": argv, "report": rep}
        path = self.coverage_path(study)
        # Mark first: a pass that dies after the freeze must not leave its cache unmarked, and a
        # mark that cannot be written raises, so no record is frozen and the next pass retries.
        # Not before the run above: a pass that freezes nothing leaves no permanent mark.
        for stem in dated_stems(study):
            lab_files.keep_dated_cache(self.cache_dir, stem, end.isoformat())
        wrote = write_once(path, json.dumps(bt._jsonable(record), indent=2, sort_keys=True))
        self.coverage_pending_path(study).unlink(missing_ok=True)
        if not wrote:
            return self.coverage_record(study)
        # L4 trades its ten ETFs, not the 500-name stock universe: "short" is a month with an ETF data gap.
        shortfall = ("rebalance months with an ETF data gap (its ten ETFs)" if study == "l4"
                     else "rebalances short of 500")
        self.emit(Event(study, "coverage_frozen",
                        f"coverage frozen (end {end}, {short} {shortfall}); no return computed",
                        str(path)))
        return record

    def coverage_ready(self, study: str) -> Tuple[Optional[date], Optional[str]]:
        """``(end, None)`` when the read may run, else ``(None, why)``."""
        if study not in bt.COVERAGE_STUDIES:
            return pinned_end(self.now_utc), None
        rec = self.coverage_record(study) or self.freeze_coverage(study)
        if rec is None:
            return None, "coverage not frozen"
        if self.stopped(study):
            return None, "stopped by its coverage STOP rule; the read never runs"
        reason = self.operator_hold(study)
        if reason is not None:
            # Pushed once per hold (the marker is removed by --unhold), then quiet.
            first = self.dry_run or write_once(self.studies_dir / f".operator_held_{file_name(study)}",
                                               self.now_utc.isoformat())
            self.emit(Event(study, "held", push=first, detail=
                            f"held by the operator ({reason}); the coverage is frozen, the read "
                            f"waits until --unhold {study}", path=str(self.coverage_path(study))))
            return None, "held by the operator"
        if int(rec.get("short_rebalances") or 0) > 0 and study not in self.releases():
            # Pushed once (a write-once marker), then reported quietly each pass.
            first = self.dry_run or write_once(self.studies_dir / f".held_{file_name(study)}",
                                               self.now_utc.isoformat())
            universe_what = ("its ten ETFs (a data gap in an ETF)" if study == "l4"
                             else "the 500-name universe")
            # Wave 3: a STOP counted on a short universe is not final (lab_guards.coverage_stop).
            stop = (rec.get("report") or {}).get("stop") if lab_guards.family_of(file_name(study)) in \
                lab_guards.STOP_FAMILIES else None
            stop_what = (" and its STOP rule triggered on it (" + "; ".join(map(str, stop.get("reasons") or [])) +
                         "), which is not final: --release-short accepts this coverage and makes the STOP permanent"
                         if isinstance(stop, dict) and stop.get("triggered") is True else "")
            self.emit(Event(study, "held", push=first, detail=
                            f"coverage is short of {universe_what} on {rec['short_rebalances']} "
                            f"{'rebalance months' if study == 'l4' else 'rebalances'}{stop_what}; the read is held until the "
                            f"operator runs --release-short {study}", path=str(self.coverage_path(study))))
            return None, "short coverage held"
        frozen_at = datetime.fromisoformat(rec["frozen_at"])
        cooling = max(int(self.cooling_days), int(STUDY_COOLING_DAYS.get(study, 0)))
        if self.now_utc < frozen_at + timedelta(days=cooling):
            return None, f"cooling until {(frozen_at + timedelta(days=cooling)).date()}"
        return date.fromisoformat(rec["end"]), None

    def stopped(self, study: str) -> bool:
        """Whether ``study``'s **frozen** coverage triggered its STOP rule (waves 3 and 5,
        ``lab_guards.coverage_stop``). The coverage is write-once, so this is permanent: the read
        never runs, whatever is held, released or refetched later. A STOP on a short coverage is
        not final until ``--release-short`` accepts it (it stays held until then). Recorded once
        (one guards-log line ``"<file> stopped (coverage STOP rule)"``, never ``"<file> frozen"``,
        so no read date is set) and pushed once (a write-once marker); later passes only wait."""
        name = file_name(study)
        stop = lab_guards.coverage_stop(self.output_dir, name)
        if stop is None:
            return False
        marker = self.studies_dir / f".stopped_{name}"
        if self.dry_run or marker.exists():
            return True
        trigger = f"{name} stopped (coverage STOP rule)"
        if not self.has_trigger(trigger):
            with open(self.studies_dir / LOG_FILE, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"at": self.now_utc.isoformat(), "trigger": trigger,
                                     "reasons": stop["reasons"]}, sort_keys=True) + "\n")
        if write_once(marker, self.now_utc.isoformat()):
            self.emit(Event(study, "stopped", "stopped by its registered STOP rule, before any return: "
                            + "; ".join(stop["reasons"]) + ". The read never runs; the group counts as p = 1 in "
                            f"{lab_guards.family_label(lab_guards.family_of(name) or 'wave3')}'s Holm family. "
                            "Add a dated note to its study file", str(self.coverage_path(study))))
        return True

    def lottery_start(self) -> Tuple[Optional[str], Optional[str]]:
        """L9's common start from its frozen coverage (frozen first, so every
        group's guard input is measured on L9's window): ``(date, None)`` or
        ``(None, why)``."""
        end, why = self.coverage_ready(LOTTERY)
        if end is None:
            return None, f"L9's coverage is not ready ({why})"
        start = ((self.coverage_record(LOTTERY) or {}).get("report") or {}).get("common_start")
        if not start:
            return None, "L9's frozen coverage has no common start"
        return str(start), None

    def refused_path(self, study: str) -> Path:
        return refused_path(self.output_dir, study)

    def read_inputs(self, study: str, end: date) -> Dict[str, Optional[str]]:
        """SHA-256 of the files a refused read's reasons can come from (``None`` = absent): its
        frozen coverage, its dated vendor caches, its ``--release-short`` entry, and for a
        sector-ranked group the sector map. Bars are left out (the store changes every night):
        when bars were the reason, the operator releases the read."""
        paths = [self.coverage_path(study)]
        paths += [Path(self.cache_dir) / f"{name}_{end.isoformat()}.pkl"
                  for _flag, name in (*([EXTRA_CACHES[study]] if study in EXTRA_CACHES else []),
                                      *MORE_CACHES.get(study, ()))]
        if study in bt.SECTOR_MAP_STUDIES:
            paths.append(bt.SECTOR_CSV)
        if study in bt.WAVE5_RECIPES and study in bt.SECTOR_MAP_STUDIES:
            paths.append(bt.L2_SECTOR_SUPPLEMENT_CSV)
        out = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None for p in paths}
        return {**out, "release_short": json.dumps(self.releases().get(study), sort_keys=True)}

    def refusal_key(self, study: str, end: date) -> Optional[Dict[str, Any]]:
        """What must be unchanged for a refused read to be the same run again; ``None`` when
        the code revision or an input cannot be read (then it is always retried)."""
        rev = self.revision()
        if not rev:
            return None
        try:
            return {"end": end.isoformat(), "revision": rev, "inputs": self.read_inputs(study, end)}
        except OSError as exc:
            logger.warning("%s: the read's inputs could not be hashed: %s", study, exc)
            return None

    def refusal_repeats(self, study: str, end: date) -> bool:
        """Whether the read was refused :data:`REFUSALS_BEFORE_HOLD` passes in a row for the same
        reasons and nothing it depends on has changed since."""
        rec = _read_json_object(self.refused_path(study))
        if int(rec.get("count") or 0) < REFUSALS_BEFORE_HOLD:
            return False
        return rec.get("key") is not None and rec["key"] == self.refusal_key(study, end)

    def count_refusal(self, study: str, end: date, reasons: List[str]) -> bool:
        """Record a refused read; True when it now repeats and will not be run again."""
        key = self.refusal_key(study, end)
        old = _read_json_object(self.refused_path(study))
        same = key is not None and old.get("key") == key and old.get("reasons") == sorted(reasons)
        count = int(old.get("count") or 0) + 1 if same else 1
        replace_atomic(self.refused_path(study), json.dumps(
            {"study": file_name(study), "at": self.now_utc.isoformat(), "key": key, "reasons": sorted(reasons),
             "count": count}, indent=2, sort_keys=True))
        return count >= REFUSALS_BEFORE_HOLD

    def freeze_read(self, study: str, end: date, guard_start: Optional[str]) -> bool:
        if carries_own_lottery(study) and self.refusal_repeats(study, end):
            self.emit(Event(study, "waiting", "freeze refused again and again for the same reasons on the same "
                            "code and inputs; not re-run until one changes or the operator runs "
                            f"--release-refused {study}", push=False))
            return False
        # A wave-2 or wave-3 read carries its own 200-draw guard; L9's start only places its
        # (log-only) e_t_vs_equal_weight block, so it is passed when known.
        extra = ("--freeze",) + (("--guard-window-start", guard_start) if guard_start else ())
        argv = self.argv(study, end, *extra)
        if self.pit_release_path(study).exists():
            argv.append("--accept-pit-coverage")
        if carries_own_lottery(study) and study in self.releases():
            # The operator's --release-short (the coverage hold's release) carries into the
            # read's pre-freeze check, capped at the frozen coverage's own short count.
            # No readable coverage record -> nothing passed (the read refuses a short universe).
            short = (self.coverage_record(study) or {}).get("short_rebalances")
            if isinstance(short, int) and not isinstance(short, bool):
                argv += ["--released-short-rebalances", str(short)]
        if study in FAILED_RELEASE_STUDIES:
            # The names its frozen coverage counted as having no rows, whatever is released since.
            gone = ((self.coverage_record(study) or {}).get("report") or {}).get("released_failed_symbols")
            if gone:
                argv += ["--released-failed-symbols", ",".join(map(str, gone))]
        if self.dry_run:
            self.emit(Event(study, "waiting", f"would freeze the read: {' '.join(argv)}", push=False))
            return False
        code, rep, _ = self.run(argv)
        if not self.read_path(study).exists():
            if code == bt.PIT_ABORT_EXIT:
                self.log_pit_abort(study, rep or {})
                return False
            if code == bt.PIT_REVIEW_EXIT:
                self.log_pit_review(study, rep or {})
                return False
            if code == bt.FREEZE_REFUSED_EXIT:
                self.log_freeze_refused(study, rep or {}, end)
                return False
            self.emit(Event(study, "error", f"the read did not freeze (exit {code}); retried next pass"))
            return False
        self.refused_path(study).unlink(missing_ok=True)
        self.emit(Event(study, "read_frozen", read_summary(rep or {}), str(self.read_path(study))))
        # The read date (execution/lab_eligibility.py::read_date reads the first
        # "<file> frozen" line) is fixed in the pass that froze the read, never
        # later: a failed L9 window must not hold back or move a group's start.
        try:
            if not self.has_trigger(f"{file_name(study)} frozen"):
                self.log_guards(f"{file_name(study)} frozen")
        except Exception as exc:  # noqa: BLE001 -- finish_group logs it again if this failed
            logger.error("%s: guard log line at freeze failed: %s", study, exc, exc_info=True)
        return True

    def pit_abort_marker(self, study: str) -> Path:
        return self.studies_dir / f".pit_abort_{file_name(study)}"

    def log_pit_abort(self, study: str, rep: Dict[str, Any]) -> None:
        """Operator decision, 2026-12-02: L8's point-in-time check aborted, so the
        read is refused (nothing written). Only the FMP market-value check of
        2026-11-30 returned ``abort``; L8's share check of 2026-12-22 never does,
        so a marker on disk is from the old check and is removed by hand when the
        new one is deployed. An abort is recorded once (write-once marker, one guards-log line
        ``"<file> freeze refused (pit abort)"``, one error push) and later passes
        skip the group without re-fetching, until the operator removes the marker."""
        pit = rep.get("pit_check") if isinstance(rep.get("pit_check"), dict) else {}
        reasons = [str(r) for r in (pit.get("reasons") or [])]
        first = False
        if not self.dry_run:
            first = write_once(self.pit_abort_marker(study), json.dumps(
                {"at": self.now_utc.isoformat(), "verdict": "abort", "reasons": reasons}, sort_keys=True))
            if first:
                with open(self.studies_dir / LOG_FILE, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"at": self.now_utc.isoformat(),
                                         "trigger": f"{file_name(study)} freeze refused (pit abort)",
                                         "reasons": reasons}, sort_keys=True) + "\n")
        self.emit(Event(study, "error", push=first, detail=(
            "freeze refused: the point-in-time check aborted "
            f"({'; '.join(reasons) or 'no reason recorded'}); nothing frozen. Not retried automatically: "
            "bring to the operator")))

    def pit_review_marker(self, study: str) -> Path:
        return self.studies_dir / f".pit_review_{file_name(study)}"

    def pit_release_path(self, study: str) -> Path:
        return self.studies_dir / f".pit_release_{file_name(study)}"

    def log_pit_review(self, study: str, rep: Dict[str, Any]) -> None:
        """L8's share check said ``bring_to_operator`` (too many names removed or
        unchecked in some year): the read is not frozen and is held for the operator. Recorded once (write-once
        ``.pit_review_<file>`` marker with the verdict, reasons and the by-year table,
        one ``"<file> freeze refused (pit coverage, with the operator)"`` guards-log
        line, one error push naming the thin years); later passes skip the group
        until ``--release-pit-coverage`` writes the release. Never released automatically."""
        pit = rep.get("pit_check") if isinstance(rep.get("pit_check"), dict) else {}
        reasons = [str(r) for r in (pit.get("reasons") or [])]
        table = rep.get("share_check_by_year") if isinstance(rep.get("share_check_by_year"), list) else []
        first = False
        if not self.dry_run:
            first = write_once(self.pit_review_marker(study), json.dumps(
                {"at": self.now_utc.isoformat(), "verdict": "bring_to_operator", "reasons": reasons,
                 "share_check_by_year": table}, sort_keys=True))
            if first:
                with open(self.studies_dir / LOG_FILE, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"at": self.now_utc.isoformat(),
                                         "trigger": f"{file_name(study)} freeze refused (pit coverage, "
                                                    "with the operator)",
                                         "reasons": reasons}, sort_keys=True) + "\n")
        self.emit(Event(study, "error", push=first, detail=(
            "freeze held: the share check flagged thin coverage "
            f"({'; '.join(reasons) or 'no reason recorded'}); nothing frozen. Not retried until the "
            f"operator runs --release-pit-coverage {study}")))

    def log_freeze_refused(self, study: str, rep: Dict[str, Any], end: Optional[date] = None) -> None:
        """Operator decision 4(a), 2026-11-30: ``lab_backtest`` refused to freeze
        an L7/L8 read because a member's vendor fetch failed. One guards-log line
        ``"<file> freeze refused"`` (never ``"<file> frozen"``, so no read date is
        set) and one error push; retried on the next pass. A pre-freeze check of an own-lottery
        family that repeats (:meth:`count_refusal`) says so and is not re-run."""
        fetch = rep.get("fetch") if isinstance(rep.get("fetch"), dict) else {}
        counts = {k: {"requested": v.get("requested"), "failed": v.get("failed")}
                  for k, v in fetch.items() if isinstance(v, dict) and "failed" in v}
        # A wave-2 or wave-3 pre-freeze check (lab_backtest._refuse_freeze_wave2, 2026-12-21) gives its reasons.
        reasons = [str(r) for r in (rep.get("reasons") or [])] if isinstance(rep.get("reasons"), list) else []
        line: Dict[str, Any] = {"at": self.now_utc.isoformat(), "trigger": f"{file_name(study)} freeze refused",
                                "fetch": counts}
        if reasons:
            line["reasons"] = reasons
        if not self.dry_run:
            self.studies_dir.mkdir(parents=True, exist_ok=True)
            with open(self.studies_dir / LOG_FILE, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(line, sort_keys=True) + "\n")
        if reasons:
            wave = lab_guards.family_label(lab_guards.family_of(file_name(study)) or "wave2", "-")
            stops = (end is not None and not self.dry_run and carries_own_lottery(study)
                     and self.count_refusal(study, end, reasons))
            then = (f"the same as the last pass, on the same code and inputs, so it is not re-run until one changes "
                    f"or the operator runs --release-refused {study}" if stops else "retried next pass")
            self.emit(Event(study, "error", f"freeze refused: a {wave} pre-freeze check failed ("
                                            + "; ".join(reasons) + f"); nothing frozen, {then}"))
            return
        detail = "; ".join(f"{k} {v['failed']} of {v['requested']} failed" for k, v in counts.items()) or "unknown"
        self.emit(Event(study, "error", f"freeze refused: a member's vendor fetch failed ({detail}); nothing "
                                        "frozen, retried next pass"))

    def has_trigger(self, trigger: str) -> bool:
        """Whether the guard log already holds a line with ``trigger``."""
        try:
            for line in (self.studies_dir / LOG_FILE).read_text(encoding="utf-8").splitlines():
                try:
                    if json.loads(line).get("trigger") == trigger:
                        return True
                except (ValueError, AttributeError):
                    continue
        except FileNotFoundError:
            return False
        return False

    def freeze_window(self, study: str) -> bool:
        """L9's distribution over this group's window, write-once."""
        if self.window_path(study).exists():
            return True
        rep, err = lab_guards.read_frozen(self.output_dir, file_name(study))
        if rep is None or err:
            return False
        try:
            end = date.fromisoformat(str((rep.get("data") or {}).get("end"))[:10])
        except ValueError:
            self.emit(Event(study, "error", "its frozen read has no end date; L9 window not computed"))
            return False
        if self.dry_run:
            return False
        code, l9, _ = self.run(self.argv(LOTTERY, end, "--lottery-window-for", file_name(study)))
        w = ((l9 or {}).get("windows") or {}).get(file_name(study))
        if code not in (0, 2) or not isinstance(w, dict):
            self.emit(Event(study, "error", f"L9's window for this group failed (exit {code}); retried next pass"))
            return False
        record = {"group": file_name(study), "frozen_at": self.now_utc.isoformat(), "end": end.isoformat(),
                  "window": w, "l9_comparison_start": (l9 or {}).get("comparison_start"),
                  "source": "scripts/lab_backtest.py --study l9 --lottery-window-for (l9_random_lottery.md item 14)"}
        write_once(self.window_path(study), json.dumps(bt._jsonable(record), indent=2, sort_keys=True))
        return True

    def log_guards(self, trigger: str, current: Optional[Tuple[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
        """``current`` = ``(study file, frozen read)`` selects that study's own family's report."""
        # The line's "guards" stays the m = 8 report (what the log's readers expect); a wave-2 or wave-3
        # group's own report (Holm m = 3, 200-draw lottery) rides beside it as "<family>_guards"
        # ("wave2_guards", "wave3_guards") and is returned.
        guards = lab_guards.guard_report(self.output_dir)
        line = {"at": self.now_utc.isoformat(), "trigger": trigger, "guards": guards}
        if current is not None:
            guards = lab_guards.guard_report(self.output_dir, current=current)
            line[f"{guards['wave']}_guards"] = guards
        if not self.dry_run:
            self.studies_dir.mkdir(parents=True, exist_ok=True)
            with open(self.studies_dir / LOG_FILE, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(bt._jsonable(line), sort_keys=True) + "\n")
        return guards

    def finish_group(self, study: str) -> None:
        """After a group's read froze (now or on an earlier pass): its L9
        window, the guard log, the push and the draft note, each once."""
        if self.note_path(study).exists():
            return
        if file_name(study) == lab_guards.L4_FILE or file_name(study) not in lab_guards.GUARD_GROUP_FILES:
            # Wave-2 groups (L12) have their own 200-draw table: no L9 window to build or wait for.
            # br018 (batch review 16, operator 2026-12-02): L4's guard B is its own 20 random
            # in/out rules (lab_guards.l4_random_rules_guard) and never reads L9's window, so an
            # L9 window failure must not hold L4's guard line and draft note. Only the L9 window
            # build is skipped; the read's own readability check and the dry-run stop stay.
            # A wave-2 or wave-3 group (L11) likewise: its guard B is the 200-draw lottery its read carries.
            if self.dry_run:
                return
            rep0, err0 = lab_guards.read_frozen(self.output_dir, file_name(study))
            if rep0 is None or err0:
                return
        elif not self.freeze_window(study):
            return
        frozen_trigger = f"{file_name(study)} frozen"
        # The freeze line was written when the read froze (freeze_read); this
        # line carries the guards once L9's window for the group exists (L4 has
        # none, but keeps the same trigger label: log consumers read it by name).
        rep, _ = lab_guards.read_frozen(self.output_dir, file_name(study))
        # A wave-2 or wave-3 group is in its own Holm family (m = 3): its report is built with its own read.
        current = (file_name(study), rep) if rep and carries_own_lottery(study) else None
        guards = self.log_guards(f"{file_name(study)} lottery window" if self.has_trigger(frozen_trigger)
                                 else frozen_trigger, current)
        g = (guards.get("groups") or {}).get(file_name(study)) or {}
        text = draft_note(study, rep or {}, g, self.read_path(study), self.now_utc)
        if write_once(self.note_path(study), text):
            self.emit(Event(study, "guards", guard_summary(g) + "; draft dated note written",
                            str(self.note_path(study))))

    def maybe_family_final(self, family: str) -> None:
        """Freeze safety (2026-12-21): each wave-2 or wave-3 group's note was written when its read
        froze, with any unfrozen sibling counted as p = 1 (a provisional Holm verdict). Once all three
        of ``family``'s reads are frozen, one family-final guards line (``"<family> Holm family
        final"``, the m = 3 report) and one push are written, once. A wave-3 group stopped by its
        frozen coverage never has a read: it is resolved as p = 1 and named in the text. The trigger
        is the log's idempotence key: never reword it."""
        trigger = f"{family} Holm family final"
        names = lab_guards.FAMILIES[family]
        if len(names) == 1 or self.dry_run or self.has_trigger(trigger):
            return  # a family of one (L17) is final in its own read's line and note
        unread = [n for n in names if not lab_guards.frozen_path(self.output_dir, n).exists()]
        if any(lab_guards.coverage_stop(self.output_dir, n) is None for n in unread):
            return
        guards = lab_guards.guard_report(self.output_dir, family=family)
        if not guards.get("holm_final"):
            return  # a read is unreadable: nothing final to say yet
        # "guards" stays the m = 8 report on every line (what the log's readers expect).
        line = {"at": self.now_utc.isoformat(), "trigger": trigger,
                "guards": lab_guards.guard_report(self.output_dir), f"{family}_guards": guards}
        self.studies_dir.mkdir(parents=True, exist_ok=True)
        with open(self.studies_dir / LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(bt._jsonable(line), sort_keys=True) + "\n")
        summary = "; ".join(f"{n}: {guard_summary((guards.get('groups') or {}).get(n) or {})}" for n in names)
        how = ("all three reads frozen" if not unread else
               f"{len(names) - len(unread)} of {len(names)} reads frozen; stopped by the coverage STOP rule, never "
               f"read, counted as p = 1: {', '.join(unread)}")
        self.emit(Event(family, "guards", f"{lab_guards.family_label(family)}'s Holm family is final ({how}): "
                                          + summary))

    def maybe_freeze_lottery(self) -> None:
        """L9's benchmark read, once every group that can read has frozen."""
        path = lab_guards.frozen_path(self.output_dir, lab_guards.LOTTERY_FILE)
        if path.exists():
            return
        readable = [s for s in GROUP_ORDER
                    if s not in bt.COVERAGE_ONLY_STUDIES and file_name(s) in lab_guards.GUARD_GROUP_FILES]
        if not all(self.read_path(s).exists() for s in readable):
            return
        end, why = self.coverage_ready(LOTTERY)
        if end is None:
            self.emit(Event(LOTTERY, "waiting", why or "coverage not ready", push=False))
            return
        if self.dry_run:
            return
        code, _, _ = self.run(self.argv(LOTTERY, end, "--freeze"))
        if path.exists():
            self.log_guards(f"{lab_guards.LOTTERY_FILE} frozen")
            self.emit(Event(LOTTERY, "lottery_frozen", "L9's benchmark read frozen (no decision; a bar only)",
                            str(path)))
        else:
            self.emit(Event(LOTTERY, "error", f"L9's read did not freeze (exit {code}); retried next pass"))

    def mark_recorded_caches(self) -> None:
        """Keep marks for the caches every existing coverage record names, at the start of a pass:
        a record whose marks were never written (a crash, a freeze by older code) gets them before
        anything can die or prune. Written with ``prune_caches`` off too; not on a dry run. A failure
        for one study is logged, and never fails the pass or stops the others."""
        if self.dry_run:
            return
        for study in GROUP_ORDER:
            try:
                stems = dated_stems(study)
                if stems:
                    lab_files.keep_record_caches(self.cache_dir, self.coverage_path(study), stems)
            except Exception as exc:  # noqa: BLE001 -- the end-of-pass pruning retries it
                logger.warning("%s: keep marks not written (%s)", study, exc)

    def prune_group_caches(self) -> None:
        """Batch review 32 br024 and its follow-up: keep only the newest few of each group's dated
        caches, every wave's (``lab_files.prune_dated_caches``). ``--freeze`` finds its cache by the
        coverage record's ``end``, so that file is always kept (pending or already read), and so is the
        file of the end a refused wave-3 coverage pass pinned (:meth:`coverage_end`): its retry fetches
        only what failed. A group prunes only its own caches: L15 also reads L13's, whose needed date
        only L13's record knows. Before pruning, each of the group's caches gets a keep mark for its
        record's ``end`` (not the current or the pinned end), which protects it from runs that see other
        records. A record file that exists but gives no readable ``end``, or a mark that cannot be written,
        deletes nothing of that group, and an unknown current end deletes nothing at all. With
        ``prune_caches`` off the marks are still written (marking only protects, and this run may have
        frozen a coverage into the shared cache) and nothing is deleted. A dry run does neither. Never
        fails the pass."""
        if self.dry_run:
            return
        current: Optional[str] = None
        if self.prune_caches:
            try:
                current = pinned_end(self.now_utc).isoformat()
            except Exception as exc:  # noqa: BLE001 -- the current end is unknown: delete nothing
                logger.warning("caches not pruned (%s)", exc)
        for study in GROUP_ORDER:
            stems = dated_stems(study)
            if not stems:
                continue
            try:
                frozen = lab_files.keep_record_caches(self.cache_dir, self.coverage_path(study), stems)
                if current is None:
                    continue
                needed = [self.coverage_end(study).isoformat(), *frozen]
            except Exception as exc:  # noqa: BLE001 -- the needed date is unknown: delete nothing
                logger.warning("%s: caches not pruned (%s)", study, exc)
                continue
            for stem in stems:
                removed = lab_files.prune_dated_caches(self.cache_dir, stem, current, protect=needed)
                if removed:
                    logger.info("%s: pruned %d stale cache(s): %s", study, len(removed), ", ".join(sorted(removed)))

    def run_pass(self) -> List[Event]:
        self.mark_recorded_caches()
        self.run_shadow_stages(SHADOWS_EARLY)
        # Before the reads: a sleeve with no mark for the last session places no orders the next day,
        # and a read can run for hours, past the 04:00 ET bulk-job cut and the 09:30 open.
        self.run_sleeve_stage()
        self.run_shadow_stages(PAPER_READS)
        froze = False
        try:
            guard_start, guard_why = self.lottery_start()
        except Exception as exc:  # noqa: BLE001
            logger.error("l9 coverage failed: %s", exc, exc_info=True)
            self.emit(Event(LOTTERY, "error", f"{type(exc).__name__}: {exc}"))
            guard_start, guard_why = None, "L9's coverage failed"
        for study in GROUP_ORDER:
            try:
                if self.read_path(study).exists():
                    self.finish_group(study)
                    continue
                end, why = self.coverage_ready(study)
                if end is None:
                    self.emit(Event(study, "waiting", why or "not ready", push=False))
                    continue
                if study in bt.COVERAGE_ONLY_STUDIES:
                    self.emit(Event(study, "waiting", "return books not built yet (lab plan PR 4)", push=False))
                    continue
                if self.pit_abort_marker(study).exists():
                    self.emit(Event(study, "waiting", "freeze refused by the point-in-time check; "
                                    "with the operator", push=False))
                    continue
                if self.pit_review_marker(study).exists() and not self.pit_release_path(study).exists():
                    self.emit(Event(study, "waiting", "freeze held by the point-in-time coverage flag; "
                                    f"with the operator (--release-pit-coverage {study})", push=False))
                    continue
                if guard_start is None and not carries_own_lottery(study):
                    # A read frozen without guard B's window could never pass it.
                    self.emit(Event(study, "waiting", guard_why or "L9's common start unknown", push=False))
                    continue
                if self.freeze_read(study, end, guard_start):
                    froze = True
                    self.finish_group(study)
            except Exception as exc:  # noqa: BLE001 -- one group's problem never stops the pass
                logger.error("%s failed: %s", study, exc, exc_info=True)
                self.emit(Event(study, "error", f"{type(exc).__name__}: {exc}"))
        try:
            self.maybe_freeze_lottery()
        except Exception as exc:  # noqa: BLE001
            logger.error("l9 failed: %s", exc, exc_info=True)
            self.emit(Event(LOTTERY, "error", f"{type(exc).__name__}: {exc}"))
        for family in lab_guards.OWN_LOTTERY_FAMILIES:
            try:
                self.maybe_family_final(family)
            except Exception as exc:  # noqa: BLE001 -- never stops the pass or the other family
                logger.error("%s family-final guards failed: %s", lab_guards.family_label(family), exc, exc_info=True)
                self.emit(Event(family, "error", f"{type(exc).__name__}: {exc}"))
        if froze:
            # A read frozen this pass is decided (eligibility, first targets) the same night. The
            # stage's records are write-once or insert-if-absent, so this run only adds what is new.
            self.run_sleeve_stage(repeat=True)
        self.run_shadow_stages(SHADOWS_LATE)
        self.prune_group_caches()
        return self.events

    def run_sleeve_stage(self, *, repeat: bool = False) -> None:
        """The paper-lab sleeves' nightly stage, before the reads: eligibility
        (gate only), target books on signal nights, dated universe snapshots, the
        replay twin and the marks (``scripts/lab_sleeve_build.py``). It places no
        order. A failure is an error event, never a failed pass for the reads.

        ``repeat`` is the second run of a pass that froze a read: an event the
        first run already emitted, word for word, is not emitted (or pushed) again."""
        seen = {(e.kind, e.detail) for e in self.events if e.study == "sleeves"} if repeat else set()

        def emit(event: Event) -> None:
            if (event.kind, event.detail) not in seen:
                self.emit(event)

        try:
            stage = self.sleeve_stage
            if stage is None:
                from scripts import lab_sleeve_build

                stage = lab_sleeve_build.scheduler_stage
            for ev in stage(self) or []:
                kind = "error" if ev.kind == "error" else f"sleeves_{ev.kind}"
                emit(Event("sleeves", kind, f"{ev.subject}: {ev.detail}", ev.path, push=ev.push))
        except Exception as exc:  # noqa: BLE001 -- the sleeve stage never stops the reads
            logger.error("lab sleeve stage failed: %s", exc, exc_info=True)
            emit(Event("sleeves", "error", f"{type(exc).__name__}: {exc}"))

    def run_shadow_stages(self, stages: Sequence[Tuple[str, str]]) -> None:
        """The F1 and F2 live shadows and the paper reads (measurement only: nothing reads them
        for sizing, trading or a published forecast), as ``(module, function)``. Each
        is silent before its start date and on a dry run; a failure is an error
        event, never a failed pass for the reads or another stage."""
        import importlib

        for name, function in stages:
            try:
                for ev in getattr(importlib.import_module(name), function)(self) or []:
                    self.emit(ev)
            except Exception as exc:  # noqa: BLE001 -- a shadow never stops the pass
                logger.error("%s.%s failed: %s", name, function, exc, exc_info=True)
                self.emit(Event(name.rsplit(".", 1)[-1], "error", f"{type(exc).__name__}: {exc}"))


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------

def _pct(v: Any) -> str:
    try:
        return f"{float(v) * 100:.2f}%"
    except (TypeError, ValueError):
        return "unavailable"


def read_summary(rep: Dict[str, Any]) -> str:
    d = ((rep.get("primary_read") or {}).get("d_t") or {})
    gate = rep.get("gate") or {}
    verdicts = ", ".join(f"{k} {'pass' if (v or {}).get('deployable') else 'fail'}"
                         for k, v in sorted(gate.items()) if isinstance(v, dict))
    p = d.get("p_better")
    return (f"d_t mean {_pct(d.get('mean_annualized'))}/yr, one-sided p "
            f"{'unavailable' if p is None else f'{float(p):.4f}'}, n {d.get('n')}; gate: {verdicts or 'not run'}")


def guard_summary(g: Dict[str, Any]) -> str:
    if not g:
        # No guard entry at all (never a fail).
        return "unavailable (no guard entry for this read; not a fail)"
    if g.get("stopped"):
        return "stopped by its coverage STOP rule, no read (p = 1)"
    h = g.get("holm") or {}
    lot = g.get("lottery") or {}
    # Waves 2 and 3 (freeze safety, 2026-12-21): until all three reads are frozen an unfrozen sibling counts as
    # p = 1, so the verdict is labelled provisional (a pass stands; a fail can still turn into a pass).
    prov = (f" [{g.get('holm_label') or 'provisional'}]"
            if g.get("wave") in lab_guards.OWN_LOTTERY_FAMILIES and g.get("holm_final") is not True else "")
    return (f"Holm {'pass' if h.get('passes') else 'fail'}{prov}, lottery "
            f"{'pass' if lot.get('passes') else ('unavailable' if not lot.get('measurable') else 'fail')}"
            " (exploratory input, not an adoption)")


def draft_note(study: str, rep: Dict[str, Any], g: Dict[str, Any], path: Path, now_utc: datetime) -> str:
    """The draft dated note, dated by the pass's ET date (lr021: the lab's dates
    are ET dates, and ``lab_eligibility.read_date`` falls back to this date)."""
    from shared.market_hours import et_session_date

    data = rep.get("data") or {}
    return (f"- {et_session_date(now_utc).isoformat()} (backtest read, frozen by scripts/lab_scheduler.py): "
            f"`python -m scripts.lab_backtest --study {study} --freeze`, data {data.get('start')} to "
            f"{data.get('end')}, comparison from {rep.get('comparison_start')}. Frozen file: "
            f"`{path}`.\n  {read_summary(rep)}.\n  Guards: {guard_summary(g)}.\n")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def release_short(output_dir: Path, study: str, now_utc: datetime) -> Path:
    path = Path(output_dir) / "lab_studies" / RELEASES_FILE
    data: Dict[str, Any] = {}
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
    data.setdefault(study, {"released_at": now_utc.isoformat()})
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)
    return path


def coverage_pending_path(output_dir: Path, study: str) -> Path:
    """The state of a refused wave-3 coverage pass (:meth:`Scheduler.log_coverage_refused`)."""
    return Path(output_dir) / "lab_studies" / f".coverage_pending_{file_name(study)}"


def refused_path(output_dir: Path, study: str) -> Path:
    """The state of a refused read (:meth:`Scheduler.count_refusal`)."""
    return Path(output_dir) / "lab_studies" / f".freeze_refused_{file_name(study)}"


def release_failed(output_dir: Path, study: str, symbols: Sequence[str], now_utc: datetime,
                   reason: str = "") -> Path:
    """The operator's release of names whose vendor fetch keeps failing: from the next pass they
    count as having no rows in ``study``'s coverage and read, which both list them. Only names
    that failed on the last refused coverage pass can be released, all or none (``ValueError``),
    and only before the coverage freezes. Never automatic."""
    names = sorted({str(s).strip().upper() for s in symbols if str(s).strip()})
    if not names:
        raise ValueError("no symbol named (--symbols SYM[,SYM...])")
    studies = Path(output_dir) / "lab_studies"
    if (studies / f"{file_name(study)}_coverage.json").exists():
        raise ValueError(f"{study}'s coverage is already frozen; nothing can be released")
    pending = _read_json_object(coverage_pending_path(output_dir, study))
    failed = pending.get("failed_symbols") or {}
    wrong = [s for s in names if s not in failed]
    if wrong or not pending.get("end"):
        raise ValueError(f"{', '.join(wrong or names)} did not fail on {study}'s last refused coverage pass "
                         f"(failed: {', '.join(sorted(failed)) or 'none'})")
    path = studies / FAILED_RELEASES_FILE
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}  # unreadable: raise, change nothing
    old = data.get(study) or {}
    keep = old.get("symbols") or [] if old.get("end") == pending["end"] else []
    data[study] = {"end": pending["end"], "symbols": sorted({*keep, *names}),
                   "log": [*(old.get("log") or []), {"released_at": now_utc.isoformat(), "end": pending["end"],
                                                     "symbols": names, "reason": reason or "no reason given"}]}
    replace_atomic(path, json.dumps(data, indent=2, sort_keys=True))
    return path


def release_refused(output_dir: Path, study: str) -> bool:
    """Let a read that is no longer re-run (the same refusal twice) run again at the next pass.
    False when nothing was recorded."""
    path = refused_path(output_dir, study)
    had = path.exists()
    path.unlink(missing_ok=True)
    return had


def release_pit_coverage(output_dir: Path, study: str, now_utc: datetime) -> Path:
    """The operator's release of a ``bring_to_operator`` PIT verdict: a write-once
    file, so the next pass freezes with ``--accept-pit-coverage``. It never overrides
    an abort, unmeasurable or missing check (``lab_backtest`` still refuses those)."""
    path = Path(output_dir) / "lab_studies" / f".pit_release_{file_name(study)}"
    write_once(path, json.dumps({"released_at": now_utc.isoformat(), "study": study}, sort_keys=True))
    return path


def write_last_pass(output_dir: Path, *, started_at: datetime, finished_at: datetime, exit_code: int,
                    events: Sequence[Event]) -> Optional[Path]:
    """Write the last-pass record atomically (temp file + ``os.replace``). The events are the
    pass's own (their ``detail`` can carry frozen-read figures: the file stays under
    ``OUTPUT_DIR`` and the testing-health reader passes on only operational kinds' text).
    A failed write is logged and returns None; it never fails the pass."""
    path = Path(output_dir) / "lab_studies" / LAST_PASS_FILE
    record = {"started_at": started_at.isoformat(), "finished_at": finished_at.isoformat(),
              "exit_code": int(exit_code), "events": [e.as_dict() for e in events]}
    tmp: Optional[str] = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".lab_scheduler_last_pass.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(bt._jsonable(record), indent=2, sort_keys=True))
        os.replace(tmp, path)
        tmp = None
        return path
    except Exception as exc:  # noqa: BLE001 -- the record never fails the pass
        logger.warning("last-pass record not written: %s", exc)
        return None
    finally:
        if tmp is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp)


def _rewrite_holds(output_dir: Path, edit: Callable[[Dict[str, Any]], None]) -> Path:
    path = Path(output_dir) / "lab_studies" / HOLDS_FILE
    data: Dict[str, Any] = {}
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))   # unreadable: raise, change nothing
    edit(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)
    return path


def hold(output_dir: Path, study: str, now_utc: datetime, reason: str = "") -> Path:
    """Hold ``study``'s read (its coverage still freezes). Idempotent."""
    return _rewrite_holds(output_dir, lambda d: d.setdefault(
        study, {"held_at": now_utc.isoformat(), "reason": reason or "no reason given"}))


def unhold(output_dir: Path, study: str) -> Path:
    """Lift the operator's hold; the read runs at the next pass if nothing
    else (cooling, short coverage) still holds it."""
    path = _rewrite_holds(output_dir, lambda d: d.pop(study, None))
    (Path(output_dir) / "lab_studies" / f".operator_held_{file_name(study)}").unlink(missing_ok=True)
    return path


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Freeze the paper lab's coverage passes and one-time reads, then push.")
    p.add_argument("--output-dir", type=Path, default=None)
    p.add_argument("--cache-dir", type=Path, default=None)
    p.add_argument("--db", type=Path, default=None)
    p.add_argument("--exclude-file", type=Path, default=None)
    p.add_argument("--dry-run", action="store_true", help="say what would run; freeze, write and push nothing")
    p.add_argument("--json", action="store_true")
    ops = p.add_mutually_exclusive_group()
    ops.add_argument("--release-short", choices=GROUP_ORDER + (LOTTERY,), default=None,
                     help="let a study whose frozen coverage is short of 500 names be read")
    ops.add_argument("--hold", choices=GROUP_ORDER + (LOTTERY,), default=None,
                     help="hold a study's read (its coverage still freezes) until --unhold")
    ops.add_argument("--unhold", choices=GROUP_ORDER + (LOTTERY,), default=None,
                     help="lift an operator hold; the read runs at the next pass if nothing else holds it")
    ops.add_argument("--release-failed", choices=FAILED_RELEASE_STUDIES, default=None,
                     help="operator only, with --symbols: count names whose vendor fetch keeps failing as having no "
                          "rows in this study's coverage and read; refuses a name that did not fail")
    ops.add_argument("--release-refused", default=None,
                     choices=tuple(s for s in GROUP_ORDER if carries_own_lottery(s)),
                     help="run a read again that was refused twice for the same reasons")
    p.add_argument("--symbols", default="", metavar="SYM[,SYM...]", help="with --release-failed: the names")
    p.add_argument("--release-pit-coverage", choices=("l8",), default=None,
                   help="operator only: let L8's read freeze although its point-in-time check said "
                        "bring_to_operator (thin share-check coverage); never overrides an abort")
    p.add_argument("--reason", default="", help="with --hold or --release-failed: why (recorded)")
    return p


def main(argv: Optional[Sequence[str]] = None, *, runner: Optional[Runner] = None,
         notifier: Optional[Notifier] = None, now_utc: Optional[datetime] = None,
         candidates_reader: Optional[Callable[[], List[str]]] = None) -> int:
    args = build_parser().parse_args(argv)
    from settings import settings

    output_dir = args.output_dir or bt.default_output_dir()
    now = now_utc or _now_utc()
    if args.release_pit_coverage:
        print(f"released {args.release_pit_coverage}'s PIT coverage flag: "
              f"{release_pit_coverage(output_dir, args.release_pit_coverage, now)}")
        return 0
    if args.release_short:
        print(f"released {args.release_short}: {release_short(output_dir, args.release_short, now)}")
        return 0
    if args.release_failed:
        try:
            path = release_failed(output_dir, args.release_failed, args.symbols.split(","), now, args.reason)
        except ValueError as exc:
            print(f"not released: {exc}", file=sys.stderr)
            return 1
        print(f"released {args.release_failed}'s failed symbols {args.symbols}: {path}")
        return 0
    if args.release_refused:
        had = release_refused(output_dir, args.release_refused)
        print(f"{args.release_refused}: " + ("its read runs again at the next pass" if had else "no refused read recorded"))
        return 0
    if args.hold:
        print(f"held {args.hold}: {hold(output_dir, args.hold, now, args.reason)}")
        return 0
    if args.unhold:
        print(f"unheld {args.unhold}: {unhold(output_dir, args.unhold)}")
        return 0
    cache_dir = args.cache_dir or Path(settings.LOCAL_DATA_ROOT).expanduser() / "lab_caches" / "scheduler"
    if notifier is None:
        import alerting

        notifier = alerting.notify
    lock_path = Path(output_dir) / "lab_studies" / ".lab_scheduler.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("another lab scheduler pass is running; nothing done")
            return 0
        sched = Scheduler(output_dir=Path(output_dir), cache_dir=Path(cache_dir), now_utc=now,
                          clock=None if now_utc else _now_utc,
                          cooling_days=int(settings.LAB_COVERAGE_COOLING_DAYS),
                          runner=runner or bt.main, notifier=notifier, db=args.db,
                          exclude_file=args.exclude_file, dry_run=args.dry_run,
                          candidates_reader=candidates_reader,
                          prune_caches=may_prune_caches(args.output_dir, args.cache_dir))
        started_at = _now_utc()
        try:
            events = sched.run_pass()
        except BaseException as exc:
            if not args.dry_run:
                write_last_pass(output_dir, started_at=started_at, finished_at=_now_utc(), exit_code=1,
                                events=[*sched.events,
                                        Event("scheduler", "error", f"{type(exc).__name__}: {exc}")])
            raise
        exit_code = 1 if any(e.kind == "error" for e in events) else 0
        if not args.dry_run:
            write_last_pass(output_dir, started_at=started_at, finished_at=_now_utc(),
                            exit_code=exit_code, events=events)
    if args.json:
        print(json.dumps([e.as_dict() for e in events], indent=2))
    else:
        for e in events:
            print(f"{e.study}: {e.kind}: {e.detail}" + (f" ({e.path})" if e.path else ""))
    return exit_code


if __name__ == "__main__":
    from scripts._bootstrap import bootstrap

    bootstrap()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    raise SystemExit(main())
