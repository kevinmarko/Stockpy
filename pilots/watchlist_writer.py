"""Append/remove operator-named tickers in ``watchlist.txt`` so the advisory
pipeline starts (or stops) tracking them.

Backs the Agentic Trading tab's Discovery "Watch" action: an operator taps a
discovered candidate and ``append_symbols`` appends it to ``watchlist.txt``,
the same file ``pipeline/advisory_inputs.py::load_watchlist()`` reads when
building the evaluation universe. It is the programmatic equivalent of the ``agentic-discovery``
skill's step-7 "track a candidate" flow (see that skill's docstring) — same
file, same uppercase/dedup/audit-comment conventions — so the two paths never
diverge.

``remove_symbols``/``record_fetch_failures`` are the other direction: the
3-strike rule ``ml/forecast_backfill.py`` uses to permanently drop a ticker
that neither FMP nor the fallback provider has been able to fetch data for
across 3 consecutive fetch cycles, tracked in a sibling
``watchlist_failures.json`` counter file next to ``watchlist.txt``.

Design constraints (mirrors :mod:`pilots.scan_config_store`):

* **Dependency-light** — stdlib only. Safe to import on the API path (never
  pulls in a heavy engine).
* **The ``WATCHLIST`` setting does not shadow the file:** the live universe
  builder (``pipeline.advisory_inputs.build_universe_detailed`` via
  ``data/portfolio_sync.py::load_env_watchlist``) takes the UNION of the two.
  The archived ``main.py`` gave ``WATCHLIST`` precedence, and this module used
  to refuse every append while ``WATCHLIST`` was set on that basis (sw206,
  2026-11); it no longer does. :class:`WatchlistEnvPrecedenceError` is kept
  only so existing ``except`` clauses still import; nothing raises it.
* **Writes are locked across threads and processes** (:func:`file_lock`): the
  daemon, the Pilots API and ``ml/forecast_backfill.py`` all rewrite this file.
* Appending never places an order and is not retroactive — it takes effect on
  the next daemon / ``main_orchestrator.py`` universe build.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from settings import settings
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, List, Optional

logger = logging.getLogger(__name__)

__all__ = [
    "WatchlistWriteError",
    "WatchlistEnvPrecedenceError",
    "InvalidSymbolError",
    "WatchlistLockTimeoutError",
    "file_lock",
    "resolve_watchlist_path",
    "WatchlistAppendResult",
    "append_symbols",
    "remove_symbols",
    "is_valid_symbol",
    "record_fetch_failures",
    "DEFAULT_WATCHLIST_PATH",
]

# Same relative path ``pipeline.advisory_inputs.WATCHLIST_FILE`` reads (CWD-relative — the
# Pilots API and the daemon both run from the repo root), so a write here is read back there.
DEFAULT_WATCHLIST_PATH = Path("watchlist.txt")

# A conservative ticker shape: 1-6 letters, optional ``.``/``-`` class suffix
# (e.g. BRK.B, RDS-A). Deliberately strict — this value is written to a file the
# universe builder trusts, so a malformed token is rejected, never sanitized
# into something plausible (CONSTRAINT #4).
_SYMBOL_RE = re.compile(r"^[A-Z]{1,6}([.\-][A-Z]{1,4})?$")


# Threads of one process (the Pilots API's Watch action and the daemon's
# discovery auto-watch step) queue here; other processes at the flock sidecar.
_WRITE_LOCK = threading.Lock()
_LOCK_TIMEOUT_SECONDS = 30.0
_LOCK_POLL_SECONDS = 0.05


class WatchlistWriteError(Exception):
    """Base class for watchlist-append failures (stable ``tag`` for the frontend)."""

    tag = "watchlist_write_error"


class WatchlistEnvPrecedenceError(WatchlistWriteError):
    """No longer raised (sw206, 2026-11): the live universe builder unions
    ``WATCHLIST`` with ``watchlist.txt``, so the file is never ignored. Kept
    so existing callers' ``except`` clauses still import."""

    tag = "watchlist_env_precedence"


