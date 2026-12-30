import math
from unittest import mock

import pytest

from data import edgar_fundamentals
from data.yahoo_fundamentals import compute_fundamentals
from settings import settings
from tests.test_yahoo_fundamentals import base_kwargs as _yahoo_base_kwargs

@pytest.fixture
def mock_tickers(monkeypatch):
    data = b'{"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."}, "1": {"cik_str": 789019, "ticker": "MSFT", "title": "Microsoft Corp."}}'
    mock_get = mock.Mock(return_value=data)
    monkeypatch.setattr(edgar_fundamentals, "_http_get", mock_get)
    edgar_fundamentals._cik_cache.clear()

def test_get_cik(mock_tickers):
    assert edgar_fundamentals.get_cik("AAPL") == "0000320193"
    assert edgar_fundamentals.get_cik("MSFT") == "0000789019"
    assert edgar_fundamentals.get_cik("UNKNOWN") is None

@pytest.mark.parametrize("configured, sent", [
    ("Example Co admin@example.com", "Example Co admin@example.com"),
    ("", edgar_fundamentals.USER_AGENT),
])
def test_user_agent_is_the_operators_setting_and_the_default_has_no_address(monkeypatch, configured, sent):
    seen = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"{}"

    monkeypatch.setattr(settings, "EDGAR_USER_AGENT", configured)
    monkeypatch.setattr(edgar_fundamentals, "_edgar_in_cooldown", lambda: False)
    monkeypatch.setattr(edgar_fundamentals.urllib.request, "urlopen",
                        lambda req, timeout=10: seen.append(req.get_header("User-agent")) or _Resp())

    edgar_fundamentals._http_get("https://x.test/y")

    assert seen == [sent]
    assert "@" not in edgar_fundamentals.USER_AGENT


def _fy(val, filed="2020-01-15", start="2019-01-01", end="2019-12-31"):
    """A fiscal-year (10-K) duration point."""
    return {"val": val, "start": start, "end": end, "filed": filed, "form": "10-K", "fp": "FY"}


def _inst(val, filed="2020-01-15", end="2019-12-31"):
    """A balance-sheet instant point."""
    return {"val": val, "end": end, "filed": filed}


def test_compute_pit_ratios():
    facts = {
        "facts": {
            "us-gaap": {
                "EarningsPerShareBasic": {"units": {"USD/shares": [_fy(5.0)]}},
                "StockholdersEquity": {"units": {"USD": [_inst(100000.0)]}},
                "NetIncomeLoss": {"units": {"USD": [_fy(15000.0)]}},
                "Revenues": {"units": {"USD": [_fy(50000.0)]}},
                "OperatingIncomeLoss": {"units": {"USD": [_fy(10000.0)]}},
                "PaymentsOfDividends": {"units": {"USD": [_fy(2000.0)]}},
                "LongTermDebt": {"units": {"USD": [_inst(50000.0)]}},
                "AssetsCurrent": {"units": {"USD": [_inst(30000.0)]}},
                "LiabilitiesCurrent": {"units": {"USD": [_inst(20000.0)]}},
            }
        }
    }
    
    # price = 100.0, shares = 1000.0 -> market_cap = 100,000.0
    out = edgar_fundamentals.compute_pit_ratios(facts, "2020-01-15", 100.0, 1000.0)
    
    assert out["eps"] == 5.0
    assert out["pe_ratio"] == 100.0 / 5.0
    
    # book_value = 100000.0 / 1000 = 100.0
    # pb_ratio = 100.0 / 100.0 = 1.0
    assert out["pb_ratio"] == 1.0
    
    # roe = 15000.0 / 100000.0 = 0.15
    assert out["roe"] == 0.15
    
    # market_cap = 100000.0
    assert out["market_cap"] == 100000.0
    
    # dividend_yield = 2000 / 100000 = 0.02
    assert out["dividend_yield"] == 0.02
    
    # operating_margin = 10000 / 50000 = 0.2
    assert out["operating_margin"] == 0.2
    
    # debt_to_equity = 50000 / 100000 = 0.5 -- a plain ratio, NOT x100,
    # matching historical_store._raw_to_typed_fundamentals (the live writer).
    assert out["debt_to_equity"] == 0.5

    # current_ratio = 30000 / 20000 = 1.5
    assert out["current_ratio"] == 1.5


def test_compute_pit_ratios_missing_debt_fact_is_nan_not_zero():
    """A company whose LongTermDebt XBRL fact simply wasn't found must report
    debt_to_equity as NaN (undefined), never a fabricated 0.0 that would read
    as "verified zero debt" (CONSTRAINT #4)."""
    facts = {
        "facts": {
            "us-gaap": {
                "StockholdersEquity": {"units": {"USD": [_inst(100000.0)]}},
                # No "LongTermDebt" key at all.
            }
        }
    }

    out = edgar_fundamentals.compute_pit_ratios(facts, "2020-01-15", 100.0, 1000.0)

    assert math.isnan(out["debt_to_equity"])


def test_compute_pit_ratios_missing_current_liabilities_is_nan_not_fabricated():
    """No LiabilitiesCurrent fact -> current_ratio stays NaN, never a
    fabricated 0.0 or a divide-by-zero (CONSTRAINT #4)."""
    facts = {
        "facts": {
            "us-gaap": {
                "AssetsCurrent": {"units": {"USD": [_inst(30000.0)]}},
            }
        }
    }
    out = edgar_fundamentals.compute_pit_ratios(facts, "2020-01-15", 100.0, 1000.0)
    assert math.isnan(out["current_ratio"])


def test_extract_shares_prefers_dei_falls_back_to_us_gaap():
    facts_dei = {
        "facts": {
            "dei": {
                "EntityCommonStockSharesOutstanding": {
                    "units": {"shares": [{"val": 5_000_000.0, "end": "2020-01-10", "filed": "2020-01-15"}]}
                }
            },
            "us-gaap": {
                "CommonStockSharesOutstanding": {
                    "units": {"shares": [{"val": 9_999.0, "end": "2019-12-31", "filed": "2020-01-15"}]}
                }
            },
        }
    }
    # dei wins when both are present.
    assert edgar_fundamentals.extract_shares(facts_dei, "2020-01-15") == 5_000_000.0

    facts_us_gaap_only = {
        "facts": {
            "us-gaap": {
                "CommonStockSharesOutstanding": {
                    "units": {"shares": [{"val": 9_999.0, "end": "2019-12-31", "filed": "2020-01-15"}]}
                }
            }
        }
    }
    assert edgar_fundamentals.extract_shares(facts_us_gaap_only, "2020-01-15") == 9_999.0


