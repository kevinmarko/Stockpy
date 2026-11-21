"""Tests for data/fundamentals_crosscheck.py — EDGAR vs FMP fundamentals cross-check.

Fully offline: companyfacts and FMP payloads are hand-built in the real
response shapes (companyfacts ``facts.<ns>.<concept>.units.<unit>[]`` rows;
FMP rows as probed live 2026-11-16) with made-up numbers.
"""
from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace

import pytest

from data import fundamentals_crosscheck as fc

TODAY = date(2026, 11, 16)


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------

def dur(start, end, val, filed, form="10-Q"):
    return {"start": start, "end": end, "val": val, "filed": filed, "form": form, "accn": f"a-{filed}"}


def inst(end, val, filed, accn=None):
    return {"end": end, "val": val, "filed": filed, "accn": accn or f"a-{filed}"}


# FY2026 (Oct 2025 – Sep 2026), Q4 tagged only inside the FY total, as in a real 10-K.
REVENUE_ROWS = [
    dur("2024-12-29", "2025-03-29", 90.0, "2025-05-02"),            # older quarter
    dur("2025-03-30", "2025-06-28", 94.0, "2025-08-01"),
    dur("2025-06-29", "2025-09-27", 102.0, "2025-10-31", "10-K"),  # explicit Q4 FY2025
    dur("2025-09-28", "2025-12-27", 124.0, "2026-01-30"),          # Q1 FY2026
    dur("2025-12-28", "2026-03-28", 95.0, "2026-05-01"),           # Q2
    dur("2026-03-29", "2026-06-27", 94.0, "2026-08-01"),           # Q3
    dur("2025-09-28", "2026-09-26", 427.0, "2026-10-31", "10-K"),  # FY → Q4 = 427 - 313 = 114
]


def facts(revenue=REVENUE_ROWS, net_income=None, shares=None, equity=None, ltd=None):
    us = {"Revenues": {"units": {"USD": revenue}}}
    if net_income is not None:
        us["NetIncomeLoss"] = {"units": {"USD": net_income}}
    if equity is not None:
        us["StockholdersEquity"] = {"units": {"USD": equity}}
    if ltd is not None:
        us["LongTermDebt"] = {"units": {"USD": ltd}}
    dei = {}
    if shares is not None:
        dei["EntityCommonStockSharesOutstanding"] = {"units": {"shares": shares}}
    return {"facts": {"us-gaap": us, "dei": dei}}


class FMPUnavailable(Exception):
    pass


def fake_fmp(*, ttm=None, quarterly=None, shares=None, ratios=None, out_of_plan=()):
    """A stand-in for data.fmp_client: a value raises FMPUnavailable when it is an Exception."""
    dead = set(out_of_plan)

    def endpoint(path, payload):
        def fn(symbol, *args):
            if path in dead:
                raise FMPUnavailable(f"FMP endpoint '{path}' is out of plan; request skipped.")
            if isinstance(payload, Exception):
                raise payload
            return payload
        return fn

    return SimpleNamespace(
        FMPUnavailable=FMPUnavailable,
        is_endpoint_out_of_plan=lambda path: path in dead,
        income_statement_ttm=endpoint("income-statement-ttm", ttm),
        income_statement=endpoint("income-statement", quarterly),
        shares_float=endpoint("shares-float", shares),
        ratios_ttm=endpoint("ratios-ttm", ratios),
    )


def edgar(f, cik="0000000001"):
    return lambda sym: (cik, f, None)


# ---------------------------------------------------------------------------
# EDGAR side
# ---------------------------------------------------------------------------

