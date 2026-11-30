"""Data-transfer objects (MarketBarDTO, FundamentalDataDTO, MacroEconomicDTO, RobinhoodPositionDTO) that all market / fundamental / macro data must be coerced into before entering calculation code. The parsers also normalize messy upstream strings (currency symbols, %, 'N/A', padding); MacroEconomicDTO also encodes the rules-based regime and HMM-agreement kill-switch logic."""

# =============================================================================
# MODULE: DATA TRANSFER OBJECTS (DTO) REGISTRY
# File: dto_models.py
# Description: Defines the structures used to safely transfer data between
#              the data acquisition layer and the mathematical engines.
# =============================================================================

from typing import Optional, Dict, Any
from datetime import datetime
from functools import cached_property
from dataclasses import dataclass
import math
import logging

logger = logging.getLogger("DTO_Validator")


def normalize_yfinance_dividend_yield(info: Dict[str, Any]) -> Dict[str, Any]:
    """Convert yfinance's percent-style ``dividendYield`` to the fraction the
    rest of the platform expects, mutating and returning ``info``.

    yfinance (the pinned 1.5.1, verified against ``dividendRate / price``)
    returns ``dividendYield`` as a **percent** — e.g. ``2.57`` for a 2.57%
    yield. Every other ingestion path produces a **fraction**: the FMP path
    divides by 100 explicitly, ``BaseDTO._to_float("2.57%")`` yields ``0.0257``,
    and the mock engines use fractions (``0.02``). Without this normalization a
    yfinance-sourced holding's yield is ~100× too large, which:

      * makes the Gordon fair value (``annual_dividend = price * yield``) ~100×
        too high, and
      * trips the dividend HOLD-bias and ``dividend_yield > 0.03`` score gates
        for essentially every dividend payer.

    Only a finite, non-bool numeric value is divided. A string such as
    ``"2.57%"`` is left untouched so the percent-aware ``_to_float`` path is the
    sole converter and the value can never be double-divided.
    """
    dy = info.get("dividendYield")
    if (
        isinstance(dy, (int, float))
        and not isinstance(dy, bool)
        and math.isfinite(float(dy))
        and dy
    ):
        info["dividendYield"] = float(dy) / 100.0
    return info


class BaseDTO:
    """Base class providing safe data parsing and conversion utilities for all DTOs."""
    
    @staticmethod
    def _to_float(value: Any, default: float = 0.0) -> float:
        """Coerces raw input into a safe float, handling formatting issues like '$' or '%'."""
        if value is None:
            return default
        if isinstance(value, (int, float)):
            return float(value)
        
        # String cleansing
        clean_str = str(value).strip().replace("$", "").replace(",", "")
        if "N/A" in clean_str.upper() or not clean_str:
            return default
            
        if "%" in clean_str:
            try:
                return float(clean_str.replace("%", "")) / 100.0
            except ValueError:
                return default
                
        try:
            return float(clean_str)
        except ValueError:
            logger.warning(f"Could not convert '{value}' to float. Falling back to {default}.")
            return default

    @staticmethod
    def _to_int(value: Any, default: int = 0) -> int:
        """Coerces raw input into a safe integer."""
        if value is None:
            return default
        if isinstance(value, (int, float)):
            return int(value)
        try:
            clean_str = str(value).strip().replace(",", "")
            return int(float(clean_str))
        except ValueError:
            return default


# =============================================================================
# 1. MARKET DATA DTO
# =============================================================================
class MarketBarDTO(BaseDTO):
    """
    Represents a single pricing interval (bar) for an asset.
    Enforces strict mathematical boundary validation upon initialization.
    """
    def __init__(self, date: datetime, ticker: str, open_price: float, 
                 high_price: float, low_price: float, close_price: float, volume: int):
        self.date: datetime = date
        self.ticker: str = ticker.upper().strip()
        self.open: float = self._to_float(open_price)
        self.high: float = self._to_float(high_price)
        self.low: float = self._to_float(low_price)
        self.close: float = self._to_float(close_price)
        self.volume: int = self._to_int(volume)

        # Enforce physical pricing boundaries
        if self.high < self.low:
            logger.error(f"Malformed pricing for {self.ticker}: High ({self.high}) is lower than Low ({self.low}). Coercing High=Low.")
            self.high = self.low

        if not (self.low <= self.open <= self.high) or not (self.low <= self.close <= self.high):
            logger.warning(f"Open/Close for {self.ticker} on {self.date} fell outside High-Low bounds. Normalizing boundaries.")
            self.open = max(self.low, min(self.high, self.open))
            self.close = max(self.low, min(self.high, self.close))

    def __repr__(self) -> str:
        return f"<MarketBarDTO {self.ticker} @ {self.date.strftime('%Y-%m-%d')} - C: ${self.close:.2f}>"