def test_extract_shares_neither_present_returns_zero_not_fabricated():
    assert edgar_fundamentals.extract_shares({"facts": {}}, "2020-01-15") == 0.0


class TestScaleRuleParityWithYahooFundamentals:
    """data/edgar_fundamentals.py and data/yahoo_fundamentals.py compute the
    same ratios from fundamentally different inputs (raw EDGAR XBRL facts vs.
    yfinance-shaped statement DataFrames), so literal code sharing isn't
    practical. These tests pin that both land on the SAME stored scale in
    ``fundamentals_history``:

    * dividend yield -- a FRACTION on both sides;
    * debt_to_equity -- a plain ratio (1.5). Yahoo emits it x100 (150.0) and
      the live writer ``historical_store._raw_to_typed_fundamentals`` divides
      by 100 before storing; EDGAR writes the plain ratio directly. (Before
      2026-11-18 EDGAR stored x100, and this test compared it against Yahoo's
      RAW x100 key -- pinning the mismatch instead of catching it.)

    Uses tests/test_yahoo_fundamentals.py's own base_kwargs() fixture
    (equity=1000, total_debt=1500, price=150, shares=100) so both sides are
    fed genuinely equivalent underlying financials.
    """

    def test_debt_to_equity_matches_stored_scale(self):
        from data.historical_store import _raw_to_typed_fundamentals

        yahoo_out = compute_fundamentals(**_yahoo_base_kwargs())
        yahoo_stored = _raw_to_typed_fundamentals(yahoo_out)["debt_to_equity"]

        facts = {
            "facts": {
                "us-gaap": {
                    "StockholdersEquity": {"units": {"USD": [_inst(1000.0, filed="2026-02-10", end="2025-12-31")]}},
                    "LongTermDebt": {"units": {"USD": [_inst(1500.0, filed="2026-02-10", end="2025-12-31")]}},
                }
            }
        }
        edgar_out = edgar_fundamentals.compute_pit_ratios(facts, "2026-02-10", price=150.0, shares=100.0)

        assert yahoo_out["debtToEquity"] == pytest.approx(150.0, abs=1e-6)   # raw yfinance-style x100
        assert yahoo_stored == pytest.approx(1.5, abs=1e-9)                  # what the store keeps
        assert edgar_out["debt_to_equity"] == pytest.approx(1.5, abs=1e-9)   # 1500 / 1000
        assert edgar_out["debt_to_equity"] == pytest.approx(yahoo_stored, abs=1e-9)

    def test_dividend_yield_matches(self):
        """base_kwargs() pays $4.00/share/yr at price $150 -> yahoo fraction
        4/150. EDGAR reports the AGGREGATE fiscal-year dollar amount (100
        shares * $4.00 = $400 total) against market_cap (150*100=15000) -- the
        same ratio via a different but mathematically equivalent path
        (total_dividends/market_cap == per_share_dividends/price)."""
        yahoo_out = compute_fundamentals(**_yahoo_base_kwargs())

        facts = {
            "facts": {
                "us-gaap": {
                    "PaymentsOfDividends": {"units": {"USD": [
                        _fy(400.0, filed="2026-02-10", start="2025-01-01", end="2025-12-31")]}},
                }
            }
        }
        edgar_out = edgar_fundamentals.compute_pit_ratios(facts, "2026-02-10", price=150.0, shares=100.0)

        assert yahoo_out["dividendYield"] == pytest.approx(4.0 / 150.0, abs=1e-6)
        assert edgar_out["dividend_yield"] == pytest.approx(4.0 / 150.0, abs=1e-6)
        assert edgar_out["dividend_yield"] == pytest.approx(yahoo_out["dividendYield"], abs=1e-6)
        # Guard against the wrong (x100) scaling explicitly, matching
        # TestScaleRules.test_dividend_yield_is_a_fraction's own guard.
        assert edgar_out["dividend_yield"] < 1.0


# --------------------------------------------------------------------------- #
# Period basis: flow facts are TTM, instants are the latest balance sheet.
# --------------------------------------------------------------------------- #

def _q(val, start, end, filed, fp, form="10-Q"):
    return {"val": val, "start": start, "end": end, "filed": filed, "fp": fp, "form": form}


def _calendar_year_facts():
    """A calendar-year filer through Q1 2025, as companyfacts lays it out:
    each 10-Q tags its 3-month figure AND the year-to-date figure; each 10-K
    the fiscal-year total. Quarterly diluted EPS 1.50 (TTM 6.00); quarterly
    dividends paid $1,000 (cash flow is YTD-only: 1,000 / 2,000 / 3,000; FY 4,000)."""
    eps = [
        _q(1.5, "2024-01-01", "2024-03-31", "2024-05-01", "Q1"),
        _q(1.5, "2024-04-01", "2024-06-30", "2024-08-01", "Q2"),
        _q(3.0, "2024-01-01", "2024-06-30", "2024-08-01", "Q2"),     # YTD 6M
        _q(1.5, "2024-07-01", "2024-09-30", "2024-11-01", "Q3"),
        _q(4.5, "2024-01-01", "2024-09-30", "2024-11-01", "Q3"),     # YTD 9M
        _q(6.0, "2024-01-01", "2024-12-31", "2025-02-15", "FY", form="10-K"),
        _q(1.5, "2025-01-01", "2025-03-31", "2025-05-01", "Q1"),
    ]
    div = [
        _q(1000.0, "2024-01-01", "2024-03-31", "2024-05-01", "Q1"),
        _q(2000.0, "2024-01-01", "2024-06-30", "2024-08-01", "Q2"),
        _q(3000.0, "2024-01-01", "2024-09-30", "2024-11-01", "Q3"),
        _q(4000.0, "2024-01-01", "2024-12-31", "2025-02-15", "FY", form="10-K"),
        _q(1000.0, "2025-01-01", "2025-03-31", "2025-05-01", "Q1"),
    ]
    return {"facts": {"us-gaap": {
        "EarningsPerShareDiluted": {"units": {"USD/shares": eps}},
        "PaymentsOfDividends": {"units": {"USD": div}},
    }}}


