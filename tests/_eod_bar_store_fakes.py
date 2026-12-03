"""Offline fakes for ``data/eod_bar_store.py`` tests (plan PR 2b).

* :class:`FakeVendor` stands in for ``fmp_client.historical_eod_full_range``
  (the store's one FMP call, with PR 2a's ``strict=`` / ``job=`` keywords): it
  serves FMP-shaped rows from per-(variant, symbol) frames and records every
  call, so a test can count requests exactly.
* :func:`install_fake_usage` installs a fake ``data.fmp_usage`` module (PR 2a's
  ledger) whose ``admit`` admits a configurable prefix or refuses.
* :func:`make_bars` builds synthetic OHLCV bars on NYSE sessions.

Nothing here touches the network or the real ``LOCAL_DATA_ROOT``.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

ET = ZoneInfo("America/New_York")


def et(y: int, m: int, d: int, hh: int = 20, mm: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=ET)


def sessions(start: str, end: str) -> pd.DatetimeIndex:
    from data.historical_store import _nyse_sessions

    return _nyse_sessions(pd.Timestamp(start), pd.Timestamp(end))


def make_bars(start: str, end: str, *, seed: int = 0, base: float = 100.0,
              volume: bool = True) -> pd.DataFrame:
    """Deterministic OHLCV bars on every NYSE session in ``[start, end]``."""
    idx = sessions(start, end)
    rng = np.random.default_rng(seed)
    close = base * np.exp(np.cumsum(rng.normal(0, 0.01, len(idx))))
    close = np.round(close, 4)
    open_ = np.round(close * (1 + rng.normal(0, 0.002, len(idx))), 4)
    high = np.round(np.maximum(open_, close) * 1.003, 4)
    low = np.round(np.minimum(open_, close) * 0.997, 4)
    vol = rng.integers(1_000, 1_000_000, len(idx)).astype("float64") if volume else np.full(len(idx), np.nan)
    df = pd.DataFrame({"Open": open_, "High": high, "Low": low, "Close": close, "Volume": vol}, index=idx)
    df.index.name = "date"
    return df


def to_payload(frame: pd.DataFrame) -> List[Dict[str, Any]]:
    """FMP ``/historical-price-eod/<variant>`` rows, newest first (FMP's order)."""
    rows = []
    for ts, r in frame.sort_index(ascending=False).iterrows():
        row = {"symbol": "X", "date": ts.strftime("%Y-%m-%d"), "adjOpen": float(r["Open"]),
               "adjHigh": float(r["High"]), "adjLow": float(r["Low"]), "adjClose": float(r["Close"])}
        if not pd.isna(r["Volume"]):
            row["volume"] = float(r["Volume"])
        rows.append(row)
    return rows


@dataclass
class Call:
    """One page request (``fmp_client.historical_eod``)."""

    symbol: str
    variant: str
    from_date: str
    to_date: str
    job: Any


@dataclass
class RangeCall:
    """One ``historical_eod_full_range`` call (the store's adapter)."""

    symbol: str
    variant: str
    from_date: str
    to_date: str
    strict: Any
    job: Any


@dataclass
class FakeVendor:
    """FMP behind ``fmp_client.historical_eod`` (one page; the real signature,
    ``job=`` included). The REAL ``historical_eod_full_range`` (PR 2a's strict
    paginator) runs on top of it.

    ``bars[(variant, symbol)]`` is FMP's current answer, served newest first and
    capped at ``page_cap`` rows per page (FMP silently serves only the newest
    ~5,000 rows of a longer window); ``errors[(variant, symbol)]`` (an exception,
    or a callable ``(call) -> exception | None``) makes that page raise.
    ``calls`` counts pages; ``range_calls`` the adapter's full-range calls."""

    bars: Dict[Tuple[str, str], pd.DataFrame] = field(default_factory=dict)
    errors: Dict[Tuple[str, str], Any] = field(default_factory=dict)
    calls: List[Call] = field(default_factory=list)
    range_calls: List[RangeCall] = field(default_factory=list)
    delay: float = 0.0
    page_cap: Optional[int] = None
    on_call: Optional[Callable[[Call], None]] = None
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def set(self, variant: str, symbol: str, frame: pd.DataFrame) -> None:
        self.bars[(variant, symbol)] = frame.copy()

    def __call__(self, symbol: str, *, variant: str, from_date: Optional[str] = None,
                 to_date: Optional[str] = None, job: Any = None) -> List[Dict[str, Any]]:
        call = Call(symbol, variant, from_date, to_date, job)
        with self._lock:
            self.calls.append(call)
        if self.on_call is not None:
            self.on_call(call)
        if self.delay:
            import time

            time.sleep(self.delay)
        err = self.errors.get((variant, symbol))
        if callable(err) and not isinstance(err, BaseException):
            err = err(call)
        if err is not None:
            raise err
        frame = self.bars.get((variant, symbol))
        if frame is None or frame.empty:
            return []
        window = frame.loc[(frame.index >= pd.Timestamp(from_date)) & (frame.index <= pd.Timestamp(to_date))]
        if self.page_cap is not None:
            window = window.iloc[-self.page_cap:]
        return to_payload(window)

    def calls_for(self, symbol: str, variant: Optional[str] = None) -> List[Call]:
        return [c for c in self.calls if c.symbol == symbol and (variant is None or c.variant == variant)]


@dataclass
class FakeJob:
    """The attributes of ``data.fmp_usage.Job`` the store reads."""

    name: str
    requested: List[str]
    admitted: List[str]
    reason: Optional[str] = None
    reserved_bytes: int = 0
    metered: bool = True
    closed: bool = False

    @property
    def complete(self) -> bool:
        return len(self.admitted) == len(self.requested)

    @property
    def refused(self) -> bool:
        return bool(self.requested) and not self.admitted

    def describe(self) -> str:
        return f"FMP job '{self.name}': admitted {len(self.admitted)}/{len(self.requested)} symbols"

    def close(self) -> None:
        self.closed = True


@dataclass
class FakeUsage:
    """``data.fmp_usage.admit`` stand-in with PR 2a's contract (never raises for
    budget; a refusal is a Job with no admitted symbol and a reason).
    ``admit_prefix`` caps the admitted prefix; ``refuse`` (a reason) refuses."""

    admit_prefix: Optional[int] = None
    refuse: Optional[str] = None
    jobs: List[FakeJob] = field(default_factory=list)
    requests: List[Tuple[str, List[Tuple[str, int]], Any, bool]] = field(default_factory=list)

    def admit(self, name: str, per_symbol_estimates: Any, refetch_allowance_mb: Any = 300,
              force: bool = False) -> FakeJob:
        est = list(per_symbol_estimates.items() if isinstance(per_symbol_estimates, dict) else per_symbol_estimates)
        self.requests.append((name, est, refetch_allowance_mb, force))
        keys = [k for k, _ in est]
        if self.refuse:
            job = FakeJob(name, keys, [], reason=self.refuse, closed=True)
        else:
            adm = keys if self.admit_prefix is None else keys[: self.admit_prefix]
            job = FakeJob(name, keys, adm, reason=None if adm == keys else "prefix only",
                          reserved_bytes=sum(b for k, b in est if k in set(adm)))
        self.jobs.append(job)
        return job


def install_fake_usage(monkeypatch: Any, usage: Optional[FakeUsage] = None) -> FakeUsage:
    """Replace ``data.fmp_usage.admit`` (the real module stays for everything
    else: the estimator, ``NotAdmitted``)."""
    usage = usage or FakeUsage()
    monkeypatch.setattr("data.fmp_usage.admit", usage.admit)
    return usage


def install_fake_vendor(monkeypatch: Any, vendor: Optional[FakeVendor] = None) -> FakeVendor:
    """Fake FMP at one page (``fmp_client.historical_eod``); the real strict
    paginator runs on top, spied so ``vendor.range_calls`` sees its keywords."""
    from data import fmp_client

    vendor = vendor or FakeVendor()
    real_range = fmp_client.historical_eod_full_range

    def spy(symbol, *, variant, from_date, to_date, max_requests=10, job=None, strict=False):
        with vendor._lock:
            vendor.range_calls.append(RangeCall(symbol, variant, from_date, to_date, strict, job))
        return real_range(symbol, variant=variant, from_date=from_date, to_date=to_date,
                          max_requests=max_requests, job=job, strict=strict)

    monkeypatch.setattr(fmp_client, "historical_eod", vendor)
    monkeypatch.setattr(fmp_client, "historical_eod_full_range", spy)
    return vendor


def metered_ledger(monkeypatch: Any, when: datetime, *, anchor: bool = True) -> None:
    """The REAL ``data.fmp_usage`` ledger, metered, on the per-test root the
    conftest isolates, with its clock at ``when``; ``anchor`` records a 0 MB
    dashboard anchor over a ledger that has run 10 days (else 30-day usage is
    unknown and every job is refused)."""
    import contextlib

    from data import fmp_usage
    from settings import settings

    now = when.timestamp()
    monkeypatch.setattr(settings, "FMP_USAGE_METER_ENABLED", True)
    monkeypatch.setattr(settings, "FMP_PLAN_BOOST_MB", 0)
    monkeypatch.setattr(settings, "FMP_PLAN_BOOST_UNTIL", None)
    monkeypatch.setattr(fmp_usage, "_clock", lambda: now)
    monkeypatch.setattr(fmp_usage, "_maybe_housekeep", lambda: None)
    if anchor:
        with contextlib.closing(fmp_usage._connect()) as c:
            c.execute("UPDATE meta SET value = ? WHERE key = 'ledger_started'", (repr(now - 10 * 86400),))
        fmp_usage.record_anchor(0, when.isoformat())


def pin_clock(monkeypatch: Any, when: datetime) -> None:
    monkeypatch.setattr("data.eod_bar_store._now_et", lambda: when)