# =============================================================================
# 2. FUNDAMENTAL DATA DTO
# =============================================================================
class FundamentalDataDTO(BaseDTO):
    """
    Standardized, strictly typed representation of an asset's fundamental sheet.
    Self-calculates intrinsic valuations like Graham numbers and payout health metrics.
    """
    # "Not reported" marker for the per-share / dividend fields below. NaN, not
    # None: these attributes are read as plain floats by code outside the
    # signal modules (strategy_engine's range builder `graham_val > 0` and its
    # STRONG BUY advice f-string, processing_engine's `dividend_yield > 0.03`
    # and research_engine's valuation math), where NaN compares False and
    # formats as "nan" but None raises TypeError and would dead-letter the
    # ticker. Every pandas/JSON writer in the pipeline already maps NaN to
    # null (`main_orchestrator._json_safe`, `execution/queue_builder._json_safe`,
    # DataFrame.to_sql). Check with `FundamentalDataDTO.is_reported(x)`.
    NOT_REPORTED: float = float("nan")

    def __init__(self, ticker: str, pe_ratio: Optional[float], pb_ratio: Optional[float],
                 dividend_yield: Optional[float], book_value: Optional[float],
                 eps_trailing: Optional[float], dividend_growth_rate: Optional[float],
                 payout_ratio: Optional[float], sector: str, company_name: str,
                 market_cap: Optional[float] = None, price: Optional[float] = None,
                 beta: Optional[float] = None):
        self.ticker: str = ticker.upper().strip()
        self.company_name: str = company_name.strip() if company_name else "Unknown Asset"
        self.sector: str = sector.strip() if sector else "N/A"
        
        # Valuation Metrics
        self.pe_ratio: Optional[float] = self._to_float(pe_ratio, None) if pe_ratio is not None else None
        self.pb_ratio: Optional[float] = self._to_float(pb_ratio, None) if pb_ratio is not None else None
        # Missing fundamentals are NOT negative evidence (CONSTRAINT #4): a
        # value the vendor did not report (None, "N/A", unparseable, NaN) is
        # stored as NaN, never 0.0. A 0.0 here would score like a measured
        # zero -- a missing EPS used to earn graham_value's "-5 No Intrinsic
        # Graham Value possible", the same as a real loss-maker, and a missing
        # payout ratio read as "Sustainable Dividend +10". An explicit 0.0
        # passed by a caller is kept as a measured 0.0.
        self.book_value: float = self._to_float(book_value, self.NOT_REPORTED)
        self.eps_trailing: float = self._to_float(eps_trailing, self.NOT_REPORTED)
        
        # Dividend & Dividend Growth Model Parameters
        self.dividend_yield: float = self._to_float(dividend_yield, self.NOT_REPORTED)
        self.dividend_growth_rate: float = self._to_float(dividend_growth_rate, self.NOT_REPORTED)
        self.payout_ratio: float = self._to_float(payout_ratio, self.NOT_REPORTED)

        # Identity & Price info. Not reported -> NaN (CONSTRAINT #4): a missing
        # market cap used to read as a measured $0, a missing price as $0 (the
        # dividend payback horizon then reported its "never pays back" 99-year
        # sentinel) and a missing beta as a plausible 1.0. Every reader is
        # NaN-safe: processing_engine guards ``market_cap > 0`` / compares
        # ``beta < 1.0`` (False on NaN), multifactor's microcap filter fills
        # NaN market cap with 0.0 exactly as before, compile_dashboard falls
        # back to the technical price when Price_Fund is not > 0. An explicit
        # 0.0 passed by a caller is kept as a measured 0.0.
        self.market_cap: float = self._to_float(market_cap, self.NOT_REPORTED)
        self.price: float = self._to_float(price, self.NOT_REPORTED)
        self.beta: float = self._to_float(beta, self.NOT_REPORTED)

        # Research-engine / FMP health overlay attributes (no reader in the
        # pipeline today): NaN when not reported, never 0.0.
        self.held_percent_institutions: float = self.NOT_REPORTED
        self.institutional_change: float = self.NOT_REPORTED
        self.debt_to_equity: float = self.NOT_REPORTED
        # Missing solvency & health data must be None / NaN (CONSTRAINT #4), never a fabricated 0.0.
        self.current_ratio: float = float("nan")
        self.altman_z_score: Optional[float] = None
        self.piotroski_f_score: Optional[int] = None
        self.net_debt_ebitda: Optional[float] = None
        self.fcf_yield: Optional[float] = None
        self.days_to_earnings: Optional[int] = None


    # Dividend-growth (DGR) measurement constants -- see
    # ``_calculate_dividend_growth_rate`` for the rule they parameterize.
    _DGR_DAYS_PER_YEAR: float = 365.25
    _DGR_MAX_YEARS: int = 5               # longest CAGR span tried
    _DGR_FREQ_LOOKBACK_YEARS: float = 3.0  # payments used to infer the frequency
    _DGR_STALE_INTERVALS: float = 1.5     # stale after 1.5 payment intervals ...
    _DGR_STALE_MARGIN_DAYS: float = 30.0  # ... plus this margin, with no payment
    _DGR_CLAMP: tuple = (-0.20, 0.15)
    # Special-dividend screen: a payment is a special only when it is BOTH off
    # the regular schedule (more than this fraction of an interval away from
    # the nearest scheduled date after the previous regular payment) ...
    _DGR_SPECIAL_PHASE_TOL: float = 0.25
    # ... AND more than this multiple of the median regular payment of the
    # preceding year.
    _DGR_SPECIAL_SIZE_MULT: float = 2.0
    # Regular payments (inside the frequency lookback) needed before any
    # payment is judged: two gaps give a schedule to be off.
    _DGR_SPECIAL_MIN_PRIOR: int = 3

    @staticmethod
    def _calculate_dividend_growth_rate(info: Dict[str, Any], dividends: Optional[Any] = None,
                                        as_of: Optional[datetime] = None) -> float:
        """Measured compound annual dividend growth rate (CAGR), or NaN.

        This is the only DGR source behind the Gordon fair value and the
        dividend payback horizon, so it returns NaN whenever growth cannot be
        honestly measured (CONSTRAINT #4). Until 2026-11-18 an unmeasurable
        DGR fell back to a fabricated 2%.

        The rule compares trailing-12-month (TTM) dividend sums of the REGULAR
        payments, anchored at the last regular payment, with the TTM sum
        N years earlier:

        1. Clean the series: drop NaN and non-positive amounts and anything
           dated after ``as_of``, so the result never uses a future-dated
           (declared, not yet paid) entry. Payments on the same date are
           merged (summed).

           Clock convention -- everything is compared in naive UTC, so the
           result never depends on the host's time zone:

           * a tz-aware dividend index (yfinance's is America/New_York) is
             converted to UTC and made naive; a naive index is taken as is;
           * the default ``as_of`` is the current UTC time
             (``pd.Timestamp.now(tz="UTC")``), never local ``datetime.now()``;
           * a tz-aware ``as_of`` is converted to UTC; a naive ``as_of`` is
             read as UTC. A caller holding local wall-clock time must pass it
             tz-aware.
        2. Drop special dividends, before anything below sees the series.
           Payments are judged in date order, each using ONLY the regular
           payments before it (never a later payment), so a payment's label
           never changes as ``as_of`` advances and the screen is
           lookahead-free. With ``I`` the median gap between the earlier
           regular payments in the ``_DGR_FREQ_LOOKBACK_YEARS`` before it (at
           least ``_DGR_SPECIAL_MIN_PRIOR`` of them; with fewer, the payment
           is kept), ``r`` its distance from the previous regular payment in
           units of ``I`` and ``m = max(1, round(r))``, a payment is a special
           when BOTH

           * it is off the regular schedule, ``|r - m| > 0.25`` -- an extra
             payment between scheduled dates (which also covers "arrives
             under half an interval after the last one"), and
           * it is more than 2x the median regular payment of the preceding
             365.25 days (the last regular payment if none).

           Specials (yfinance's ``.dividends`` mixes them in) are not dividend
           growth, and one in a window used to make it hold ``k + 1``
           payments: the DGR was NaN for a year, or the comparison span
           shrank, and a special paid after the last regular payment became
           the anchor of an inflated "complete" window. Both conditions are
           required on purpose: an on-schedule raise, even a doubling, is
           kept (date drift of real ex-dates is well inside 0.25 of an
           interval); a frequency change (quarterly -> monthly payments are
           smaller, monthly -> quarterly ones land on the grid) is not
           cleaned away and still fails the window test below; and an
           off-schedule payment of ordinary size is kept, so an unexplained
           extra payment still yields an honest NaN. Not caught: a special
           paid on the same date as a regular payment (the vendor reports
           the sum, indistinguishable from a raise on that date).
        3. Infer the payment frequency from the median gap between regular
           payments in the ``_DGR_FREQ_LOOKBACK_YEARS`` before the last one:
           ``k = round(365.25 / median_gap)`` payments a year (1 annual,
           2 semiannual, 4 quarterly, 12 monthly). Fewer than two payments in
           that lookback, or ``k == 0`` (gaps over ~1.5 years), is NaN.
        4. Stale: when the last regular payment is more than
           ``1.5 x (365.25 / k) + 30`` days before ``as_of`` -- the payer has
           missed at least one scheduled payment, e.g. suspended -- the DGR is
           NaN. For any sub-annual payer this also means there is no payment
           in the last complete calendar year; an annual payer may be up to
           about half a year late.
        5. TTM windows: ``TTM(c)`` sums the regular payments in
           ``(c - 365.25 + h, c + h]`` with ``h`` half a payment interval,
           so every boundary sits half an interval away from a scheduled
           date and normal date drift cannot move a payment in or out. A
           window is COMPLETE only when it holds exactly ``k`` payments; one
           with fewer (a first, partial year, or a gap) or more (an extra
           payment not screened out, or a frequency change) is not a
           comparable year.
        6. The latest window (``c`` = last regular payment) must be complete,
           or NaN. The earlier window is at ``c - N years`` for the largest
           ``N <= 5`` whose window is complete. CAGR =
           ``(TTM_latest / TTM_earlier) ** (1 / N) - 1``, clamped to
           [-20%, +15%]. No complete earlier window (under ~2 years of
           regular history) is NaN.

        This replaces calendar-year sums, which used a partial first year as
        the base (a quarterly dividend started in Q4 gave one payment against
        four, ~41% CAGR clamped to 15%) and still reported growth for a payer
        that had stopped paying. On a clean, regular history the TTM ratio
        equals the old calendar-year ratio (a quarterly payer raising 5% a
        year still measures 5%).
        """
        nan = float("nan")
        if dividends is None or not hasattr(dividends, "empty") or dividends.empty:
            return nan
        try:
            from bisect import bisect_left, bisect_right

            import numpy as np  # lazy: dto_models stays import-light
            import pandas as pd

            cls = FundamentalDataDTO
            day = pd.Timedelta(days=1)
            year_days = cls._DGR_DAYS_PER_YEAR
            lookback_days = cls._DGR_FREQ_LOOKBACK_YEARS * year_days

            # 1. clean; every timestamp in naive UTC
            ser = pd.to_numeric(pd.Series(dividends), errors="coerce")
            idx = pd.to_datetime(ser.index, errors="coerce")
            if getattr(idx, "tz", None) is not None:
                idx = idx.tz_convert("UTC").tz_localize(None)
            ser = pd.Series(ser.to_numpy(dtype="float64"), index=idx)
            ser = ser[ser.index.notna() & ser.notna() & (ser > 0)]

            now = (pd.Timestamp(as_of) if as_of is not None
                   else pd.Timestamp.now(tz="UTC"))
            if now.tzinfo is not None:
                now = now.tz_convert("UTC").tz_localize(None)
            ser = ser[ser.index <= now]
            if ser.empty:
                return nan
            ser = ser.groupby(level=0).sum().sort_index()

            # 2. causal special-dividend screen (see docstring)
            t_days = np.asarray((ser.index - ser.index[0]) / day, dtype="float64")
            amounts = ser.to_numpy(dtype="float64")
            regular = np.ones(len(ser), dtype=bool)
            reg_t: list = []
            reg_a: list = []
            for i in range(len(ser)):
                t, a = float(t_days[i]), float(amounts[i])
                prior_t = reg_t[bisect_left(reg_t, t - lookback_days):]
                if len(prior_t) >= cls._DGR_SPECIAL_MIN_PRIOR:
                    ref_gap = float(np.median(np.diff(prior_t)))
                    if ref_gap > 0:
                        r = (t - prior_t[-1]) / ref_gap
                        off_schedule = abs(r - max(1, round(r))) > cls._DGR_SPECIAL_PHASE_TOL
                        if off_schedule:
                            level_a = reg_a[bisect_right(reg_t, t - year_days):] or reg_a[-1:]
                            if a > cls._DGR_SPECIAL_SIZE_MULT * float(np.median(level_a)):
                                regular[i] = False
                                continue
                reg_t.append(t)
                reg_a.append(a)
            ser = ser[regular]

            dates = ser.index
            last = dates[-1]

            # 3. payment frequency from recent gaps
            recent = dates[dates >= last - lookback_days * day]
            if len(recent) < 2:
                return nan
            gaps = (recent[1:] - recent[:-1]) / day
            median_gap = float(pd.Series(gaps).median())
            if not math.isfinite(median_gap) or median_gap <= 0:
                return nan
            k = int(round(year_days / median_gap))
            if k < 1:
                return nan
            interval = year_days / k

            # 4. staleness
            stale_days = cls._DGR_STALE_INTERVALS * interval + cls._DGR_STALE_MARGIN_DAYS
            if (now - last) / day > stale_days:
                return nan

            # 5. TTM window over (c - year + h, c + h]
            h = interval / 2.0

            def _window(center):
                lo = center - (year_days - h) * day
                hi = center + h * day
                w = ser[(ser.index > lo) & (ser.index <= hi)]
                return len(w), float(w.sum())

            # 6. latest complete, earlier complete for the largest N <= 5
            n_latest, ttm_latest = _window(last)
            if n_latest != k or ttm_latest <= 0:
                return nan
            for n_years in range(cls._DGR_MAX_YEARS, 0, -1):
                n_start, ttm_start = _window(last - n_years * year_days * day)
                if n_start == k and ttm_start > 0:
                    cagr = (ttm_latest / ttm_start) ** (1.0 / n_years) - 1.0
                    lo_clamp, hi_clamp = cls._DGR_CLAMP
                    return max(lo_clamp, min(hi_clamp, cagr))
        except Exception as e:
            logger.warning(f"Failed to calculate historical dividend growth: {e}")
        return nan

    @classmethod
    def from_raw_dict(cls, ticker: str, info: Dict[str, Any], dividends: Optional[Any] = None) -> "FundamentalDataDTO":
        """
        Factory method to parse a raw yfinance/Fidelity dict safely.
        Translates unpredictable API responses into a structured DTO.
        """
        # The first candidate that is a finite, positive price; none -> None
        # -> NaN "not reported" (never a $0 price). Not an ``or`` chain: NaN is
        # truthy, and the FMP fundamentals path sets ``currentPrice`` to NaN
        # when the quote is missing, which used to hide a measured
        # ``previousClose``.
        price = None
        for key in ("currentPrice", "previousClose"):
            raw = info.get(key)
            if isinstance(raw, bool):
                continue
            candidate = cls._to_float(raw, None)
            if cls.is_reported(candidate) and candidate > 0:
                price = candidate
                break
        calculated_dgr = cls._calculate_dividend_growth_rate(info, dividends)
        dto = cls(
            ticker=ticker,
            company_name=info.get("shortName", info.get("longName", "N/A")),
            sector=info.get("sector", "N/A"),
            pe_ratio=info.get("trailingPE"),
            pb_ratio=info.get("priceToBook"),
            # Absent keys stay absent (-> NaN "not reported"), never 0.0.
            book_value=info.get("bookValue"),
            eps_trailing=info.get("trailingEps"),
            dividend_yield=info.get("dividendYield"),
            dividend_growth_rate=calculated_dgr,
            payout_ratio=info.get("payoutRatio"),
            market_cap=info.get("marketCap"),
            price=price,
            beta=info.get("beta"),
        )
        _nr = cls.NOT_REPORTED
        dto.held_percent_institutions = cls._to_float(info.get("heldPercentInstitutions"), _nr)
        dto.institutional_change = cls._to_float(info.get("netPercentInstitutionsSharesOut"), _nr)
        dto.debt_to_equity = cls._to_float(info.get("debtToEquity"), _nr)
        # NaN default (NOT 0.0) — missing solvency data must be NaN (CONSTRAINT #4).
        # ``.get(key, default)`` only covers an ABSENT key: a present key holding
        # None leaked None. _to_float(None, NaN) -> NaN; NaN stays NaN.
        dto.current_ratio = cls._to_float(info.get("currentRatio"), cls.NOT_REPORTED)
        # EXPLANATION: Store the raw info dictionary for down-stream access to unstructured metrics.
        dto.raw_info = info
        return dto


    @staticmethod
    def is_reported(value: Any) -> bool:
        """True when ``value`` is a measured finite number (not None/NaN/inf/bool).
        Delegates to the shared ``numeric_utils.is_finite_number``."""
        from numeric_utils import is_finite_number

        return is_finite_number(value)

    @classmethod
    def unavailable(cls, ticker: str, sector: str = "Unknown",
                    company_name: Optional[str] = None) -> "FundamentalDataDTO":
        """The DTO for a ticker whose fundamentals could not be fetched.

        Every per-share and dividend field is "not reported" (NaN), so
        ``graham_number`` is NaN and ``is_dividend_sustainable`` is None, and
        graham_value / dividend_quality score 0 ("unavailable") instead of the
        -5 / silent / +10 that the old all-0.0 fallback object produced.
        ``sector`` defaults to "Unknown"; ``macro_regime`` applies no sector
        rotation adjustment to an unknown sector and says so.
        """
        return cls(
            ticker=ticker, pe_ratio=None, pb_ratio=None,
            dividend_yield=None, book_value=None, eps_trailing=None,
            dividend_growth_rate=None, payout_ratio=None,
            sector=sector, company_name=company_name or "Unknown",
        )

    @property
    def graham_number(self) -> float:
        r"""
        Calculates Benjamin Graham's Intrinsic Value limit.
        Formula: $V_{Graham} = \sqrt{22.5 \cdot EPS \cdot BookValue}$

        Three outcomes, kept distinct (CONSTRAINT #4):
          * a positive float -- both inputs measured and positive;
          * ``0.0`` -- a MEASURED non-positive EPS or book value (imaginary
            root): real negative evidence, scored -5 by graham_value. A
            measured non-positive input decides this even if the other input
            is not reported, because no positive Graham value can exist;
          * ``NaN`` -- not computable because EPS or book value was not
            reported. graham_value scores this 0 ("unavailable").
        """
        eps, bv = self.eps_trailing, self.book_value
        eps_ok, bv_ok = self.is_reported(eps), self.is_reported(bv)
        if (eps_ok and eps <= 0) or (bv_ok and bv <= 0):
            return 0.0
        if not (eps_ok and bv_ok):
            return float("nan")
        return math.sqrt(22.5 * eps * bv)

    @property
    def is_dividend_sustainable(self) -> Optional[bool]:
        """Whether the dividend is funded by earnings rather than by diluting capital.

        Tri-state (CONSTRAINT #4):
          * ``None`` -- payout ratio not reported: unknown. dividend_quality
            scores 0 ("sustainability unknown"), not the -25 yield-trap
            penalty and not the +10 sustainable credit.
          * ``False`` -- a NEGATIVE payout ratio (the payer has negative
            earnings, e.g. a loss-making mREIT: the dividend is not covered by
            earnings at all), or a payout at or
            above the limit: 0.95 for REITs/BDCs/financials (90% statutory
            distribution), 0.75 for everything else.
          * ``None`` also for a zero payout ratio while a positive dividend
            yield is reported: contradictory vendor data, not evidence.
          * ``True`` -- 0 <= payout below the limit (a zero payout with no
            reported dividend is vacuously sustainable: nothing to fund).

        Before this contract a negative payout counted as "Sustainable +10"
        (``payout < 0.75`` is True for any negative number) and a missing
        payout key defaulted to 0.0 and also scored +10.
        """
        payout = self.payout_ratio
        if not self.is_reported(payout):
            return None
        if payout < 0:
            return False
        if payout == 0 and self.is_reported(self.dividend_yield) and self.dividend_yield > 0:
            # Contradictory vendor data (a paying stock cannot have a 0 payout;
            # e.g. a derived |CashDividendsPaid|/NI with a 0 line, or an FMP 0
            # placeholder): unknown, never negative evidence (CONSTRAINT #4).
            return None
        if "REIT" in self.sector or "Real Estate" in self.sector or "Financial" in self.sector:
            # REITs/BDCs operate under structurally high payouts (90% statutory distributions)
            return payout < 0.95
        return payout < 0.75

    def __repr__(self) -> str:
        return f"<FundamentalDataDTO {self.ticker} - EPS: {self.eps_trailing}, Graham Num: ${self.graham_number:.2f}>"


