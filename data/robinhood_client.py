"""RobinhoodClient API wrapper around robin_stocks: a worker-only login() and the watchlist discovery helpers (discover_watchlists, _file_tickers, ...) that data/portfolio_sync.py uses, with stdout-noise suppression."""

# =============================================================================
# MODULE: ROBINHOOD CLIENT
# File: data/robinhood_client.py
#
# Description
# -----------
# Robinhood watchlist discovery for data/portfolio_sync.py:
#
#   - ``discover_watchlists(client)`` returns ``{watchlist_name: [tickers]}``.
#     Reads every watchlist via robin_stocks' ``get_all_watchlists()`` and
#     ``get_watchlist_by_name()``; never raises on per-watchlist parse errors —
#     a single bad list is logged and skipped (dead-letter resilience).
#
#   - ``_file_tickers`` / ``_watchlist_files_from_env`` read plain-text
#     watchlist files (one ticker/line, ``#`` = comment), including the
#     colon-separated ``SYNC_WATCHLIST_FILES`` setting.
#
# Holdings are NOT read here. The account (positions, cost basis, dividends)
# comes from data/robinhood_portfolio.py::fetch_account_snapshot. The old
# ``RobinhoodClient.fetch_positions`` and ``discover_universe`` were removed in
# 2026-11: nothing in production called them, ``login()`` only succeeds inside
# the isolated login worker, and fetch_positions turned an unknown average
# cost or a failed dividends read into 0.0 (CONSTRAINT #4).
#
# Discovery short-circuits cleanly when the client is not authenticated,
# returning empty containers instead of raising — they must never crash the
# orchestrator or the GUI.
# =============================================================================

from __future__ import annotations

import io
import logging
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional

import robin_stocks.robinhood as r

# robin_stocks prints HTTP errors via `print(message, file=helper.get_output())`
# rather than raising or using `logging`.  Robinhood's
# `midlands/lists/items/?list_id=<UUID>` endpoint returns 400 for certain
# system-curated watchlists (e.g. "100 Most Popular", algorithm-driven lists),
# and that produces a flood of unactionable noise on stdout for every account.
# We re-route robin_stocks' output to an in-memory buffer during discovery so
# the noise disappears while still capturing it for debug-level logging.
try:  # pragma: no cover — import is best-effort; downgrade to no-op on failure.
    from robin_stocks.robinhood import helper as _rs_helper  # type: ignore
except Exception:  # noqa: BLE001
    _rs_helper = None  # type: ignore[assignment]

from settings import settings

logger = logging.getLogger("RobinhoodClient")


@contextmanager
def _suppress_rs_output() -> Iterator[io.StringIO]:
    """Redirect robin_stocks' internal ``print``-based error output.

    robin_stocks emits HTTP errors via ``print(msg, file=helper.get_output())``;
    setting the output to a ``StringIO`` swallows the spam from endpoints that
    return 400 for read-only system watchlists.  The captured text is yielded
    so the caller can log it at DEBUG if desired.
    """
    if _rs_helper is None:
        yield io.StringIO()
        return
    buf = io.StringIO()
    prev = _rs_helper.get_output()
    _rs_helper.set_output(buf)
    try:
        yield buf
    finally:
        _rs_helper.set_output(prev)

# SYNC_WATCHLIST_FILES: colon-separated list of additional plain-text
# watchlist files (settings.SYNC_WATCHLIST_FILES). Each file holds one
# ticker per line; '#' begins a comment. Empty / missing files are skipped
# silently.