class TestFlowFactsAreTTM:
    PRICE, SHARES = 100.0, 1000.0   # market cap 100,000

    def _out(self, facts, as_of):
        return edgar_fundamentals.compute_pit_ratios(facts, as_of, self.PRICE, self.SHARES)

    def test_pe_uses_ttm_eps_not_the_latest_quarter(self):
        # Filed 2024-11-01 (Q3 10-Q): no full year yet and only Q1..Q3 -> no
        # complete TTM. The old code returned the latest-filed point (a 1.50
        # quarter or the 4.50 YTD) -> PE 66.7 or 22.2. Honest answer: NaN.
        out = self._out(_calendar_year_facts(), "2024-11-01")
        assert math.isnan(out["eps"]) and math.isnan(out["pe_ratio"])
        # After the 10-K: FY EPS 6.00 -> PE 100 / 6 = 16.67 (not 100 / 1.5 = 66.7).
        out = self._out(_calendar_year_facts(), "2025-02-15")
        assert out["eps"] == pytest.approx(6.0)
        assert out["pe_ratio"] == pytest.approx(100.0 / 6.0)
        # After Q1 2025: TTM = Q2 + Q3 2024 + derived Q4 (6.0 - 4.5 = 1.5) + Q1 2025 = 6.0.
        out = self._out(_calendar_year_facts(), "2025-05-01")
        assert out["eps"] == pytest.approx(6.0)
        assert out["pe_ratio"] == pytest.approx(16.6667, abs=1e-3)

    def test_ttm_quarters_win_when_they_end_after_the_fiscal_year(self):
        # Change Q1 2025 EPS to 2.50: TTM = 1.5 + 1.5 + 1.5 + 2.5 = 7.0 (ends
        # 2025-03-31, later than the FY ending 2024-12-31) -> PE 100 / 7.
        facts = _calendar_year_facts()
        facts["facts"]["us-gaap"]["EarningsPerShareDiluted"]["units"]["USD/shares"][-1]["val"] = 2.5
        out = self._out(facts, "2025-05-01")
        assert out["eps"] == pytest.approx(7.0)
        assert out["pe_ratio"] == pytest.approx(100.0 / 7.0)

    def test_dividend_yield_no_ytd_sawtooth(self):
        # The old code read the latest-filed YTD figure: 1%, 2%, 3%, 4% across
        # Q1/Q2/Q3/10-K. Year-to-date points are never a TTM, so before the
        # first 10-K the yield is NaN; from the 10-K on it is 4,000 / 100,000 = 4%.
        for as_of in ("2024-05-01", "2024-08-01", "2024-11-01"):
            assert math.isnan(self._out(_calendar_year_facts(), as_of)["dividend_yield"]), as_of
        assert self._out(_calendar_year_facts(), "2025-02-15")["dividend_yield"] == pytest.approx(0.04)
        # Q1 2025 10-Q: discrete Q1 = 1,000 but Q2/Q3 2024 have no discrete
        # quarter (cash-flow YTD only) -> no 4-quarter chain; the latest FY
        # (4%) is still the newest complete TTM. The old code read Q1's 1%.
        assert self._out(_calendar_year_facts(), "2025-05-01")["dividend_yield"] == pytest.approx(0.04)

    def test_points_filed_after_max_date_never_change_the_result(self):
        """Perturbation (lookahead) test: adding or restating points filed
        AFTER max_date must leave every ratio bit-identical."""
        as_of = "2025-02-15"
        base = self._out(_calendar_year_facts(), as_of)
        perturbed = _calendar_year_facts()
        gaap = perturbed["facts"]["us-gaap"]
        # A restatement of the FY 2024 figures and a brand-new quarter, both
        # filed one day after max_date.
        gaap["EarningsPerShareDiluted"]["units"]["USD/shares"] += [
            _q(999.0, "2024-01-01", "2024-12-31", "2025-02-16", "FY", form="10-K/A"),
            _q(-50.0, "2025-01-01", "2025-03-31", "2025-02-16", "Q1"),
        ]
        gaap["PaymentsOfDividends"]["units"]["USD"].append(
            _q(1e9, "2024-01-01", "2024-12-31", "2025-02-16", "FY", form="10-K/A"))
        gaap["StockholdersEquity"] = {"units": {"USD": [_inst(1.0, filed="2025-02-16", end="2024-12-31")]}}
        after = self._out(perturbed, as_of)
        for k, v in base.items():
            assert (math.isnan(v) and math.isnan(after[k])) or v == after[k], k
        # ...while the same perturbation IS visible once max_date reaches it:
        # TTM now ends 2025-03-31 = Q2 1.5 + Q3 1.5 + derived Q4 (999 - 4.5)
        # + Q1 (-50) = 947.5.
        assert self._out(perturbed, "2025-02-16")["eps"] == pytest.approx(947.5)

    def test_roe_and_operating_margin_use_ttm(self):
        facts = {"facts": {"us-gaap": {
            # FY 2024 10-K, then a Q1 2025 10-Q whose 3-month NI is 500.
            "NetIncomeLoss": {"units": {"USD": [
                _fy(8000.0, filed="2025-02-15", start="2024-01-01", end="2024-12-31"),
                _q(500.0, "2025-01-01", "2025-03-31", "2025-05-01", "Q1"),
            ]}},
            "OperatingIncomeLoss": {"units": {"USD": [
                _fy(10000.0, filed="2025-02-15", start="2024-01-01", end="2024-12-31"),
                _q(900.0, "2025-01-01", "2025-03-31", "2025-05-01", "Q1"),
            ]}},
            "Revenues": {"units": {"USD": [
                _fy(50000.0, filed="2025-02-15", start="2024-01-01", end="2024-12-31"),
                _q(3000.0, "2025-01-01", "2025-03-31", "2025-05-01", "Q1"),
            ]}},
            "StockholdersEquity": {"units": {"USD": [
                _inst(50000.0, filed="2025-05-01", end="2025-03-31"),   # current balance sheet
                _inst(40000.0, filed="2025-05-01", end="2024-12-31"),   # 10-Q comparative
            ]}},
        }}}
        out = self._out(facts, "2025-05-01")
        # Old: NI 500 / equity 40,000 (last-listed same-day point) = 1.25%.
        # New: FY NI 8,000 / latest equity 50,000 = 0.16.
        assert out["roe"] == pytest.approx(8000.0 / 50000.0)
        # Old: 900 / 3,000 = 30%. New: FY 10,000 / 50,000 = 20%.
        assert out["operating_margin"] == pytest.approx(0.20)

    def test_operating_margin_nan_when_periods_differ(self):
        facts = {"facts": {"us-gaap": {
            "OperatingIncomeLoss": {"units": {"USD": [
                _fy(10000.0, filed="2025-02-15", start="2024-01-01", end="2024-12-31")]}},
            "Revenues": {"units": {"USD": [
                _fy(50000.0, filed="2024-02-15", start="2023-01-01", end="2023-12-31")]}},
        }}}
        assert math.isnan(self._out(facts, "2025-05-01")["operating_margin"])

    def test_quarter_only_history_is_nan_not_a_lone_quarter(self):
        facts = {"facts": {"us-gaap": {"EarningsPerShareDiluted": {"units": {"USD/shares": [
            _q(1.5, "2025-01-01", "2025-03-31", "2025-05-01", "Q1")]}}}}}
        out = self._out(facts, "2025-05-01")
        assert math.isnan(out["eps"]) and math.isnan(out["pe_ratio"])