# =============================================================================
# 3. MACRO ECONOMIC ENVIRONMENT DTO
# =============================================================================
class MacroEconomicDTO(BaseDTO):
    """
    Represents systemic macroeconomic risk indicators captured from raw economic databases.
    Houses the top-down risk assessment models.
    """
    # Default HMM disagreement thresholds (regime/hmm_regime.py second opinion).
    # Dynamically sourced from settings when available (see properties below).
    HMM_RISK_ON_DOWNGRADE_THRESHOLD: float = 0.3
    HMM_RISK_OFF_AGREEMENT_THRESHOLD: float = 0.7
    KILLSWITCH_VIX_THRESHOLD_AGREED: float = 25.0
    KILLSWITCH_SAHM_THRESHOLD_AGREED: float = 0.3

    @property
    def _hmm_risk_on_downgrade_threshold(self) -> float:
        try:
            from settings import settings
            return float(getattr(settings, "HMM_RISK_ON_DOWNGRADE_THRESHOLD", self.HMM_RISK_ON_DOWNGRADE_THRESHOLD))
        except Exception:
            return self.HMM_RISK_ON_DOWNGRADE_THRESHOLD

    @property
    def _hmm_risk_off_agreement_threshold(self) -> float:
        try:
            from settings import settings
            return float(getattr(settings, "HMM_RISK_OFF_AGREEMENT_THRESHOLD", self.HMM_RISK_OFF_AGREEMENT_THRESHOLD))
        except Exception:
            return self.HMM_RISK_OFF_AGREEMENT_THRESHOLD

    @property
    def _killswitch_vix_threshold_agreed(self) -> float:
        try:
            from settings import settings
            return float(getattr(settings, "KILLSWITCH_VIX_THRESHOLD_AGREED", self.KILLSWITCH_VIX_THRESHOLD_AGREED))
        except Exception:
            return self.KILLSWITCH_VIX_THRESHOLD_AGREED

    @property
    def _killswitch_sahm_threshold_agreed(self) -> float:
        try:
            from settings import settings
            return float(getattr(settings, "KILLSWITCH_SAHM_THRESHOLD_AGREED", self.KILLSWITCH_SAHM_THRESHOLD_AGREED))
        except Exception:
            return self.KILLSWITCH_SAHM_THRESHOLD_AGREED

    def __init__(self, yield_curve_10y_2y: float, high_yield_oas: float,
                 inflation_rate: float, nominal_10y: float = float("nan"),
                 date: Optional[datetime] = None, sahm_rule_indicator: float = 0.0,
                 vix_value: float = 15.0, hmm_risk_on_probability: Optional[float] = None,
                 hmm_regime_state: Optional[str] = None,
                 data_unavailable: bool = False,
                 sahm_used_fallback: Optional[bool] = None,
                 hmm_data_as_of: Optional[str] = None,
                 macro_data_as_of: Optional[Dict[str, Optional[str]]] = None,
                 hmm_raw_risk_on_probability: Optional[float] = None,
                 hmm_calibration_enabled: bool = False):
        self.date = date if date is not None else datetime.now()
        # Coerced like its siblings (it used to be assigned raw, so None made
        # killSwitch/market_regime raise TypeError). A missing or non-finite
        # Sahm is NaN, never a benign 0.0, and forces data_unavailable below
        # so the macro gate fails CLOSED (a NaN would otherwise compare as
        # "below every threshold" -- fail open).
        self.sahm_rule_indicator: float = self._to_float(sahm_rule_indicator, float("nan"))
        if not math.isfinite(self.sahm_rule_indicator):
            self.sahm_rule_indicator = float("nan")
            data_unavailable = True
        # The three other kill-switch / regime inputs get the same treatment
        # (sw061): an explicit None, an unparsable value or a non-finite one
        # is NaN and forces data_unavailable. They used to coerce None to a
        # benign 0.0 and pass NaN through, and a NaN VIX makes ``vix > 30``
        # False -- the kill switch failed OPEN on a missing VIX. (An omitted
        # vix_value still takes its 15.0 default, the long-standing contract
        # of the constructor's callers; production builders pass it.)
        self.yield_curve: float = self._to_float(yield_curve_10y_2y, float("nan"))  # Yield spread (Negative = Inverted)
        self.credit_spread: float = self._to_float(high_yield_oas, float("nan"))  # High-Yield OAS (Risk Indicator)
        self.inflation: float = self._to_float(inflation_rate)
        self.nominal_10y: float = self._to_float(nominal_10y)
        self.vix: float = self._to_float(vix_value, float("nan"))
        for _attr in ("yield_curve", "credit_spread", "vix"):
            if not math.isfinite(getattr(self, _attr)):
                setattr(self, _attr, float("nan"))
                data_unavailable = True
        # Second-opinion probability from regime/hmm_regime.py's
        # HMMRegimeDetector.predict_proba()['risk_on_probability']. None means
        # the HMM did not run this cycle (e.g. insufficient history) -- in
        # that case market_regime/killSwitch behave EXACTLY as before this
        # feature was added (no fabricated probability, rules-based stays
        # fully authoritative).
        self.hmm_risk_on_probability: Optional[float] = (
            self._to_float(hmm_risk_on_probability, None) if hmm_risk_on_probability is not None else None
        )
        self.hmm_regime_state: Optional[str] = hmm_regime_state
        # True when the caller could not obtain one or more of the FRED
        # series feeding this DTO (T10Y2Y / BAMLH0A0HYM2 / VIXCLS, or the
        # Sahm reading fell back to MacroEngine.calculate_sahm_rule's
        # fallback_val) and substituted a benign literal default in its
        # place. Defaults to False, which reproduces every pre-existing
        # construction site's behavior exactly (byte-identical when this
        # kwarg is never passed). See killSwitch / _rules_based_regime below
        # for what this forces -- CONSTRAINT #4 (never let a fabricated
        # default read as a real measurement) / CONSTRAINT #6 (a failed
        # regime detector must degrade to risk-off, never silently pass as
        # risk-on).
        self.data_unavailable: bool = bool(data_unavailable)
        # Reporting-only disclosure: True when sahm_rule_indicator is
        # MacroEngine's fallback value rather than a real FRED-derived
        # reading, False when it is real, None when the caller did not say.
        # Read by the state snapshot writer (StateSnapshotStep) so a fallback
        # Sahm is published as null. Not read by killSwitch/market_regime --
        # data_unavailable above already carries this for the safety logic.
        self.sahm_used_fallback: Optional[bool] = (
            None if sahm_used_fallback is None else bool(sahm_used_fallback)
        )
        # Reporting-only: ISO date ("YYYY-MM-DD", US/Eastern trading day) of
        # the last SPY bar handed to the HMM that produced
        # hmm_risk_on_probability -- the reading's DATA as-of, as opposed to
        # ``date`` (when this DTO was built). None when no SPY history was
        # available or the caller did not say (never a guessed "today"). Set
        # by pipeline/advisory_inputs.py::build_macro_dto (with
        # HMM_REGIME_CALIBRATION_ENABLED: the calibrated session date instead,
        # see hmm_calibration_enabled below); read by the regime
        # explainer and the agentic preflight's staleness veto. Not read by
        # killSwitch/market_regime.
        self.hmm_data_as_of: Optional[str] = (
            str(hmm_data_as_of) if hmm_data_as_of else None
        )
        # Reporting-only: FRED snapshot key (T10Y2Y / BAMLH0A0HYM2 / UNRATE /
        # VIXCLS) -> ISO date of the observation behind it, None for a
        # fabricated placeholder (DataEngine.last_macro_raw_as_of). None when
        # the caller did not say. Not read by killSwitch/market_regime.
        self.macro_data_as_of: Optional[Dict[str, Optional[str]]] = (
            {str(k): (str(v) if v else None) for k, v in macro_data_as_of.items()}
            if isinstance(macro_data_as_of, dict) else None
        )
        # Reporting-only (HMM_REGIME_CALIBRATION_ENABLED): True when
        # hmm_risk_on_probability is the calibrated measure rather than the
        # raw P(bull); hmm_raw_risk_on_probability then keeps the raw value
        # (None when there was none -- never 0.0) and hmm_data_as_of is the
        # calibrated session date. Set via
        # macro_engine.hmm_calibration_dto_kwargs; read by the state snapshot
        # writer. Not read by killSwitch/market_regime or any sizing/gate code.
        self.hmm_calibration_enabled: bool = bool(hmm_calibration_enabled)
        self.hmm_raw_risk_on_probability: Optional[float] = (
            self._to_float(hmm_raw_risk_on_probability, None)
            if hmm_raw_risk_on_probability is not None else None
        )

    @property
    def _rules_based_regime(self) -> str:
        """The rules-based regime classification, with NO HMM adjustment.
        Internal helper -- market_regime (public) applies the HMM downgrade
        on top of this; killSwitch's agreement check also reads this directly
        so the downgrade (RISK ON -> NEUTRAL) never masks the RECESSION
        agreement check below.

        Fails closed to "RECESSION" -- the most conservative of the four
        enum values -- when data_unavailable is set, rather than letting the
        caller's substituted benign literal defaults resolve to whatever the
        ordinary rules would otherwise compute (CONSTRAINT #4/#6). This
        means market_regime (which calls through here) and every consumer
        that reads it (engine/advisory.py's regime gate,
        signals/macro_regime.py, signals/rsi2_mean_reversion.py,
        signals/news_catalyst.py's is_active_in_regime) inherit the
        fail-closed posture automatically.
        """
        if self.data_unavailable:
            return "RECESSION"
        if (self.yield_curve < -0.25 and self.credit_spread > 6.0) or self.sahm_rule_indicator >= 0.6:
            return "RECESSION"
        elif self.credit_spread > 6.0:
            return "CREDIT EVENT"
        elif self.credit_spread > 4.5:
            return "NEUTRAL"
        else:
            return "RISK ON"

    @property
    def killSwitch(self) -> bool:
        """
        Triggers True (halting all new long equity deployments) if:
        - Sahm rule indicator threshold is breached (>= 0.5) OR
        - VIX spikes above 30

        HMM AGREEMENT -- FASTER KILL SWITCH: if the rules-based regime is
        RECESSION AND the HMM's second opinion agrees (risk_off_probability
        = 1 - hmm_risk_on_probability > HMM_RISK_OFF_AGREEMENT_THRESHOLD),
        the kill switch additionally fires at LOWERED (more sensitive)
        thresholds: VIX > KILLSWITCH_VIX_THRESHOLD_AGREED (25, vs. 30) or
        sahm_rule_indicator >= KILLSWITCH_SAHM_THRESHOLD_AGREED (0.3, vs. 0.5).
        This never makes the kill switch LESS sensitive -- it is a strict
        OR with the base condition.

        FAIL CLOSED ON MISSING DATA: if data_unavailable is True (one or
        more of the FRED series behind this DTO -- T10Y2Y, BAMLH0A0HYM2,
        VIXCLS, or the Sahm reading -- could not be obtained this cycle, so
        the caller substituted a benign literal default in its place), this
        returns True unconditionally, before computing anything else. A
        substituted default (e.g. VIX=15.0, sahm=0.0) must never be treated
        as a real "not stressed" reading for a safety-critical gate
        (CONSTRAINT #4: never fabricate; CONSTRAINT #6: a failed regime
        detector must degrade to risk-off, never silently pass as risk-on).
        """
        if self.data_unavailable:
            return True

        base_kill = self.sahm_rule_indicator >= 0.5 or self.vix > 30.0

        if self.hmm_risk_on_probability is None or self._rules_based_regime != "RECESSION":
            return base_kill

        hmm_risk_off_probability = 1.0 - self.hmm_risk_on_probability
        if hmm_risk_off_probability > self._hmm_risk_off_agreement_threshold:
            agreed_kill = (
                self.sahm_rule_indicator >= self._killswitch_sahm_threshold_agreed
                or self.vix > self._killswitch_vix_threshold_agreed
            )
            return base_kill or agreed_kill

        return base_kill

    @property
    def real_yield(self) -> float:
        """Nominal 10Y minus inflation, percentage points. NaN when either input
        is unmeasured: ``nominal_10y`` defaults to NaN (it used to default to a
        fabricated 4.0), and no production site fetches DGS10/CPIAUCSL_YoY."""
        return self.nominal_10y - self.inflation

    @cached_property
    def market_regime(self) -> str:
        """
        Implements top-down regime classification.
        - RECESSION: Triggered by yield curve inversions (< -0.25) AND Credit Spread (> 6.0) or Sahm Rule >= 0.6
        - CREDIT EVENT: Spread of corporate bonds over Treasuries spikes (> 6.0%).
        - NEUTRAL: Standard operating environment.
        - RISK ON: Favorable macroeconomic conditions.

        HMM DISAGREEMENT -- DOWNGRADE: if the rules-based regime is RISK ON
        but the HMM's second opinion (hmm_risk_on_probability) is below
        HMM_RISK_ON_DOWNGRADE_THRESHOLD (0.3), this downgrades to NEUTRAL and
        logs the disagreement. The rules-based engine remains primary in
        every other case -- the HMM can only ever pull RISK ON back to
        NEUTRAL, never independently declare RECESSION/CREDIT EVENT, and
        never upgrade a worse rules-based regime.

        Cached (functools.cached_property, not plain @property): this DTO's
        inputs (yield_curve/credit_spread/sahm_rule_indicator/hmm_risk_on_probability)
        are set once in __init__ and never mutated afterward by any real caller
        (only test MagicMocks reassign attributes post-construction), so the
        classification is invariant per instance. A single shared MacroEconomicDTO
        is read multiple times per symbol across a 30+-symbol advisory cycle;
        without caching, the disagreement WARNING above re-logs on every access
        (100+ near-duplicate log lines per run for no functional reason).
        """
        rules_regime = self._rules_based_regime
        downgrade_threshold = self._hmm_risk_on_downgrade_threshold

        if (
            rules_regime == "RISK ON"
            and self.hmm_risk_on_probability is not None
            and self.hmm_risk_on_probability < downgrade_threshold
        ):
            logger.warning(
                "MacroEconomicDTO.market_regime: rules-based regime is RISK ON but HMM "
                "risk_on_probability=%.3f < %.2f -- downgrading to NEUTRAL.",
                self.hmm_risk_on_probability, downgrade_threshold,
            )
            return "NEUTRAL"

        return rules_regime

    def __repr__(self) -> str:
        return f"<MacroEconomicDTO - Regime: {self.market_regime} (Spread: {self.credit_spread}%)>"


