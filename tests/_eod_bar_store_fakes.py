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

import sys
import threading
import types
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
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
    symbol: str
    variant: str
    from_date: str
    to_date: str
    strict: Any
    job: Any


@dataclass
class FakeVendor:
    """``historical_eod_full_range`` replacement. ``bars[(variant, symbol)]``
    is FMP's current answer; ``errors[(variant, symbol)]`` (an exception or a
    callable ``(call) -> exception | None``) makes that symbol's request raise."""

    bars: Dict[Tuple[str, str], pd.DataFrame] = field(default_factory=dict)
    errors: Dict[Tuple[str, str], Any] = field(default_factory=dict)
    calls: List[Call] = field(default_factory=list)
    delay: float = 0.0
    on_call: Optional[Callable[[Call], None]] = None
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def set(self, variant: str, symbol: str, frame: pd.DataFrame) -> None:
        self.bars[(variant, symbol)] = frame.copy()

    def __call__(self, symbol: str, *, variant: str, from_date: str, to_date: str, strict: Any = None,
                 job: Any = None, **_: Any) -> List[Dict[str, Any]]:
        call = Call(symbol, variant, from_date, to_date, strict, job)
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
        return to_payload(window)

    def calls_for(self, symbol: str, variant: Optional[str] = None) -> List[Call]:
        return [c for c in self.calls if c.symbol == symbol and (variant is None or c.variant == variant)]


@dataclass
class FakeJob:
    name: str
    admitted: List[str]
    closed: bool = False
    reserved_bytes: Optional[int] = None

    def close(self) -> None:
        self.closed = True


@dataclass
class FakeUsage:
    """``data.fmp_usage`` stand-in. ``admit_prefix`` caps the admitted prefix
    length; ``refuse`` (a cause string) refuses the whole job."""

    admit_prefix: Optional[int] = None
    refuse: Optional[str] = None
    jobs: List[FakeJob] = field(default_factory=list)
    requests: List[Tuple[str, List[Tuple[str, int]], Any, bool]] = field(default_factory=list)

    def admit(self, name: str, per_symbol_estimates: Sequence[Tuple[str, int]], refetch_allowance_mb: Any = 300,
              force: bool = False) -> FakeJob:
        est = list(per_symbol_estimates)
        self.requests.append((name, est, refetch_allowance_mb, force))
        if self.refuse:
            exc = RuntimeError(f"refused: {self.refuse}")
            exc.cause = self.refuse  # type: ignore[attr-defined]
            raise exc
        keys = [k for k, _ in est]
        if self.admit_prefix is not None:
            keys = keys[: self.admit_prefix]
        job = FakeJob(name, keys, reserved_bytes=sum(b for k, b in est if k in set(keys)))
        self.jobs.append(job)
        return job


def install_fake_usage(monkeypatch: Any, usage: Optional[FakeUsage] = None) -> FakeUsage:
    usage = usage or FakeUsage()
    mod = types.ModuleType("data.fmp_usage")
    mod.admit = usage.admit  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "data.fmp_usage", mod)
    return usage


def install_fake_vendor(monkeypatch: Any, vendor: Optional[FakeVendor] = None) -> FakeVendor:
    vendor = vendor or FakeVendor()
    monkeypatch.setattr("data.fmp_client.historical_eod_full_range", vendor)
    return vendor


def pin_clock(monkeypatch: Any, when: datetime) -> None:
    monkeypatch.setattr("data.eod_bar_store._now_et", lambda: when)