class TestInstantFacts:
    def test_latest_end_wins_over_same_day_comparative(self):
        # A 10-Q carries the current balance sheet AND the prior year-end
        # comparative, both with the same `filed` date; list order must not
        # decide. Current (2025-03-31) 50,000 beats comparative 40,000.
        current = _inst(50000.0, filed="2025-05-01", end="2025-03-31")
        comparative = _inst(40000.0, filed="2025-05-01", end="2024-12-31")
        for pts in ([current, comparative], [comparative, current]):
            facts = {"facts": {"us-gaap": {"StockholdersEquity": {"units": {"USD": pts}}}}}
            assert edgar_fundamentals.extract_latest_instant(
                facts, "StockholdersEquity", "2025-05-01") == 50000.0

    def test_restatement_of_same_date_replaces_original_only_once_filed(self):
        pts = [_inst(50000.0, filed="2025-05-01", end="2025-03-31"),
               _inst(52000.0, filed="2025-08-01", end="2025-03-31")]
        facts = {"facts": {"us-gaap": {"StockholdersEquity": {"units": {"USD": pts}}}}}
        assert edgar_fundamentals.extract_latest_instant(facts, "StockholdersEquity", "2025-06-01") == 50000.0
        assert edgar_fundamentals.extract_latest_instant(facts, "StockholdersEquity", "2025-08-01") == 52000.0


def test_fetch_companyfacts(monkeypatch):
    mock_get = mock.Mock(return_value=b'{"facts": {"us-gaap": {}}}')
    monkeypatch.setattr(edgar_fundamentals, "_http_get", mock_get)

    res = edgar_fundamentals.fetch_companyfacts("0000320193")
    assert "facts" in res


@pytest.fixture
def reset_edgar_state():
    """Clear the module-global CIK cache and throttle clock before AND after —
    thread-safety tests must not inherit or leak cross-test state (a stale
    _last_request_time would make the throttle sleep for real)."""
    edgar_fundamentals._cik_cache.clear()
    edgar_fundamentals._last_request_time = 0.0
    yield
    edgar_fundamentals._cik_cache.clear()
    edgar_fundamentals._last_request_time = 0.0