class InvalidSymbolError(WatchlistWriteError):
    """A submitted symbol does not match the accepted ticker shape."""

    tag = "invalid_symbol"


class WatchlistLockTimeoutError(WatchlistWriteError):
    """Another writer held the file's lock for longer than the timeout."""

    tag = "watchlist_lock_timeout"


@dataclass(frozen=True)
class WatchlistAppendResult:
    """Outcome of an append: which symbols were newly added vs. already present."""

    added: List[str] = field(default_factory=list)
    already_present: List[str] = field(default_factory=list)
    watchlist_file: str = str(DEFAULT_WATCHLIST_PATH)


def _normalize(symbol: str) -> str:
    return str(symbol or "").strip().upper()


def is_valid_symbol(symbol: str) -> bool:
    """True when ``symbol`` (any case) has the accepted ticker shape."""
    return bool(_SYMBOL_RE.match(_normalize(symbol)))


def resolve_watchlist_path(path: Optional[Path] = None) -> Path:
    """The watchlist file a writer acts on: ``path``, else
    :data:`DEFAULT_WATCHLIST_PATH`. Every read-before-write and write goes
    through here, so the root ``conftest.py`` can keep tests off the real file."""
    return Path(path) if path is not None else DEFAULT_WATCHLIST_PATH


@contextlib.contextmanager
def file_lock(target: Path, thread_lock: Any) -> Iterator[None]:
    """Hold ``thread_lock`` and an exclusive ``fcntl.flock`` on the sidecar
    ``<target>.lock`` (symlinks resolved). The sidecar, never ``target``, is
    locked because ``target`` is replaced on rewrite. Not re-entrant. Raises
    :class:`WatchlistLockTimeoutError` instead of waiting forever."""
    lock_path = os.path.realpath(target) + ".lock"
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    with thread_lock, open(lock_path, "a", encoding="utf-8") as handle:
        deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise WatchlistLockTimeoutError(
                        f"{lock_path} stayed locked for {_LOCK_TIMEOUT_SECONDS:g}s."
                    ) from None
                time.sleep(_LOCK_POLL_SECONDS)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _existing_tickers(path: Path) -> List[str]:
    """Uppercase tickers already in the file (non-comment, non-blank lines)."""
    if not path.exists():
        return []
    out: List[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        out.append(stripped.upper())
    return out


def append_symbols(
    symbols: List[str],
    path: Optional[Path] = None,
    *,
    watchlist_env: Optional[str] = None,
    clock: Optional[object] = None,
    label: str = "Agentic Trading (watch)",
) -> WatchlistAppendResult:
    """Append *symbols* to ``watchlist.txt`` (uppercase, deduped, audit-commented).

    Parameters
    ----------
    symbols:
        Tickers to track. Validated against :data:`_SYMBOL_RE`; an invalid one
        raises :class:`InvalidSymbolError` BEFORE any write (all-or-nothing —
        never a partial append that leaves the file half-updated).
    path:
        Override the target file (tests pass a ``tmp_path``). ``None`` ->
        :data:`DEFAULT_WATCHLIST_PATH`.
    watchlist_env:
        Accepted for compatibility and ignored: ``WATCHLIST`` is unioned with
        the file by the live universe builder, so it never blocks an append
        (sw206, 2026-11).
    clock:
        Injectable zero-arg callable returning a ``datetime`` (tests), for a
        deterministic audit comment. ``None`` -> ``datetime.now(timezone.utc)``.
    label:
        Who added the block, written into the audit comment.

    Returns
    -------
    WatchlistAppendResult
        ``added`` (newly written, in submission order) and ``already_present``
        (skipped as duplicates, case-insensitive) — never a fabricated success.
    """
    target = resolve_watchlist_path(path)
    del watchlist_env  # sw206: WATCHLIST is unioned with the file, never a block

    normalized: List[str] = []
    for raw in symbols:
        sym = _normalize(raw)
        if not _SYMBOL_RE.match(sym):
            raise InvalidSymbolError(f"{raw!r} is not a valid ticker symbol.")
        normalized.append(sym)

    with file_lock(target, _WRITE_LOCK):
        existing = set(_existing_tickers(target))
        added: List[str] = []
        already_present: List[str] = []
        seen_this_call: set = set()
        for sym in normalized:
            if sym in existing or sym in seen_this_call:
                already_present.append(sym)
                continue
            added.append(sym)
            seen_this_call.add(sym)

        if added:
            now = (clock() if callable(clock) else datetime.now(timezone.utc))
            stamp = now.strftime("%Y-%m-%d")
            target.parent.mkdir(parents=True, exist_ok=True)
            # Append (create if missing), preserving the file's existing
            # ``#``-comment convention with an auditable provenance line.
            needs_leading_newline = target.exists() and target.stat().st_size > 0
            block = ["\n"] if needs_leading_newline else []
            block.append(f"# added via {label} on {stamp} UTC\n")
            block.extend(f"{sym}\n" for sym in added)
            with target.open("a", encoding="utf-8") as fh:
                fh.write("".join(block))

    return WatchlistAppendResult(
        added=added,
        already_present=already_present,
        watchlist_file=str(target),
    )


def _drop_empty_header_blocks(lines: List[str], prefix: str) -> List[str]:
    """*lines* without any comment line that starts with *prefix* and has no
    ticker under it (its block runs to the next comment line or the end), and
    without the single blank spacer line right before such a header. Every
    other comment, blank line and ticker is kept as is."""
    drop: set = set()
    for i, line in enumerate(lines):
        if not line.strip().startswith(prefix):
            continue
        has_ticker = False
        for nxt in lines[i + 1:]:
            stripped = nxt.strip()
            if stripped.startswith("#"):
                break
            if stripped:
                has_ticker = True
                break
        if has_ticker:
            continue
        drop.add(i)
        if i > 0 and not lines[i - 1].strip():
            drop.add(i - 1)
    return [line for i, line in enumerate(lines) if i not in drop]


def remove_symbols(
    symbols: List[str],
    path: Optional[Path] = None,
    *,
    empty_header_prefix: Optional[str] = None,
) -> List[str]:
    """Remove *symbols* from ``watchlist.txt``, preserving every comment and
    blank line. Symbols not present in the file are silently ignored.

    ``empty_header_prefix``: when given, a write also drops each comment line
    starting with it whose block has no ticker left (and its blank spacer), so
    a caller's own ``# added via ...`` headers do not pile up empty. Nothing
    else is touched, and with no symbol removed nothing is written.

    Returns the (normalized, deduped) subset of *symbols* that was actually
    present and removed — never a fabricated success for a no-op write
    (CONSTRAINT #4). A missing file or an empty/all-blank *symbols* list is
    also a no-op and returns ``[]``.
    """
    target = resolve_watchlist_path(path)
    normalized = {_normalize(sym) for sym in symbols if _normalize(sym)}
    if not target.exists() or not normalized:
        return []

    with file_lock(target, _WRITE_LOCK):
        lines = target.read_text(encoding="utf-8").splitlines()
        new_lines = []
        removed: set = set()
        for line in lines:
            stripped = line.strip()
            if stripped and not stripped.startswith("#") and stripped.upper() in normalized:
                removed.add(stripped.upper())
                continue
            new_lines.append(line)

        if not removed:
            return []

        if empty_header_prefix:
            new_lines = _drop_empty_header_blocks(new_lines, empty_header_prefix)

        # Write back, ensure trailing newline
        content = "\n".join(new_lines)
        if content:
            content += "\n"
        _replace_file(target, content)
    return sorted(removed)


def _replace_file(target: Path, content: str) -> None:
    """Atomically replace ``target`` (temp file + ``os.replace``), keeping its
    mode and writing through a symlink rather than over it."""
    real = Path(os.path.realpath(target))
    fd, tmp = tempfile.mkstemp(dir=str(real.parent), prefix=real.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        shutil.copymode(real, tmp)
        os.replace(tmp, real)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def record_fetch_failures(
    symbols: List[str],
    max_failures: int = 3,
    watchlist_path: Optional[Path] = None,
    failure_file_path: Optional[Path] = None,
    succeeded_symbols: Optional[List[str]] = None,
) -> List[str]:
    """Record a fetch-failure "strike" for each of *symbols* and permanently
    drop any that reach *max_failures* CONSECUTIVE failures from
    ``watchlist.txt`` (the 3-strike rule).

    ``succeeded_symbols`` — tickers that DID return real data in the same
    fetch cycle — reset their strike counter to zero first, in the same
    read-modify-write pass. Without this, a ticker that fails once, then
    succeeds for weeks, then fails again would resume counting from its old
    strike total instead of starting over, silently turning "3 consecutive
    failures" into "3 failures ever" and removing a ticker that is mostly
    healthy. Pass the full set of tickers that were actually attempted this
    cycle (both hits and misses) so counters stay accurate either way.

    Returns the (normalized) list of symbols permanently removed this call.
    Never raises — a corrupt/unreadable ``watchlist_failures.json`` resets to
    an empty counter (logged) rather than blocking the pipeline, matching
    this module's dead-letter-resilience convention elsewhere.
    """
    if not symbols and not succeeded_symbols:
        return []

    target_watchlist = resolve_watchlist_path(watchlist_path)
    target_failures = (
        failure_file_path if failure_file_path is not None
        else target_watchlist.parent / "watchlist_failures.json"
    )

    # Load existing failures
    failures: dict = {}
    if target_failures.exists():
        try:
            loaded = json.loads(target_failures.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                failures = loaded
            else:
                logger.warning("watchlist_failures.json is not a JSON object, resetting.")
        except Exception:
            logger.warning("Failed to parse watchlist_failures.json, resetting.")

    changed = False
    for sym in succeeded_symbols or []:
        normalized_sym = _normalize(sym)
        if normalized_sym and failures.pop(normalized_sym, None) is not None:
            changed = True

    dropped_symbols: List[str] = []
    for sym in symbols:
        normalized_sym = _normalize(sym)
        if not normalized_sym:
            continue
        failures[normalized_sym] = failures.get(normalized_sym, 0) + 1
        changed = True

        if failures[normalized_sym] >= max_failures:
            dropped_symbols.append(normalized_sym)
            del failures[normalized_sym]

    if changed:
        target_failures.parent.mkdir(parents=True, exist_ok=True)
        target_failures.write_text(json.dumps(failures, indent=2, sort_keys=True), encoding="utf-8")

    # Actually remove the dropped symbols. The universe builder unions the
    # WATCHLIST setting with watchlist.txt (sw206, 2026-11), so the removal
    # only stops tracking a symbol that is not ALSO listed in WATCHLIST; say
    # so for exactly those symbols.
    if dropped_symbols:
        removed = remove_symbols(dropped_symbols, path=target_watchlist)
        # Same token rule as data.portfolio_sync.load_env_watchlist.
        env_symbols = {
            _normalize(re.split(r"\s#", t, maxsplit=1)[0])
            for t in str(settings.WATCHLIST or "").split(",")
        } - {""}
        still_tracked = sorted(set(dropped_symbols) & env_symbols)
        if still_tracked:
            logger.warning(
                "Removed %s from watchlist.txt after %d consecutive fetch "
                "failures, but %s also appear in the WATCHLIST setting, which "
                "the universe builder unions with the file -- the pipeline will "
                "keep evaluating them until WATCHLIST is updated too.",
                removed, max_failures, still_tracked,
            )

    return dropped_symbols