class RobinhoodClient:
    """Encapsulates Robinhood login and watchlist reads.

    Authentication falls back to interactive MFA prompting (no ``mfa_code``
    supplied). ``robin-stocks`` >= 3.4 removed the legacy ``by_sms=`` kwarg —
    the library prompts the terminal for the MFA code automatically when none
    is provided. For TOTP-based read-only account snapshots see
    :mod:`data.robinhood_portfolio`.
    """

    def __init__(self) -> None:
        self.username: Optional[str] = settings.ROBINHOOD_USERNAME
        self.password: Optional[str] = settings.ROBINHOOD_PASSWORD
        self.is_authenticated: bool = False

    def login(self) -> bool:
        """Authenticate with Robinhood. Refuses outside the isolated device-
        approval login worker (data.robinhood_login_worker) -- calling
        r.login() directly in this (or any other) unprotected process risks
        hanging forever on robin_stocks' own no-timeout device-approval prompt
        loop. Only data.robinhood_login_worker ever sets RH_LOGIN_WORKER=1, and
        nothing currently routes THIS class's login through that worker, so in
        practice this always returns False now -- watchlist discovery in
        gui/panels/live_inventory.py already treats that as best-effort."""
        if os.environ.get("RH_LOGIN_WORKER") != "1":
            logger.info(
                "RobinhoodClient.login() skipped: only safe inside the isolated "
                "device-approval login worker. Robinhood watchlist discovery "
                "will be unavailable this run."
            )
            return False
        if not self.username or not self.password:
            logger.info("Robinhood credentials missing. Skipping Robinhood integration.")
            return False

        try:
            login_result = r.login(self.username, self.password)
            if login_result and "access_token" in login_result:
                self.is_authenticated = True
                logger.info("Successfully authenticated with Robinhood.")
                return True
            logger.warning("Robinhood authentication failed.")
            return False
        except Exception as exc:  # noqa: BLE001 - login network errors are non-fatal upstream
            logger.error("Robinhood login error: %s", exc)
            return False

    # ------------------------------------------------------------------
    # Task 1.4 — Automated ticker discovery
    # ------------------------------------------------------------------

    def list_watchlist_names(self) -> List[str]:
        """Return the names of every Robinhood "Lists" entry on the account.

        Returns an empty list (never raises) when unauthenticated or when the
        robin_stocks call fails — discovery is best-effort and must not crash
        the orchestrator.
        """
        if not self.is_authenticated:
            return []
        try:
            with _suppress_rs_output() as buf:
                wl_raw = r.get_all_watchlists() or {}
            captured = buf.getvalue().strip()
            if captured:
                logger.debug("robin_stocks output during get_all_watchlists: %s", captured)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not list Robinhood watchlists: %s", exc)
            return []

        names: List[str] = []
        # robin_stocks returns {"results": [{"display_name": "...", ...}, ...]}
        # but older fixtures may return a bare list; accept both shapes.
        results = wl_raw.get("results", wl_raw) if isinstance(wl_raw, dict) else wl_raw
        if not isinstance(results, list):
            return []
        for entry in results:
            if not isinstance(entry, dict):
                continue
            name = entry.get("display_name") or entry.get("name")
            if name:
                names.append(str(name).strip())
        return names


def _sanitize_tickers(raw: Iterable[object]) -> List[str]:
    """Uppercase, strip, dedupe, sort an iterable of ticker-like values.

    Non-string entries are silently dropped — the goal is a clean symbol list,
    not a parser.  Order is deterministic (sorted) so callers can diff runs.
    """
    out: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        s = item.strip().upper()
        if s and not s.startswith("#"):
            out.add(s)
    return sorted(out)


def _watchlist_tickers(name: str) -> List[str]:
    """Return the tickers in a single Robinhood watchlist by display name.

    Per-list failures (deleted list, transient network) are logged and yield an
    empty list — they must not propagate to the discovery caller.
    """
    try:
        # Suppress robin_stocks' stdout error prints for endpoints that return
        # 400 on system-curated lists (a known Robinhood API quirk); the
        # function still returns None/empty in that case and we degrade silently.
        with _suppress_rs_output() as buf:
            rows = r.get_watchlist_by_name(name) or []
        captured = buf.getvalue().strip()
        if captured:
            logger.debug(
                "robin_stocks output during get_watchlist_by_name(%r): %s",
                name, captured,
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not read Robinhood watchlist %r: %s", name, exc)
        return []

    syms: List[str] = []
    # robin_stocks shape: list[{"symbol": "AAPL", ...}, ...]; tolerate dict-of-results.
    if isinstance(rows, dict):
        rows = rows.get("results", [])
    if not isinstance(rows, list):
        return []
    for row in rows:
        if isinstance(row, dict) and row.get("symbol"):
            syms.append(str(row["symbol"]))
        elif isinstance(row, str):
            syms.append(row)
    return _sanitize_tickers(syms)


def discover_watchlists(client: RobinhoodClient) -> Dict[str, List[str]]:
    """Return ``{watchlist_name: [tickers]}`` across every Robinhood list.

    Empty mapping is returned when the client is not authenticated; the caller
    can then fall back to local files / DEFAULT_TICKERS.  Per-list failures are
    swallowed (logged) so one bad list cannot break the whole discovery run.
    """
    if not client.is_authenticated:
        return {}

    out: Dict[str, List[str]] = {}
    for name in client.list_watchlist_names():
        out[name] = _watchlist_tickers(name)
    return out


def _file_tickers(path: Path) -> List[str]:
    """Read tickers from a plain-text file (one per line, '#' = comment)."""
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not read watchlist file %s: %s", path, exc)
        return []
    return _sanitize_tickers(lines)


def _watchlist_files_from_env() -> List[Path]:
    """Parse the ``SYNC_WATCHLIST_FILES`` setting into a list of Paths.

    Colon-separated to match shell PATH conventions; whitespace and empty
    components are dropped.  Missing files are not validated here — caller
    decides whether to warn (we want headless CI runs to tolerate absences).

    Reads via the ``settings`` singleton, not ``os.environ`` — pydantic-
    settings loads ``.env`` into Settings only, never into the real process
    environment.
    """
    raw = (settings.SYNC_WATCHLIST_FILES or "").strip()
    if not raw:
        return []
    return [Path(p.strip()).expanduser() for p in raw.split(":") if p.strip()]