class TestThreadSafety:
    """The backfill script now drives this module from a ThreadPoolExecutor, so
    the throttle and the lazy CIK cache must be thread-safe."""

    def test_throttle_serializes_request_issuance(self, monkeypatch, reset_edgar_state, tmp_path):
        """Under N concurrent _http_get calls, consecutive requests are still
        issued >= _REQUEST_DELAY apart. An unlocked throttle would let a burst
        through with near-zero gaps and blow SEC's ≤10 req/s limit. Verified at
        W > 10 (per the plan).

        `_throttle()` now also calls `cross_process_throttle.wait_turn` -- redirect
        its state file to an isolated `tmp_path` location so this test never
        touches the real machine-shared `LOCAL_DATA_ROOT/rate_limits/edgar.state`.

        The two locks (the pre-existing in-process `threading.Lock` and the new
        `flock`-based one) are two SEPARATE critical sections, not one atomic
        block spanning both -- a thread can be descheduled between releasing the
        first and acquiring the second, so the real syscall overhead of the
        second lock (file open/flock/read/write/close, each of which can release
        the GIL) adds a small amount of extra scheduling jitter on top of the
        original single-lock implementation. At the original 0.02s interval /
        0.8x tolerance this occasionally clipped below the floor by ~1ms under
        12-thread contention (measured, not theoretical) -- bumped to 0.04s /
        0.6x, and then to 0.15s / 0.6x after that ALSO failed in CI.

        The second failure is the interesting one, because it says the previous
        fix moved the wrong variable. The tolerance was already loose (0.6x);
        what was marginal was the ABSOLUTE floor. At 0.04s that floor is 24ms,
        and GitHub's runner has 2 vCPUs shared by two xdist workers plus these
        12 threads -- scheduler jitter there is routinely tens of milliseconds,
        so one descheduled thread clips a gap under 24ms and the build goes
        red. It passed locally every time (10 cores) and failed on the runner:
        the signature of a contention-sensitive threshold, not a real defect.

        Raising the INTERVAL rather than loosening the tolerance again is what
        actually buys margin. At 0.15s the floor is 90ms, so the same jitter is
        a small fraction of it instead of most of it, while a genuinely
        unlocked throttle still produces ~0 gaps and still fails by an order of
        magnitude. Cost is ~1.8s for this one test (12 x 0.15s serialized).

        If this goes marginal a THIRD time, do not widen the margin again --
        assert the property directly instead (median gap near the interval AND
        minimum gap far above zero). 'every gap >= a fixed fraction of the
        interval' is inherently jitter-fragile on a contended runner.
        """
        import threading
        import time

        monkeypatch.setattr(edgar_fundamentals, "_REQUEST_DELAY", 0.15)
        monkeypatch.setattr(
            edgar_fundamentals, "_edgar_throttle_state_path_override", tmp_path / "edgar.state"
        )

        issued: list[float] = []
        issued_lock = threading.Lock()

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b"{}"

        def _fake_urlopen(req, timeout=10):
            with issued_lock:
                issued.append(time.monotonic())
            return _FakeResp()

        monkeypatch.setattr(edgar_fundamentals.urllib.request, "urlopen", _fake_urlopen)

        n = 12
        threads = [
            threading.Thread(target=lambda: edgar_fundamentals._http_get("https://x.test/y"))
            for _ in range(n)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(issued) == n
        issued.sort()
        gaps = [b - a for a, b in zip(issued, issued[1:])]
        # 0.6x tolerance for scheduler jitter, now against a 0.15s interval --
        # so the floor is 90ms, comfortably above the tens-of-ms jitter a
        # 2-vCPU CI runner produces under this much contention. A broken
        # throttle produces ~0 gaps, still an order of magnitude below it.
        assert all(g >= 0.15 * 0.6 for g in gaps), gaps


class _NoSleepClock:
    """A stand-in for the ``time`` MODULE that delegates everything except
    ``sleep``, which becomes a no-op.

    Substituted for ONE of ``_throttle()``'s two throttle layers so that layer
    can no longer actually block, leaving the other one solely responsible for
    the spacing the test then asserts. Note this replaces the module-level
    ``time`` *reference* inside one module (``monkeypatch.setattr("<mod>.time",
    ...)``) rather than setting an attribute on the real ``time`` module --
    the latter is a single shared object, so poking ``sleep`` on it would
    neutralize BOTH layers at once and defeat the purpose. This mirrors the
    module-reference patching ``tests/test_gdelt_rate_limiter.py``'s ``clock``
    fixture already uses.
    """

    def __init__(self, base):
        self._base = base

    def __getattr__(self, name):
        return getattr(self._base, name)

    def sleep(self, seconds):
        # `seconds` is intentionally unused -- this stand-in exists precisely
        # to make the sleep a no-op.
        return None


class TestThrottleLayersIndependently:
    """``_throttle()`` has TWO spacing layers -- an in-process ``threading.Lock``
    and ``cross_process_throttle.wait_turn``'s ``flock`` -- and both enforce the
    SAME ``_REQUEST_DELAY``. That makes them fully redundant for
    ``TestThreadSafety``'s assertion above: sabotaging either one alone leaves
    that test green (verified by direct sabotage, not by reading), so either
    layer could be deleted, deadlocked, or silently made to return early with no
    test noticing.

    They are NOT interchangeable in production. The in-process lock spaces
    threads within ONE process; ``wait_turn`` spaces requests across this repo's
    many concurrent git worktrees, each of which is an independent process that
    otherwise believes it owns the whole ~10 req/s SEC budget (the reason F8 --
    docs/module_efficiency_redundancy_audit.md -- added it). Losing either one
    silently means blowing that budget in exactly one of those two dimensions.

    These two tests pin each layer on its own by neutralizing the other, so a
    regression in either is caught by a failing test rather than by an IP block.
    """

    # Eight threads rather than TestThreadSafety's twelve: layer attribution,
    # not peak contention, is what these two assert (the W > 10 case stays
    # covered by that test), and fewer threads means less scheduler jitter
    # against the same 90 ms floor and ~1.2 s instead of ~1.8 s per test.
    N_THREADS = 8

    def _run_concurrent_gets(self, monkeypatch, tmp_path):
        """Fire N concurrent ``_http_get`` calls and return the sorted gaps
        between successive request issuances."""
        import threading
        import time

        monkeypatch.setattr(edgar_fundamentals, "_REQUEST_DELAY", 0.15)
        monkeypatch.setattr(
            edgar_fundamentals, "_edgar_throttle_state_path_override", tmp_path / "edgar.state"
        )

        issued: list[float] = []
        issued_lock = threading.Lock()

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b"{}"

        def _fake_urlopen(req, timeout=10):
            with issued_lock:
                issued.append(time.monotonic())
            return _FakeResp()

        monkeypatch.setattr(edgar_fundamentals.urllib.request, "urlopen", _fake_urlopen)

        threads = [
            threading.Thread(target=lambda: edgar_fundamentals._http_get("https://x.test/y"))
            for _ in range(self.N_THREADS)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(issued) == self.N_THREADS
        issued.sort()
        return [b - a for a, b in zip(issued, issued[1:])]

    def test_in_process_layer_alone_serializes_request_issuance(
        self, monkeypatch, reset_edgar_state, tmp_path
    ):
        """With the cross-process layer unable to block, the in-process
        ``threading.Lock`` must still space consecutive requests on its own.

        Fails if the in-process sleep is removed or the lock stops being held
        across it; unaffected by anything done to ``wait_turn``.
        """
        import time as _real_time

        from data import cross_process_throttle

        monkeypatch.setattr(cross_process_throttle, "time", _NoSleepClock(_real_time))

        gaps = self._run_concurrent_gets(monkeypatch, tmp_path)
        # Same 0.15 s interval and 0.6x tolerance as TestThreadSafety -- see
        # that test's docstring for why the margin is where it is and why
        # widening it again is the wrong fix.
        assert all(g >= 0.15 * 0.6 for g in gaps), gaps

    def test_cross_process_layer_alone_serializes_request_issuance(
        self, monkeypatch, reset_edgar_state, tmp_path
    ):
        """With the in-process layer unable to block, ``wait_turn``'s ``flock``
        must still space consecutive requests on its own.

        Fails if ``wait_turn``'s sleep is removed, if it stops holding the lock
        across that sleep, or if ``_throttle()`` simply stops calling it --
        i.e. this covers the wiring, not just the implementation. Unaffected by
        anything done to the in-process block.
        """
        import time as _real_time

        monkeypatch.setattr(edgar_fundamentals, "time", _NoSleepClock(_real_time))

        gaps = self._run_concurrent_gets(monkeypatch, tmp_path)
        assert all(g >= 0.15 * 0.6 for g in gaps), gaps


class TestCooldownCircuitBreaker:
    """New for F8 (docs/module_efficiency_redundancy_audit.md): EDGAR
    previously had the spacing throttle but no cooldown/circuit-breaker at
    all, unlike its FMP/GDELT siblings. Mirrors
    tests/test_fmp_client.py's TestCooldown class conventions."""

    def _http_error(self, code):
        import urllib.error
        return urllib.error.HTTPError(
            url="https://x.test/y", code=code, msg="err", hdrs=None, fp=None
        )

    def test_first_call_is_not_in_cooldown(self, reset_edgar_state):
        assert edgar_fundamentals._edgar_in_cooldown() is False

    def test_consecutive_429s_open_the_cooldown(self, monkeypatch, reset_edgar_state):
        monkeypatch.setattr(settings, "EDGAR_COOLDOWN_THRESHOLD", 3)
        monkeypatch.setattr(settings, "EDGAR_COOLDOWN_SECONDS", 300.0)
        monkeypatch.setattr(edgar_fundamentals, "_REQUEST_DELAY", 0.0)

        def _fake_urlopen(req, timeout=10):
            raise self._http_error(429)

        monkeypatch.setattr(edgar_fundamentals.urllib.request, "urlopen", _fake_urlopen)

        for _ in range(3):
            with pytest.raises(Exception):
                edgar_fundamentals._http_get("https://x.test/y")

        assert edgar_fundamentals._edgar_in_cooldown() is True

    def test_cooldown_skips_the_request_entirely(self, monkeypatch, reset_edgar_state):
        monkeypatch.setattr(settings, "EDGAR_COOLDOWN_THRESHOLD", 1)
        monkeypatch.setattr(settings, "EDGAR_COOLDOWN_SECONDS", 300.0)
        monkeypatch.setattr(edgar_fundamentals, "_REQUEST_DELAY", 0.0)

        calls = {"n": 0}

        def _fake_urlopen(req, timeout=10):
            calls["n"] += 1
            raise self._http_error(429)

        monkeypatch.setattr(edgar_fundamentals.urllib.request, "urlopen", _fake_urlopen)

        with pytest.raises(Exception):
            edgar_fundamentals._http_get("https://x.test/y")
        assert calls["n"] == 1

        # Cooldown is now open (threshold=1) -- the next call must be
        # skipped WITHOUT reaching urlopen at all.
        with pytest.raises(edgar_fundamentals.EdgarUnavailable):
            edgar_fundamentals._http_get("https://x.test/y")
        assert calls["n"] == 1, "urlopen must not be called while the cooldown is open"

    def test_a_success_clears_the_consecutive_count(self, monkeypatch, reset_edgar_state):
        monkeypatch.setattr(settings, "EDGAR_COOLDOWN_THRESHOLD", 3)
        monkeypatch.setattr(edgar_fundamentals, "_REQUEST_DELAY", 0.0)

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b"{}"

        responses = [self._http_error(429), self._http_error(429), _FakeResp()]

        def _fake_urlopen(req, timeout=10):
            resp = responses.pop(0)
            if isinstance(resp, Exception):
                raise resp
            return resp

        monkeypatch.setattr(edgar_fundamentals.urllib.request, "urlopen", _fake_urlopen)

        with pytest.raises(Exception):
            edgar_fundamentals._http_get("https://x.test/y")
        with pytest.raises(Exception):
            edgar_fundamentals._http_get("https://x.test/y")
        edgar_fundamentals._http_get("https://x.test/y")  # succeeds

        assert edgar_fundamentals._edgar_consecutive_failures == 0
        assert edgar_fundamentals._edgar_in_cooldown() is False

    def test_a_404_clears_the_breaker_not_treated_as_host_failure(self, monkeypatch, reset_edgar_state):
        """Mirrors data/fmp_client.py::_fmp_note_answered's documented
        reasoning: 'that ticker doesn't exist' answers the request just as
        squarely as a 200 -- it must not count toward the cooldown."""
        monkeypatch.setattr(settings, "EDGAR_COOLDOWN_THRESHOLD", 1)
        monkeypatch.setattr(edgar_fundamentals, "_REQUEST_DELAY", 0.0)

        def _fake_urlopen(req, timeout=10):
            raise self._http_error(404)

        monkeypatch.setattr(edgar_fundamentals.urllib.request, "urlopen", _fake_urlopen)

        with pytest.raises(Exception):
            edgar_fundamentals._http_get("https://x.test/y")

        assert edgar_fundamentals._edgar_in_cooldown() is False

    def test_get_cik_degrades_gracefully_when_cooldown_open(self, monkeypatch, reset_edgar_state):
        """The two real call sites (get_cik, fetch_companyfacts) already
        wrap _http_get in a broad except -- confirm EdgarUnavailable is
        caught by that existing degrade-to-None path with no special
        casing needed."""
        monkeypatch.setattr(settings, "EDGAR_COOLDOWN_THRESHOLD", 1)
        monkeypatch.setattr(edgar_fundamentals, "_REQUEST_DELAY", 0.0)
        edgar_fundamentals._edgar_cooldown_until = edgar_fundamentals.time.monotonic() + 300.0

        assert edgar_fundamentals.get_cik("AAPL") is None

    def test_reset_edgar_rate_limiter_clears_state(self, reset_edgar_state):
        edgar_fundamentals._edgar_consecutive_failures = 5
        edgar_fundamentals._edgar_cooldown_until = edgar_fundamentals.time.monotonic() + 300.0
        edgar_fundamentals._edgar_cooldown_logged = True

        edgar_fundamentals.reset_edgar_rate_limiter()

        assert edgar_fundamentals._edgar_consecutive_failures == 0
        assert edgar_fundamentals._edgar_cooldown_until == 0.0
        assert edgar_fundamentals._edgar_cooldown_logged is False

    def test_cik_cache_fetched_once_under_concurrency(self, monkeypatch, reset_edgar_state):
        """W threads racing into get_cik with an empty cache trigger exactly ONE
        company_tickers.json fetch (the double-checked lock), not W."""
        import threading

        data = b'{"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."}}'
        call_count = {"n": 0}
        count_lock = threading.Lock()

        def _counting_http_get(url):
            with count_lock:
                call_count["n"] += 1
            return data

        monkeypatch.setattr(edgar_fundamentals, "_http_get", _counting_http_get)

        results: list = []
        res_lock = threading.Lock()

        def worker():
            r = edgar_fundamentals.get_cik("AAPL")
            with res_lock:
                results.append(r)

        threads = [threading.Thread(target=worker) for _ in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert call_count["n"] == 1
        assert all(r == "0000320193" for r in results)


# ---------------------------------------------------------------------------
# Bug sweep 2026-11 (data layer), group C: P11
# ---------------------------------------------------------------------------


class TestTransportErrorsAndCikFailureMemo:
    """Regression (P11): a transport error (URLError, socket timeout) never
    counted toward the EDGAR breaker, and get_cik remembered nothing about a
    failed company_tickers.json download, so a serial pre-warm paid one full
    10 s timeout per symbol while sec.gov was unreachable."""

    @pytest.mark.parametrize("make_exc", [
        lambda: edgar_fundamentals.urllib.error.URLError(ConnectionRefusedError(111, "refused")),
        lambda: TimeoutError("timed out"),
    ])
    def test_transport_errors_open_the_cooldown(self, monkeypatch, reset_edgar_state, make_exc):
        monkeypatch.setattr(settings, "EDGAR_COOLDOWN_THRESHOLD", 3)
        monkeypatch.setattr(settings, "EDGAR_COOLDOWN_SECONDS", 300.0)
        monkeypatch.setattr(edgar_fundamentals, "_REQUEST_DELAY", 0.0)
        calls = {"n": 0}

        def _fake_urlopen(req, timeout=10):
            calls["n"] += 1
            raise make_exc()

        monkeypatch.setattr(edgar_fundamentals.urllib.request, "urlopen", _fake_urlopen)
        for _ in range(3):
            with pytest.raises(Exception):
                edgar_fundamentals._http_get("https://x.test/y")
        assert edgar_fundamentals._edgar_in_cooldown() is True
        with pytest.raises(edgar_fundamentals.EdgarUnavailable):
            edgar_fundamentals._http_get("https://x.test/y")
        assert calls["n"] == 3

    def test_failed_ticker_map_download_is_remembered(self, monkeypatch, reset_edgar_state):
        monkeypatch.setattr(settings, "EDGAR_COOLDOWN_SECONDS", 300.0)
        calls = {"n": 0}

        def _failing_http_get(url):
            calls["n"] += 1
            raise edgar_fundamentals.urllib.error.URLError("unreachable")

        monkeypatch.setattr(edgar_fundamentals, "_http_get", _failing_http_get)
        for sym in ("AAPL", "MSFT", "NVDA", "AMZN"):
            assert edgar_fundamentals.get_cik(sym) is None
        assert calls["n"] == 1, f"company_tickers.json was requested {calls['n']} times"

    def test_ticker_map_retried_after_the_window(self, monkeypatch, reset_edgar_state):
        monkeypatch.setattr(settings, "EDGAR_COOLDOWN_SECONDS", 300.0)
        responses = [edgar_fundamentals.urllib.error.URLError("unreachable"),
                     b'{"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."}}']

        def _http_get(url):
            r = responses.pop(0)
            if isinstance(r, Exception):
                raise r
            return r

        monkeypatch.setattr(edgar_fundamentals, "_http_get", _http_get)
        assert edgar_fundamentals.get_cik("AAPL") is None
        # Window expires -> the next call downloads again and succeeds.
        monkeypatch.setattr(edgar_fundamentals, "_cik_fetch_failed_until", 0.0, raising=False)
        assert edgar_fundamentals.get_cik("AAPL") == "0000320193"

    def test_reset_clears_the_ticker_map_failure_memo(self, monkeypatch, reset_edgar_state):
        monkeypatch.setattr(settings, "EDGAR_COOLDOWN_SECONDS", 300.0)
        monkeypatch.setattr(
            edgar_fundamentals, "_http_get",
            mock.Mock(side_effect=edgar_fundamentals.urllib.error.URLError("x")),
        )
        assert edgar_fundamentals.get_cik("AAPL") is None
        edgar_fundamentals.reset_edgar_rate_limiter()
        assert getattr(edgar_fundamentals, "_cik_fetch_failed_until", 0.0) == 0.0


class TestGetCikStatus:
    """Batch review 28 br011: ``get_cik_status`` decides "no such ticker" vs
    "the ticker map could not be loaded" inside get_cik's own branches, so a
    map another thread loads a moment later cannot turn a failed lookup into a
    false ``no_cik``."""

    def test_an_override_is_a_loaded_answer(self, monkeypatch, reset_edgar_state):
        monkeypatch.setattr(edgar_fundamentals, "_http_get", mock.Mock(side_effect=AssertionError("no fetch")))
        assert edgar_fundamentals.get_cik_status("xom") == ("0000034088", True)

    def test_a_loaded_map_miss_is_no_such_ticker(self, mock_tickers, reset_edgar_state, monkeypatch):
        from data import edgar_disk_cache

        monkeypatch.setattr(edgar_disk_cache, "read_cik_map", lambda allow_stale=False: {})
        monkeypatch.setattr(edgar_disk_cache, "write_cik_map", lambda m: None)
        assert edgar_fundamentals.get_cik_status("AAPL") == ("0000320193", True)
        assert edgar_fundamentals.get_cik_status("UNKNOWN") == (None, True)
        assert edgar_fundamentals.get_cik("AAPL") == "0000320193"

    def test_a_failed_download_is_unloaded_even_if_the_cache_fills_right_after(self, monkeypatch, reset_edgar_state):
        from data import edgar_disk_cache

        monkeypatch.setattr(settings, "EDGAR_COOLDOWN_SECONDS", 300.0)
        monkeypatch.setattr(edgar_fundamentals, "_cik_fetch_failed_until", 0.0, raising=False)
        monkeypatch.setattr(
            edgar_fundamentals, "_http_get",
            mock.Mock(side_effect=edgar_fundamentals.urllib.error.URLError("unreachable")),
        )

        def _read(allow_stale=False):
            if allow_stale:
                # Another thread finishes loading the map while this one is
                # still in its failure branch.
                edgar_fundamentals._cik_cache["MSFT"] = "0000789019"
            return {}

        monkeypatch.setattr(edgar_disk_cache, "read_cik_map", _read)
        assert edgar_fundamentals.get_cik_status("AAPL") == (None, False)
        # The old two-step check read the cache AFTER that fill and called it "no_cik".
        assert edgar_fundamentals.cik_map_loaded() is True

    def test_an_empty_ticker_map_is_a_failed_load_not_no_such_ticker(self, monkeypatch, reset_edgar_state):
        """Review of #1701: SEC answering 200 with no tickers must not read as
        "map loaded" (every symbol would then be reported as no_cik); it takes
        the failure path and starts the cooldown, so later symbols don't
        re-download the map one by one."""
        from data import edgar_disk_cache

        monkeypatch.setattr(settings, "EDGAR_COOLDOWN_SECONDS", 300.0)
        monkeypatch.setattr(edgar_fundamentals, "_cik_fetch_failed_until", 0.0, raising=False)
        http = mock.Mock(return_value=b"{}")
        monkeypatch.setattr(edgar_fundamentals, "_http_get", http)
        monkeypatch.setattr(edgar_disk_cache, "read_cik_map", lambda allow_stale=False: {})
        written = []
        monkeypatch.setattr(edgar_disk_cache, "write_cik_map", written.append)
        assert edgar_fundamentals.get_cik_status("AAPL") == (None, False)
        assert edgar_fundamentals.get_cik_status("MSFT") == (None, False)
        assert http.call_count == 1          # the cooldown holds the second lookup
        assert written == []                 # an empty map is never cached to disk

    def test_inside_the_failure_window_the_status_is_unloaded(self, monkeypatch, reset_edgar_state):
        import time as _time

        monkeypatch.setattr(edgar_fundamentals, "_cik_fetch_failed_until", _time.monotonic() + 300.0, raising=False)
        assert edgar_fundamentals.get_cik_status("AAPL") == (None, False)


def _two_class_cover_page_facts():
    """A two-class issuer (Class A 300M, Class B 50M) whose 10-K cover page
    carries one dei record per class for the same date and accession, plus an
    older single-record filing that must not be read."""
    return {
        "facts": {
            "dei": {
                "EntityCommonStockSharesOutstanding": {
                    "units": {"shares": [
                        {"val": 340_000_000.0, "end": "2019-07-20", "filed": "2019-07-25",
                         "accn": "0000000000-19-000001"},
                        {"val": 300_000_000.0, "end": "2020-01-31", "filed": "2020-02-05",
                         "accn": "0000000000-20-000001"},
                        {"val": 50_000_000.0, "end": "2020-01-31", "filed": "2020-02-05",
                         "accn": "0000000000-20-000001"},
                    ]}
                }
            },
            "us-gaap": {
                "CommonStockSharesOutstanding": {
                    "units": {"shares": [{"val": 1.0, "end": "2019-12-31", "filed": "2020-02-05"}]}
                },
            },
        }
    }


def test_extract_shares_sums_every_class_on_a_multi_class_cover_page():
    """Audit w318: the latest-instant read kept ONE class (dedup by end date),
    so a two-class issuer's share count, market cap, P/B and dividend yield
    were all computed on a fraction of its shares."""
    facts = _two_class_cover_page_facts()
    assert edgar_fundamentals.extract_shares(facts, "2020-02-10") == 350_000_000.0
    # Before the multi-class filing, the older single-class count is read.
    assert edgar_fundamentals.extract_shares(facts, "2020-01-15") == 340_000_000.0


def test_compute_pit_ratios_market_cap_uses_the_summed_share_count():
    facts = _two_class_cover_page_facts()
    shares = edgar_fundamentals.extract_shares(facts, "2020-02-10")
    out = edgar_fundamentals.compute_pit_ratios(facts, "2020-02-10", 10.0, shares)
    assert out["market_cap"] == pytest.approx(3_500_000_000.0)


def test_extract_shares_unparseable_date_falls_back_to_us_gaap_then_zero():
    facts = _two_class_cover_page_facts()
    # An unparseable date reads nothing from either leg -- 0.0, never a guess.
    assert edgar_fundamentals.extract_shares(facts, "not-a-date") == 0.0


class TestCikMapLoaded:
    """Batch review 27 br001: after a ``get_cik`` miss, tell "SEC lists no such
    ticker" (map loaded) from "the map could not be loaded" (a failed lookup)."""

    def test_a_miss_against_a_loaded_map_is_a_definite_answer(self, mock_tickers, monkeypatch):
        from data import edgar_disk_cache
        monkeypatch.setattr(edgar_disk_cache, "read_cik_map", lambda allow_stale=False: {})
        assert edgar_fundamentals.get_cik("UNKNOWN") is None
        assert edgar_fundamentals.cik_map_loaded() is True

    def test_a_miss_with_no_map_at_all_is_a_failed_lookup(self, monkeypatch, reset_edgar_state):
        from data import edgar_disk_cache
        monkeypatch.setattr(edgar_disk_cache, "read_cik_map", lambda allow_stale=False: {})
        monkeypatch.setattr(edgar_fundamentals, "_cik_fetch_failed_until", 0.0, raising=False)
        monkeypatch.setattr(
            edgar_fundamentals, "_http_get",
            mock.Mock(side_effect=edgar_fundamentals.urllib.error.URLError("down")),
        )
        assert edgar_fundamentals.get_cik("AAPL") is None
        assert edgar_fundamentals.cik_map_loaded() is False
