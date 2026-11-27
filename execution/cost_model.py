"""
InvestYo Quant Platform - Execution Cost Model
==============================================
Provides a tiered, realistic execution cost model for US equities,
accounting for SEC fees, FINRA TAF, bid-ask spreads by liquidity tier,
and slippage. Integrates with Backtrader and VectorBT.
"""

import logging
import math
from typing import Dict, Any, Optional
import numpy as np

# Set up module logger
logger = logging.getLogger("Cost_Model")

class TieredCostModel:
    """
    Tiered transaction cost model for US Equities.
    Models commissions, bid-ask spread, regulatory fees, and market impact.
    """
    def __init__(
        self,
        commission_per_share: float = 0.0,
        # SEC §31 fee rate: $20.60 per $1M of covered sales, effective
        # 2026-04-04 (SEC Release 34-104909, Fee Rate Advisory 2026-2, FY2026;
        # FINRA Information Notice 3/17/26). It stays in force until 60 days
        # after the FY2027 appropriation is enacted, so re-check then. History:
        # $27.80/M through 2025-05-13, $0.00/M 2025-05-14 .. 2026-04-03.
        sec_fee_rate: float = 0.0000206,
        # FINRA Trading Activity Fee on covered-equity sells: $0.000195/share,
        # max $9.79 per trade, the 2026 rate of FINRA's fee adjustment schedule
        # (SR-FINRA-2024-019; $0.000166 / $8.30 in 2024-2025). Disclosed
        # approximation: SR-FINRA-2026-021 (immediately effective) pauses the
        # TAF for trades 2026-10-01 .. 2026-12-31, so this overstates those
        # trades by at most taf_cap per sell; this model takes no trade date.
        # The rate resumes 2027-01-01 at the 2026 level (SR-FINRA-2026-020
        # would hold it there through 2028); re-check at each year end.
        taf_per_share: float = 0.000195,
        taf_cap: float = 9.79,
        spread_bps_by_liquidity: Optional[Dict[str, float]] = None,
        slippage_bps_market_order: float = 5.0,
        options_per_contract: float = 0.65
    ):
        self.commission_per_share = commission_per_share
        self.sec_fee_rate = sec_fee_rate
        self.taf_per_share = taf_per_share
        self.taf_cap = taf_cap
        
        if spread_bps_by_liquidity is None:
            self.spread_bps_by_liquidity = {
                "large_cap": 1.0,   # ~0.01%
                "mid_cap": 3.0,     # ~0.03%
                "small_cap": 8.0,    # ~0.08%
                "illiquid": 20.0     # ~0.20%
            }
        else:
            self.spread_bps_by_liquidity = spread_bps_by_liquidity
            
        self.slippage_bps_market_order = slippage_bps_market_order
        self.options_per_contract = options_per_contract

    # The tier for an UNKNOWN market cap: None (FMP omitted it, a backtest with
    # no cap) and, since B10 / execution sweep P2, any non-finite value. It is
    # the code base's long-standing choice (see fmp_paper_broker.py's marketCap
    # comment and validation/paper_rules_replay.py), not a measurement. A NaN
    # used to fail every `>=` below and land in "illiquid" (20 bps), ~3x the
    # cost of an unknown cap on a market order.
    UNKNOWN_MARKET_CAP_TIER = "large_cap"

    # Square-root market-impact prefactor Y in  impact = Y * sigma_daily * sqrt(Q / V)
    # (Q = order shares, V = average daily volume in shares, sigma_daily = the
    # symbol's daily return volatility). The law and "Y of order unity" are from
    # B. Toth, Y. Lemperiere, C. Deremble, J. de Lataillade, J. Kockelkoren and
    # J.-P. Bouchaud, "Anomalous price impact and the critical nature of
    # liquidity in financial markets", Phys. Rev. X 1, 021006 (2011)
    # (arXiv:1105.1694); the same form and order-unity constant are reported for
    # options by Toth, Eisler & Bouchaud (arXiv:1602.03043) and, with an
    # exponent in 0.4-0.7, by Zarinelli, Treccani, Farmer & Lillo (arXiv:1412.2152).
    # 1.0 is the upper end of "order unity": the conservative choice for a test
    # bed (it overstates rather than understates impact). It is a literature
    # constant, not fitted to this platform's fills.
    IMPACT_Y = 1.0

    def get_liquidity_tier(
        self, market_cap: Optional[float], unknown_tier: Optional[str] = None,
    ) -> str:
        """Categorize stock into a liquidity tier based on market cap.

        ``None`` or a non-finite value (NaN, +/-inf) is an unknown cap and gets
        ``unknown_tier`` when the caller names one (the paper broker passes
        ``"mid_cap"``), else ``UNKNOWN_MARKET_CAP_TIER``. A measured value, 0.0
        and negatives included, uses the size buckets as before.
        """
        fallback = (
            unknown_tier
            if unknown_tier in self.spread_bps_by_liquidity
            else self.UNKNOWN_MARKET_CAP_TIER
        )
        if market_cap is None:
            return fallback
        if not math.isfinite(market_cap):
            logger.warning(
                "Cost model: non-finite market cap %r is unknown; using the %r tier.",
                market_cap, fallback,
            )
            return fallback
        if market_cap >= 10e9:  # > $10B
            return "large_cap"
        elif market_cap >= 2e9:  # $2B - $10B
            return "mid_cap"
        elif market_cap >= 300e6:  # $300M - $2B
            return "small_cap"
        else:
            return "illiquid"

    def calculate_cost(
        self,
        side: str,
        shares: float,
        price: float,
        order_type: str = "market",
        market_cap: Optional[float] = None,
        spread_paid: bool = False,
        *,
        market_impact: bool = False,
        adv_shares: Optional[float] = None,
        daily_vol: Optional[float] = None,
        unknown_cap_tier: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Calculates execution costs for a single transaction (buy or sell).

        ``spread_paid=True`` means the fill already crossed a real bid/ask
        (extended-hours paper fills at the ask/bid), so the modelled half-spread
        and market-order slippage are 0; commission, SEC fee and TAF are
        unchanged. Default False = the original behavior.

        Market impact (opt-in, keyword-only): ``market_impact=True`` (or passing
        either liquidity input) asks for it. Pass ``adv_shares`` (average daily
        volume, shares) and ``daily_vol`` (daily return std, a fraction, e.g.
        0.02) and the square-root term ``IMPACT_Y * daily_vol * sqrt(shares /
        adv_shares)`` of the trade value is added as ``impact``. Either one
        missing or not a finite positive number means **no impact term**, with
        the reason in ``impact_note`` (``impact`` is then 0.0 and
        ``impact_bps``/``participation`` None, i.e. not measured). It is not
        charged when ``spread_paid`` (a fill at the displayed touch). Callers that
        pass none of these keywords (the validation harness, lab books, replays) get
        exactly the old dict, without the impact keys.

        ``unknown_cap_tier`` overrides ``UNKNOWN_MARKET_CAP_TIER`` for this call
        when the cap is unknown (see ``get_liquidity_tier``).
        """
        side = side.lower().strip()
        order_type = order_type.lower().strip()
        
        # 1. Base Commission
        commission = self.commission_per_share * shares
        
        # 2. Spread cost (incurred on both buy and sell)
        tier = self.get_liquidity_tier(market_cap, unknown_cap_tier)
        spread_bps = self.spread_bps_by_liquidity.get(tier, 1.0)
        # Bid-ask spread cost is half-spread per transaction side
        spread = shares * price * (spread_bps / 2.0 / 10000.0)
        if spread_paid:
            spread = 0.0
        
        # 3. Market impact / Slippage (only for market orders)
        slippage = 0.0
        if order_type == "market" and not spread_paid:
            slippage = shares * price * (self.slippage_bps_market_order / 10000.0)
            
        # 4. Regulatory fees (SEC & TAF apply ONLY to sells)
        sec_fee = 0.0
        taf = 0.0
        if side == "sell":
            sec_fee = shares * price * self.sec_fee_rate
            taf = min(self.taf_cap, shares * self.taf_per_share)

        # 5. Square-root market impact (opt-in: only when the caller passes the
        # liquidity inputs). Never a guessed ADV or volatility.
        want_impact = bool(market_impact) or adv_shares is not None or daily_vol is not None
        impact = 0.0
        impact_bps: Optional[float] = None
        participation: Optional[float] = None
        impact_note: Optional[str] = None
        if want_impact:
            impact, impact_bps, participation, impact_note = self._impact(
                shares, price, adv_shares, daily_vol, spread_paid,
            )

        total_dollars = commission + spread + slippage + sec_fee + taf + impact
        trade_value = shares * price
        total_bps = (total_dollars / trade_value * 10000.0) if trade_value > 0 else 0.0
        
        out: Dict[str, Any] = {
            "commission": commission,
            "spread": spread,
            "slippage": slippage,
            "sec_fee": sec_fee,
            "taf": taf,
            "total_bps": total_bps,
            "total_dollars": total_dollars
        }
        if want_impact:
            out.update({
                "impact": impact,
                "impact_bps": impact_bps,
                "participation": participation,
                "impact_note": impact_note,
                "liquidity_tier": tier,
            })
        return out

    def _impact(self, shares, price, adv_shares, daily_vol, spread_paid):
        """``(impact_dollars, impact_bps, participation, note)``; see calculate_cost."""
        def _pos(x) -> Optional[float]:
            try:
                f = float(x)
            except (TypeError, ValueError):
                return None
            return f if math.isfinite(f) and f > 0 else None

        adv = _pos(adv_shares)
        vol = _pos(daily_vol)
        q = _pos(shares)
        participation = (q / adv) if (q is not None and adv is not None) else None
        if spread_paid:
            return 0.0, None, participation, "not charged: fill at the displayed touch (spread_paid)"
        if adv is None:
            return 0.0, None, None, "average daily volume unknown: no impact term"
        if vol is None:
            return 0.0, None, participation, "daily volatility unknown: no impact term"
        if q is None or not (math.isfinite(price) and price > 0):
            return 0.0, None, participation, "order size or price not positive: no impact term"
        impact_frac = self.IMPACT_Y * vol * math.sqrt(participation)
        impact_bps = impact_frac * 1e4
        return q * price * impact_frac, impact_bps, participation, None

    def estimate_round_trip_cost(
        self,
        symbol: str,
        shares: float,
        price: float,
        order_type: str = "market",
        market_cap: Optional[float] = None,
        spread_paid: bool = False,
    ) -> Dict[str, float]:
        """
        Estimates total round-trip cost (buy side + sell side) for a position.
        """
        buy_costs = self.calculate_cost("buy", shares, price, order_type, market_cap, spread_paid)
        sell_costs = self.calculate_cost("sell", shares, price, order_type, market_cap, spread_paid)
        
        total_dollars = buy_costs["total_dollars"] + sell_costs["total_dollars"]
        trade_value = shares * price
        total_bps = (total_dollars / trade_value * 10000.0) if trade_value > 0 else 0.0
        
        return {
            "commission": buy_costs["commission"] + sell_costs["commission"],
            "spread": buy_costs["spread"] + sell_costs["spread"],
            "slippage": buy_costs["slippage"] + sell_costs["slippage"],
            "sec_fee": sell_costs["sec_fee"],
            "taf": sell_costs["taf"],
            "total_bps": total_bps,
            "total_dollars": total_dollars
        }


# =============================================================================
# BACKTRADER COMMISSION INFO SUBCLASS
# =============================================================================
try:
    import backtrader as bt
    
    class TieredCostCommissionInfo(bt.CommInfoBase):
        """
        Custom Backtrader CommissionInfo that delegates to TieredCostModel.
        """
        params = (
            ('stocklike', True),
            ('commtype', bt.CommInfoBase.COMM_FIXED),
            ('tiered_model', None),    # Must pass an instance of TieredCostModel
            ('market_cap', None),
            ('order_type', 'market'),   # 'market' or 'limit'
        )

        def _getcommission(self, size, price, pseudoexec):
            """
            size: positive for buy, negative for sell
            price: price of execution
            """
            if self.p.tiered_model is None:
                # Fallback to no commission
                return 0.0
                
            shares = abs(size)
            side = "buy" if size > 0 else "sell"
            
            costs = self.p.tiered_model.calculate_cost(
                side=side,
                shares=shares,
                price=price,
                order_type=self.p.order_type,
                market_cap=self.p.market_cap
            )
            return costs["total_dollars"]
            
except ImportError:
    # Backtrader is optional, do not crash if not installed
    pass