class TestEdgarTTM:
    def test_ttm_derives_q4_from_fy_and_sums_four_quarters(self):
        v, why = fc.edgar_ttm(facts(), "Revenues", TODAY)
        assert why is None
        assert v.value == pytest.approx(124 + 95 + 94 + 114)
        assert (v.period_start, v.period_end) == ("2025-09-28", "2026-09-26")
        assert "derived" in v.note

    def test_point_in_time_ignores_later_filings(self):
        # Before the 10-K was filed the latest quarter is Q3 FY2026.
        v, _ = fc.edgar_ttm(facts(), "Revenues", date(2026, 10, 1))
        assert v.period_end == "2026-06-27"
        assert v.value == pytest.approx(102 + 124 + 95 + 94)

    def test_restatement_filed_later_wins(self):
        rows = REVENUE_ROWS + [dur("2026-03-29", "2026-06-27", 96.0, "2026-09-01")]
        v, _ = fc.edgar_ttm(facts(revenue=rows), "Revenues", TODAY)
        assert v.value == pytest.approx(124 + 95 + 96 + (427 - 124 - 95 - 96))

    def test_gap_in_quarters_is_incomplete_not_a_partial_sum(self):
        rows = [r for r in REVENUE_ROWS if r["end"] not in ("2025-12-27",)]
        v, why = fc.edgar_ttm(facts(revenue=rows), "Revenues", TODAY)
        assert v is None and why == "edgar_ttm_incomplete"

    def test_missing_concept(self):
        assert fc.edgar_ttm(facts(), "NetIncomeLoss", TODAY) == (None, "edgar_concept_missing")

    def test_shares_sums_classes_of_the_latest_filing(self):
        f = facts(shares=[inst("2026-07-20", 100.0, "2026-08-01"),
                          inst("2026-10-17", 60.0, "2026-10-31", "k"), inst("2026-10-17", 40.0, "2026-10-31", "k")])
        v, _ = fc.edgar_shares(f, TODAY)
        assert v.value == 100.0 and v.period_end == "2026-10-17" and "2 share classes" in v.note

    def test_debt_to_equity_same_balance_sheet_date(self):
        f = facts(equity=[inst("2026-06-27", 50.0, "2026-08-01"), inst("2026-09-26", 80.0, "2026-10-31")],
                  ltd=[inst("2026-06-27", 100.0, "2026-08-01")])
        v, _ = fc.edgar_debt_to_equity(f, TODAY)
        assert v.value == pytest.approx(2.0) and v.period_end == "2026-06-27"


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------

def run(f, api, **kw):
    return fc.crosscheck_symbol("aapl", edgar_fetch=edgar(f), fmp_api=api, today=TODAY, **kw)


