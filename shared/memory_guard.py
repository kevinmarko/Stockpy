"""Memory headroom checks shared by the local CI runner, the nightly timer and the daemon.

Why this exists
---------------
On 2026-11-25 the Claude desktop app on the 16 GB Mac mini crashed from running out of RAM
while full ``make local-ci`` runs, webapp builds, the daemon's forecasting models and several
Claude sessions ran at once. This module answers four questions, cheaply and without ever
raising:

1. *How much memory is free, and how stressed is the OS?* (``read_snapshot``)
2. *Is another heavy job already running?* (``find_heavy_jobs``): a pytest suite, a vitest run
   or a webapp build that is not part of our own process tree. ``local_ci.py``'s suite lock only
   sees other ``local_ci.py`` runs; an agent's bare ``pytest -n 3`` bypasses it.
3. *Is it safe to start a heavy job now?* (``headroom_problem``)
4. *Which apps hold the memory?* (``top_memory_users``, macOS only)

Teaching note: "free memory" on macOS
-------------------------------------
macOS keeps RAM full on purpose (file cache, compressed memory), so "free" is always small.
``psutil.virtual_memory().available`` adds back inactive pages and is the better number, but the
signal the kernel itself acts on is the *memory pressure level*
(``sysctl kern.memorystatus_vm_pressure_level``: 1 normal, 2 warn, 4 critical). At "warn" the
OS is already compressing and swapping; at "critical" it starts killing apps. So we treat
"warn" as "don't start anything heavy" and "critical" as "stop what we started".

Dependencies: stdlib plus ``psutil`` (pinned in requirements.txt), imported lazily. Never
imports ``settings``: callers pass thresholds in, so this stays usable from ``scripts/``
before bootstrap and cheap to import from the daemon.

CONSTRAINT #4: a value we cannot read is ``None``, never 0 or a guess. A ``None`` snapshot
never counts as "plenty of memory": callers decide what unknown means for them (the nightly
gate runs anyway with a logged note, because skipping CI forever on a psutil import error would
hide real failures; the daemon guard simply logs that it could not measure).
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass
from typing import Iterable, Optional, Sequence

GIB = 2**30

# kern.memorystatus_vm_pressure_level values (xnu: kVMPressureNormal/Warning/Critical).
PRESSURE_NAMES = {1: "normal", 2: "warn", 4: "critical"}

# A process counts as a heavy job when its command line contains one of these. Kept narrow on
# purpose: every Claude session, the daemon and the editor are always running and are the
# baseline the thresholds already allow for; these are the bursts that stack on top of it.
HEAVY_JOB_PATTERNS: tuple[str, ...] = (
    "-m pytest",
    "bin/pytest",
    "vitest",
    "vite build",
    "npm run build",
    "tsc -b",
    "scripts/local_ci.py",
)


@dataclass(frozen=True)
class MemorySnapshot:
    total_bytes: int
    available_bytes: int
    swap_used_bytes: Optional[int]
    swap_total_bytes: Optional[int]
    pressure_level: Optional[int]  # macOS only; None elsewhere or when unreadable

    @property
    def available_gib(self) -> float:
        return self.available_bytes / GIB

    @property
    def pressure_name(self) -> str:
        if self.pressure_level is None:
            return "unavailable"
        return PRESSURE_NAMES.get(self.pressure_level, f"level {self.pressure_level}")

    def describe(self) -> str:
        swap = ("swap unavailable" if self.swap_used_bytes is None or self.swap_total_bytes is None
                else f"swap {self.swap_used_bytes / GIB:.1f}/{self.swap_total_bytes / GIB:.1f} GiB")
        return (f"{self.available_gib:.1f} of {self.total_bytes / GIB:.1f} GiB available, "
                f"pressure {self.pressure_name}, {swap}")


@dataclass(frozen=True)
class HeavyJob:
    pid: int
    rss_bytes: int
    command: str

    def describe(self) -> str:
        return f"pid {self.pid} ({self.rss_bytes / GIB:.1f} GiB): {self.command[:100]}"


def macos_pressure_level(*, timeout: float = 5.0) -> Optional[int]:
    """The kernel's memory pressure level on macOS (1/2/4), or None anywhere else."""
    if sys.platform != "darwin":
        return None
    try:
        out = subprocess.run(  # noqa: S603 - fixed argv, no shell
            ["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
        return int(out.stdout.strip()) if out.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def read_snapshot() -> Optional[MemorySnapshot]:
    """Host memory right now, or None if psutil is missing or fails. Never raises."""
    try:
        import psutil
    except ImportError:
        return None
    try:
        vm = psutil.virtual_memory()
        try:
            sw = psutil.swap_memory()
            swap_used, swap_total = int(sw.used), int(sw.total)
        except Exception:  # noqa: BLE001 - swap is informational only
            swap_used = swap_total = None
        return MemorySnapshot(
            total_bytes=int(vm.total),
            available_bytes=int(vm.available),
            swap_used_bytes=swap_used,
            swap_total_bytes=swap_total,
            pressure_level=macos_pressure_level(),
        )
    except Exception:  # noqa: BLE001 - CONSTRAINT #6: a probe never crashes its caller
        return None


def process_rss_bytes(pid: Optional[int] = None) -> Optional[int]:
    """Resident memory of one process (default: this one), or None if unreadable."""
    try:
        import psutil
        return int(psutil.Process(pid or os.getpid()).memory_info().rss)
    except Exception:  # noqa: BLE001
        return None


@dataclass(frozen=True)
class MemoryUser:
    """One app (or script) and the memory all of its processes hold together."""
    name: str
    bytes: int
    processes: int

    def describe(self) -> str:
        count = f" ({self.processes} processes)" if self.processes > 1 else ""
        return f"{self.name} {self.bytes / GIB:.1f} GiB{count}"


_TOP_ROW = re.compile(r"^\s*(\d+)\s+([\d.]+)([BKMGT])[+-]?\s+(.+?)\s*$")
_UNIT_BYTES = {"B": 1, "K": 2**10, "M": 2**20, "G": 2**30, "T": 2**40}
_APP_BUNDLE = re.compile(r"/([^/]+)\.app/")


def _script_label(cmdline: Sequence[str]) -> Optional[str]:
    """The script or module an interpreter runs, by name only.

    Never returns other arguments: a command line can carry a token."""
    args = list(cmdline[1:])
    for i, arg in enumerate(args):
        if arg == "-m":
            return args[i + 1] if i + 1 < len(args) else None
        if arg in ("-c", "-e"):
            return "inline code"
        if not arg.startswith("-"):
            return os.path.basename(arg) or None
    return None


def _user_name(exe: str, cmdline: Sequence[str], fallback: str) -> str:
    """Which app a process belongs to: an interpreter's script, the outermost .app, or
    the name ``top`` printed (all we get for another user's process)."""
    base = os.path.basename(exe).lower()
    if base.startswith("python") or base == "node":
        kind = "python" if base.startswith("python") else "node"
        label = _script_label(cmdline)
        return f"{kind} {label}" if label else kind
    bundle = _APP_BUNDLE.search(exe)
    return bundle.group(1) if bundle else fallback


def top_memory_users(limit: int = 6, *, timeout: float = 10.0) -> Optional[list[MemoryUser]]:
    """The apps holding the most memory on this Mac, largest first, or None if unreadable.

    Uses ``top``'s MEM column, which includes a process's compressed and swapped-out pages.
    RSS does not: under pressure an app that was paged out looks small by RSS although it is
    what filled the swap. psutil also cannot read other users' processes on macOS; ``top``
    can. So the sum can exceed physical RAM: use it to compare apps, not as a total.
    macOS only (None elsewhere). Never raises."""
    if sys.platform != "darwin":
        return None
    try:
        import psutil
        out = subprocess.run(  # noqa: S603 - fixed argv, no shell
            ["/usr/bin/top", "-l", "1", "-o", "mem", "-stats", "pid,mem,command"],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
        if out.returncode != 0:
            return None
        totals: dict[str, list[int]] = {}
        in_table = False
        for line in out.stdout.splitlines():
            if not in_table:
                in_table = line.split()[:2] == ["PID", "MEM"]
                continue
            row = _TOP_ROW.match(line)
            if row is None:
                continue
            pid, size, unit, command = row.groups()
            exe, cmdline = "", []
            try:
                proc = psutil.Process(int(pid))
                exe = proc.exe() or ""
                cmdline = proc.cmdline()
            except (psutil.Error, OSError):
                pass  # another user's process, or it just ended: keep top's own name
            entry = totals.setdefault(_user_name(exe, cmdline, command), [0, 0])
            entry[0] += int(float(size) * _UNIT_BYTES[unit])
            entry[1] += 1
        if not totals:
            return None
        users = [MemoryUser(name, size, count) for name, (size, count) in totals.items()]
        return sorted(users, key=lambda u: -u.bytes)[:limit]
    except Exception:  # noqa: BLE001 - CONSTRAINT #6: a probe never crashes its caller
        return None


def _is_heavy(cmdline: Sequence[str], patterns: Sequence[str]) -> bool:
    joined = " ".join(cmdline)
    return any(p in joined for p in patterns)


def find_heavy_jobs(*, exclude_pids: Iterable[int] = (),
                    patterns: Sequence[str] = HEAVY_JOB_PATTERNS) -> Optional[list[HeavyJob]]:
    """Heavy jobs (see ``HEAVY_JOB_PATTERNS``) running outside our own process tree.

    Our own ancestors and descendants are excluded, so a nightly run never counts itself.
    Only one entry per job tree is returned (an xdist controller, not each of its workers),
    with the tree's total RSS. None if psutil is missing."""
    try:
        import psutil
    except ImportError:
        return None
    try:
        me = psutil.Process()
        skip = {me.pid, *exclude_pids}
        try:
            skip.update(p.pid for p in me.parents())
            skip.update(p.pid for p in me.children(recursive=True))
        except psutil.Error:
            pass
        heavy: dict[int, psutil.Process] = {}
        for proc in psutil.process_iter(["pid", "cmdline"]):
            try:
                if proc.pid in skip:
                    continue
                cmd = proc.info.get("cmdline") or []
                if cmd and _is_heavy(cmd, patterns):
                    heavy[proc.pid] = proc
            except psutil.Error:
                continue
        jobs: list[HeavyJob] = []
        for pid, proc in heavy.items():
            try:
                # A child of another heavy process is part of that job, not a new one.
                if any(parent.pid in heavy for parent in proc.parents()):
                    continue
                tree = [proc, *proc.children(recursive=True)]
                rss = 0
                for p in tree:
                    try:
                        rss += p.memory_info().rss
                    except psutil.Error:
                        pass
                jobs.append(HeavyJob(pid, rss, " ".join(proc.info.get("cmdline") or [])))
            except psutil.Error:
                continue
        return sorted(jobs, key=lambda j: -j.rss_bytes)
    except Exception:  # noqa: BLE001
        return None


def headroom_problem(snapshot: Optional[MemorySnapshot], *, min_available_gib: float,
                     max_pressure_level: int = 1,
                     heavy_jobs: Optional[Sequence[HeavyJob]] = None) -> Optional[str]:
    """Why a heavy job should NOT start now, or None if it may.

    ``snapshot=None`` (cannot measure) is not a problem here: see the module docstring."""
    if heavy_jobs:
        return (f"{len(heavy_jobs)} other heavy job(s) running: "
                + "; ".join(j.describe() for j in heavy_jobs[:3]))
    if snapshot is None:
        return None
    if snapshot.pressure_level is not None and snapshot.pressure_level > max_pressure_level:
        return f"memory pressure is {snapshot.pressure_name} ({snapshot.describe()})"
    if snapshot.available_gib < min_available_gib:
        return (f"only {snapshot.available_gib:.1f} GiB available, need {min_available_gib:.1f} "
                f"({snapshot.describe()})")
    return None