# =============================================================================
# 4. EXECUTION RANGE PARAMETERS DTO
# =============================================================================
@dataclass
class ExecutionRangeParameters:
    """
    Context parameters for computing execution ranges (tactical buy/hold/stop,
    and dedicated sell-side boundaries). Combines standard execution inputs
    to reduce function signature complexity.
    """
    current_price: float
    safe_atr: float
    chandelier_long: float
    chandelier_short: float
    graham_val: float = 0.0
    forecast_price: float = 0.0


# =============================================================================
# 5. ROBINHOOD POSITION DTO
# ==========================================================
class RobinhoodPositionDTO(BaseDTO):
    """
    Represents an open position and its accumulated dividend history from Robinhood.
    Used to adjust true break-even costs and provide holding-aware advice.

    ``average_cost`` and ``total_dividends`` are ``None`` when unknown (an
    explicit ``None``, or a NaN/inf/unparseable value), never a fabricated
    ``0.0`` (CONSTRAINT #4): ``data/robinhood_portfolio.py``'s snapshot keeps
    an unknown average cost or dividend total as ``None``, and this DTO used to
    turn it back into a real-looking zero. Omitting ``total_dividends`` still
    means "no dividends" (``0.0``). ``shares`` stays a float: the snapshot
    always has a real quantity.
    """
    def __init__(self, ticker: str, shares: float, average_cost: Optional[float],
                 total_dividends: Optional[float] = 0.0):
        self.ticker: str = ticker.upper().strip()
        self.shares: float = self._to_float(shares)
        self.average_cost: Optional[float] = self._finite_or_none(average_cost)
        self.total_dividends: Optional[float] = self._finite_or_none(total_dividends)

    @classmethod
    def _finite_or_none(cls, value: Any) -> Optional[float]:
        """``_to_float`` with ``None`` for missing/unparseable, and NaN/inf -> ``None``."""
        v = cls._to_float(value, None)
        return v if v is not None and math.isfinite(v) else None

    @property
    def true_break_even(self) -> Optional[float]:
        """Effective average cost after dividends received per share.

        ``None`` when the average cost is unknown. An unknown dividend total
        means no dividend adjustment (the plain average cost), the same rule
        ``engine/advisory.py`` applies -- never a break-even of 0.
        """
        if self.average_cost is None:
            return None
        if self.shares <= 0 or self.total_dividends is None:
            return self.average_cost
        divs_per_share = self.total_dividends / self.shares
        return max(0.0, self.average_cost - divs_per_share)

    def __repr__(self) -> str:
        cost = f"${self.average_cost:.2f}" if self.average_cost is not None else "unknown cost"
        divs = f"${self.total_dividends:.2f}" if self.total_dividends is not None else "unknown"
        return f"<RobinhoodPositionDTO {self.ticker} - {self.shares} shares @ {cost} (Divs: {divs})>"