class TestCrosscheck:
    def test_agree_and_disagree_like_period(self):
        f = facts(net_income=[dur(r["start"], r["end"], r["val"] / 4, r["filed"], r["form"]) for r in REVENUE_ROWS])
        api = fake_fmp(ttm=[{"date": "2026-09-26", "revenue": 428.0, "netIncome": 200.0, "filingDate": "2026-10-31"}])
        r = run(f, api)
        rev, ni = r.metrics["revenue_ttm"], r.metrics["net_income_ttm"]
        assert rev.status == "agree" and rev.rel_diff == pytest.approx(1 / 428, abs=1e-6)
        assert ni.status == "disagree" and ni.rel_diff > fc.DEFAULT_TOLERANCE
        assert rev.edgar.source == "sec_edgar" and rev.fmp.endpoint.startswith("income-statement-ttm")

    def test_mismatched_period_is_not_comparable_not_a_disagreement(self):
        api = fake_fmp(ttm=[{"date": "2026-06-27", "revenue": 999.0}])
        c = run(facts(), api).metrics["revenue_ttm"]
        assert c.status == "not_comparable" and c.reason == "period_mismatch" and c.rel_diff is None

    def test_402_plan_skip_falls_back_to_dated_quarterlies(self):
        q = [{"date": d, "revenue": v} for d, v in
             (("2026-09-26", 114.0), ("2026-06-27", 94.0), ("2026-03-28", 95.0), ("2025-12-27", 124.0))]
        api = fake_fmp(quarterly=q, out_of_plan={"income-statement-ttm"})
        c = run(facts(), api).metrics["revenue_ttm"]
        assert c.status == "agree" and c.fmp.value == 427.0
        assert "fmp_plan_restricted:income-statement-ttm" in c.fmp.note

    def test_402_on_both_is_unavailable_with_explicit_reason(self):
        api = fake_fmp(out_of_plan={"income-statement-ttm", "income-statement"})
        c = run(facts(), api).metrics["revenue_ttm"]
        assert c.status == "unavailable" and c.fmp.value is None
        assert c.fmp.unavailable_reason == ("fmp_plan_restricted:income-statement-ttm; "
                                            "fmp_plan_restricted:income-statement?period=quarter")

    def test_non_consecutive_quarterlies_are_not_summed(self):
        q = [{"date": d, "revenue": 1.0} for d in ("2026-09-26", "2026-06-27", "2025-12-27", "2025-09-27")]
        api = fake_fmp(quarterly=q, out_of_plan={"income-statement-ttm"})
        assert run(facts(), api).metrics["revenue_ttm"].fmp.unavailable_reason.endswith("fmp_ttm_incomplete")

    def test_undated_ratios_ttm_never_compared(self):
        f = facts(equity=[inst("2026-09-26", 80.0, "2026-10-31")], ltd=[inst("2026-09-26", 80.0, "2026-10-31")])
        api = fake_fmp(ratios=[{"symbol": "AAPL", "debtToEquityRatioTTM": 5.0}])
        c = run(f, api).metrics["debt_to_equity"]
        assert c.status == "not_comparable" and c.reason == "fmp_period_end_not_reported"
        assert c.edgar.value == 1.0 and c.fmp.value == 5.0 and "definitions differ" in c.note

    def test_shares_within_window_compared_outside_not(self):
        f = facts(shares=[inst("2026-10-17", 100.0, "2026-10-31")])
        near = run(f, fake_fmp(shares=[{"date": "2026-11-14 00:00:00", "outstandingShares": 101}]))
        far = run(f, fake_fmp(shares=[{"date": "2027-03-01", "outstandingShares": 101}]))
        assert near.metrics["shares_outstanding"].status == "agree"
        assert far.metrics["shares_outstanding"].reason == "as_of_mismatch"

    def test_past_as_of_makes_fmp_not_point_in_time(self):
        api = fake_fmp(ttm=[{"date": "2026-06-27", "revenue": 415.0}])
        c = run(facts(), api, as_of=date(2026, 10, 1)).metrics["revenue_ttm"]
        assert c.status == "not_comparable" and c.reason == "fmp_not_point_in_time"

    def test_unmapped_ticker_is_explicitly_unavailable(self):
        r = fc.crosscheck_symbol("ZZZZ", edgar_fetch=lambda s: (None, None, "ticker_not_mapped_to_cik"),
                                 fmp_api=fake_fmp(), today=TODAY)
        for c in r.metrics.values():
            assert c.status == "unavailable"
            assert c.edgar.unavailable_reason == "ticker_not_mapped_to_cik"
            assert c.edgar.value is None and c.fmp.value is None  # never a fabricated 0

    def test_no_key_and_empty_payloads(self):
        api = fake_fmp(ttm=FMPUnavailable("FMP_API_KEY is not set (settings.FMP_API_KEY); request skipped."),
                       quarterly=[], shares=[], ratios={})
        r = run(facts(), api)
        assert r.metrics["revenue_ttm"].fmp.unavailable_reason == "fmp_api_key_unset; fmp_no_data"
        assert r.metrics["shares_outstanding"].fmp.unavailable_reason == "fmp_no_data"

    def test_one_symbol_crash_is_dead_lettered(self):
        def boom(sym):
            raise RuntimeError("sec down")
        r = fc.crosscheck_symbol("AAPL", edgar_fetch=boom, fmp_api=fake_fmp(), today=TODAY)
        assert r.error.startswith("RuntimeError") and all(c.status == "unavailable" for c in r.metrics.values())

    def test_rel_diff_degenerate_guard(self):
        assert fc.rel_diff(0.0, 0.0) == 0.0
        assert fc.rel_diff(1e-13, -1e-13) == 0.0


class TestCLI:
    def test_json_output_and_exit_code(self, monkeypatch, capsys):
        f = facts()
        monkeypatch.setattr(fc, "_default_edgar", edgar(f))
        import data.fmp_client as real
        api = fake_fmp(ttm=[{"date": "2026-09-26", "revenue": 500.0}])
        for name in ("income_statement_ttm", "income_statement", "shares_float", "ratios_ttm",
                     "is_endpoint_out_of_plan"):
            monkeypatch.setattr(real, name, getattr(api, name))
        monkeypatch.setattr(real, "FMPUnavailable", FMPUnavailable)
        monkeypatch.setattr(fc, "datetime", SimpleNamespace(now=lambda tz=None: SimpleNamespace(
            date=lambda: TODAY)))
        code = fc.main(["--symbols", "AAPL", "--json"])
        out = json.loads(capsys.readouterr().out)
        assert code == 1  # 427 vs 500 disagrees
        assert out[0]["metrics"]["revenue_ttm"]["status"] == "disagree"
        assert out[0]["counts"]["disagree"] == 1

    def test_bad_arguments_exit_2(self):
        with pytest.raises(SystemExit) as e:
            fc.main(["--symbols", "AAPL", "--as-of", "nope"])
        assert e.value.code == 2


class TestNoNoneReasons:
    def test_unusable_ttm_payload_never_renders_none(self):
        # A non-empty payload with no usable row: the client gave no reason.
        api = fake_fmp(ttm=["garbage"], quarterly=["garbage"])
        r = run(facts(), api)
        reason = r.metrics["revenue_ttm"].fmp.unavailable_reason
        assert reason and "None" not in reason
        text = fc.render_text([r])
        assert "None" not in text

    def test_side_without_reason_gets_a_named_one(self):
        assert fc._side((None, None), "fmp").unavailable_reason == "fmp_no_data"
        assert fc._side((None, None), "sec_edgar").unavailable_reason == "edgar_unavailable"
        assert fc._join_reasons(None, None) == "fmp_no_data"
        assert fc._join_reasons(None, "fmp_ttm_incomplete") == "fmp_ttm_incomplete"


# ---------------------------------------------------------------------------
# 52/53-week filers (16/17-week quarters), share classes, TTM fallback,
# US/Eastern "today", exit code for "nothing compared" (2026-11-17)
# ---------------------------------------------------------------------------

# Kroger-style: Q1 = 16 weeks (~111 days), Q2-Q4 = 12 weeks; Q4 only in the FY total.
KROGER_ROWS = [
    dur("2024-02-04", "2024-05-25", 45.0, "2024-06-20"),           # Q1 FY24, 16 weeks
    dur("2024-05-26", "2024-08-17", 34.0, "2024-09-12"),
    dur("2024-08-18", "2024-11-09", 33.0, "2024-12-05"),
    dur("2024-02-04", "2025-02-01", 147.0, "2025-04-01", "10-K"),  # FY → Q4 = 35
    dur("2025-02-02", "2025-05-24", 45.5, "2025-06-20"),           # Q1 FY25, 16 weeks
    dur("2025-05-25", "2025-08-16", 34.5, "2025-09-12"),
    dur("2025-08-17", "2025-11-08", 33.5, "2025-12-05"),
]

# Costco-style: 12/12/12/16-week quarters, FY ends ~Aug 31; Q4 only in the FY total.
COSTCO_ROWS = [
    dur("2024-09-02", "2024-11-24", 62.0, "2024-12-18"),
    dur("2024-11-25", "2025-02-16", 63.0, "2025-03-12"),
    dur("2025-02-17", "2025-05-11", 62.0, "2025-06-04"),
    dur("2024-09-02", "2025-08-31", 275.0, "2025-10-08", "10-K"),  # Q4 (16 weeks) = 88
]
COSTCO_FMP_QUARTERS = [{"date": d, "revenue": v} for d, v in
                       (("2025-08-31", 88.0), ("2025-05-11", 62.0), ("2025-02-16", 63.0), ("2024-11-24", 62.0))]


class TestFiftyTwoFiftyThreeWeekFilers:
    def test_kroger_16_week_q1_forms_a_ttm_chain(self):
        v, why = fc.edgar_ttm(facts(revenue=KROGER_ROWS), "Revenues", date(2025, 12, 10))
        assert why is None
        assert v.value == pytest.approx(45.5 + 34.5 + 33.5 + 35.0)
        assert v.period_end == "2025-11-08" and "derived" in v.note

    def test_costco_16_week_q4_derived_and_fmp_quarterly_sum(self):
        f = facts(revenue=COSTCO_ROWS)
        v, why = fc.edgar_ttm(f, "Revenues", date(2025, 11, 16))
        assert why is None and v.value == pytest.approx(275.0) and v.period_end == "2025-08-31"
        api = fake_fmp(quarterly=COSTCO_FMP_QUARTERS, out_of_plan={"income-statement-ttm"})
        r = fc.crosscheck_symbol("COST", edgar_fetch=edgar(f), fmp_api=api, today=date(2025, 11, 16))
        c = r.metrics["revenue_ttm"]
        assert c.fmp.value == pytest.approx(275.0) and c.status == "agree"

    def test_edgar_chain_longer_than_a_fiscal_year_is_incomplete(self):
        # Four consecutive ~120-day "quarters" = ~484 days: not one fiscal year.
        rows = [dur("2024-01-01", "2024-04-30", 1.0, "2024-05-30"),
                dur("2024-05-01", "2024-08-28", 1.0, "2024-09-30"),
                dur("2024-08-29", "2024-12-26", 1.0, "2025-01-30"),
                dur("2024-12-27", "2025-04-25", 1.0, "2025-05-30")]
        v, why = fc.edgar_ttm(facts(revenue=rows), "Revenues", date(2025, 6, 30))
        assert v is None and why == "edgar_ttm_incomplete"

    def test_fmp_quarters_spanning_more_than_a_year_are_not_summed(self):
        # Each gap is a valid (<=126-day) quarter, but 3 x 120 days + a 4th
        # quarter cannot be one fiscal year.
        q = [{"date": d, "revenue": 1.0} for d in ("2026-09-26", "2026-05-29", "2026-01-29", "2025-10-01")]
        api = fake_fmp(quarterly=q, out_of_plan={"income-statement-ttm"})
        assert run(facts(), api).metrics["revenue_ttm"].fmp.unavailable_reason.endswith("fmp_ttm_incomplete")

    def test_missing_quarter_still_rejected_with_wider_bound(self):
        rows = [r for r in KROGER_ROWS if r["end"] != "2025-05-24"]
        v, why = fc.edgar_ttm(facts(revenue=rows), "Revenues", date(2025, 12, 10))
        assert v is None and why == "edgar_ttm_incomplete"