def test_dto_pipeline():
    """Validates type coercions, extreme bounds, and local logic parsing."""
    print("--- Running DTO Registration Test Routine ---")

    # 1. Test pricing bounds normalization
    print("\n[Testing Market Data Normalization]")
    bar = MarketBarDTO(
        date=datetime.now(),
        ticker="AAPL",
        open_price="$180.50",
        high_price=175.00,
        low_price=178.00,
        close_price=179.00,
        volume="10,250,300"
    )
    print(f"Parsed Market Bar DTO: {bar}")
    print(f"High Price Normalized: {bar.high} (Original invalid: 175.0)")
    print(f"Volume Coerced: {bar.volume}")

    # 2. Test Fundamental DTO logic
    print("\n[Testing Fundamental Calculations & Cleansing]")
    raw_info = {
        "shortName": "Carlyle Secured Lending",
        "sector": "Financial Services (BDC)",
        "trailingPE": "11.2",
        "priceToBook": "1.05",
        "bookValue": "17.20",
        "trailingEps": "1.54",
        "dividendYield": "8.5%",
        "payoutRatio": "0.85"
    }

    fund = FundamentalDataDTO.from_raw_dict("CGBD", raw_info)
    print(f"Company: {fund.company_name}")
    print(f"Dividend Yield Float: {fund.dividend_yield:.4f}")
    print(f"Graham Number: ${fund.graham_number:.2f}")
    print(f"Dividend Sustainable: {fund.is_dividend_sustainable}")

    # 3. Test Macro Risk Regimes
    print("\n[Testing Top-Down Regime Multiplier]")
    macro_hostile = MacroEconomicDTO(
        yield_curve_10y_2y=-0.25,
        high_yield_oas=6.10,
        inflation_rate=2.5,
        nominal_10y=4.0
    )
    print(macro_hostile)
    print(f"Real Yield: {macro_hostile.real_yield}%")


if __name__ == "__main__":
    test_dto_pipeline()