class TestShareClasses:
    def test_two_classes_with_equal_counts_are_both_summed(self):
        f = facts(shares=[inst("2026-10-17", 50e6, "2026-10-31", "k"),
                          {**inst("2026-10-17", 50e6, "2026-10-31", "k"), "frame": "CY2026Q3I"}])
        v, _ = fc.edgar_shares(f, TODAY)
        assert v.value == pytest.approx(100e6) and "2 share classes" in v.note

    def test_equal_count_classes_without_any_frame_are_both_summed(self):
        # SEC usually gives neither class a frame: Class A = Class B = 50M must be 100M, not 50M.
        cls = {"form": "10-Q", "fy": 2026, "fp": "Q3"}
        f = facts(shares=[{**inst("2026-10-17", 50e6, "2026-10-31", "k"), **cls},
                          {**inst("2026-10-17", 50e6, "2026-10-31", "k"), **cls}])
        v, _ = fc.edgar_shares(f, TODAY)
        assert v.value == pytest.approx(100e6)
        assert "2 share classes" in v.note and "2 records with identical values" in v.note

    def test_identical_records_in_one_filing_summed_as_classes_and_noted(self):
        # companyfacts has no class dimension: a byte-identical repeat is indistinguishable from
        # a second class with the same count, so it is summed and the ambiguity disclosed.
        row = {**inst("2026-10-17", 50e6, "2026-10-31", "k"), "form": "10-Q", "fy": 2026, "fp": "Q3"}
        v, _ = fc.edgar_shares(facts(shares=[row, dict(row)]), TODAY)
        assert v.value == pytest.approx(100e6)
        assert "identical values in one filing" in v.note and "no class dimension" in v.note

    def test_distinct_class_counts_carry_no_ambiguity_note(self):
        f = facts(shares=[inst("2026-10-17", 60.0, "2026-10-31", "k"), inst("2026-10-17", 40.0, "2026-10-31", "k")])
        v, _ = fc.edgar_shares(f, TODAY)
        assert v.value == pytest.approx(100.0) and "identical values" not in v.note

    def test_same_day_amendment_counts_one_filing(self):
        f = facts(shares=[inst("2026-10-17", 60.0, "2026-10-31", "k1"), inst("2026-10-17", 40.0, "2026-10-31", "k1"),
                          inst("2026-10-17", 60.0, "2026-10-31", "k2"), inst("2026-10-17", 40.0, "2026-10-31", "k2")])
        v, _ = fc.edgar_shares(f, TODAY)
        assert v.value == pytest.approx(100.0) and "2 filings" in v.note


QUARTERS_427 = [{"date": d, "revenue": v} for d, v in
                (("2026-09-26", 114.0), ("2026-06-27", 94.0), ("2026-03-28", 95.0), ("2025-12-27", 124.0))]


class TestTTMFallback:
    def test_undated_ttm_row_falls_back_to_quarterly_sum(self):
        api = fake_fmp(ttm=[{"revenue": 999.0}], quarterly=QUARTERS_427)
        c = run(facts(), api).metrics["revenue_ttm"]
        assert c.status == "agree" and c.fmp.value == 427.0
        assert "no date" in c.fmp.note

    def test_lagging_ttm_row_falls_back_to_quarterly_sum(self):
        api = fake_fmp(ttm=[{"date": "2026-06-27", "revenue": 999.0}], quarterly=QUARTERS_427)
        c = run(facts(), api).metrics["revenue_ttm"]
        assert c.status == "agree" and c.fmp.value == 427.0 and c.fmp.period_end == "2026-09-26"

    def test_undated_ttm_without_quarterlies_stays_not_comparable(self):
        api = fake_fmp(ttm=[{"revenue": 427.0}], out_of_plan={"income-statement"})
        c = run(facts(), api).metrics["revenue_ttm"]
        assert c.status == "not_comparable" and c.reason == "fmp_period_end_not_reported"
        assert c.fmp.value == 427.0 and "quarterly fallback unavailable" in c.fmp.note

    def test_matching_ttm_row_does_not_call_quarterlies(self):
        calls = []
        api = fake_fmp(ttm=[{"date": "2026-09-26", "revenue": 427.0, "netIncome": 1.0}])
        api.income_statement = lambda *a: calls.append(a) or []
        assert run(facts(), api).metrics["revenue_ttm"].status == "agree"
        assert calls == []


class TestEasternToday:
    def _fake_now(self, monkeypatch, utc_instant):
        from datetime import datetime as real_dt

        class FakeDT(real_dt):
            @classmethod
            def now(cls, tz=None):
                return utc_instant.astimezone(tz) if tz else utc_instant

        monkeypatch.setattr(fc, "datetime", FakeDT)

    def test_evening_et_is_still_the_operators_today(self, monkeypatch):
        from datetime import datetime as real_dt, timezone as tz
        # 2026-11-17 01:30 UTC = 2026-11-16 20:30 ET.
        self._fake_now(monkeypatch, real_dt(2026, 11, 17, 1, 30, tzinfo=tz.utc))
        assert fc._today_us_eastern() == date(2026, 11, 16)
        api = fake_fmp(ttm=[{"date": "2026-09-26", "revenue": 427.0}])
        r = fc.crosscheck_symbol("AAPL", edgar_fetch=edgar(facts()), fmp_api=api, as_of=date(2026, 11, 16))
        assert r.metrics["revenue_ttm"].status == "agree"


class TestNothingComparedExitCode:
    def _patch(self, monkeypatch, edgar_fetch, api):
        import data.fmp_client as real
        monkeypatch.setattr(fc, "_default_edgar", edgar_fetch)
        for name in ("income_statement_ttm", "income_statement", "shares_float", "ratios_ttm",
                     "is_endpoint_out_of_plan"):
            monkeypatch.setattr(real, name, getattr(api, name))
        monkeypatch.setattr(real, "FMPUnavailable", FMPUnavailable)
        monkeypatch.setattr(fc, "_today_us_eastern", lambda: TODAY)

    def test_every_symbol_unmapped_exits_3(self, monkeypatch, capsys):
        self._patch(monkeypatch, lambda s: (None, None, "ticker_not_mapped_to_cik"), fake_fmp())
        assert fc.main(["--symbols", "ZZZZ,YYYY"]) == 3
        assert "no metric could be compared" in capsys.readouterr().err

    def test_agreement_exits_0(self, monkeypatch, capsys):
        self._patch(monkeypatch, edgar(facts()), fake_fmp(ttm=[{"date": "2026-09-26", "revenue": 427.0}]))
        assert fc.main(["--symbols", "AAPL"]) == 0


def test_latest_annual_ignores_a_twelve_month_point_from_a_10q():
    """A 10-Q never reports a fiscal year; its twelve-month point (PSEC's
    mis-dated 2025-09-01..2026-08-31) must not replace the 10-K year."""
    from datetime import date as _date
    from data.fundamentals_crosscheck import edgar_latest_annual
    facts = {"facts": {"us-gaap": {"NetIncomeLoss": {"units": {"USD": [
        {"start": "2025-07-01", "end": "2026-06-30", "val": 153.0, "filed": "2026-08-20", "form": "10-K"},
        {"start": "2025-09-01", "end": "2026-08-31", "val": 131.0, "filed": "2026-11-04", "form": "10-Q"},
    ]}}}}}
    v = edgar_latest_annual(facts, "NetIncomeLoss", _date(2026, 11, 20))
    assert v is not None and v.period_end == "2026-06-30" and v.value == 153.0
