"""Tests for validation/paper_cost_calibration.py and its CLI
scripts/paper_cost_calibration.py.

The fixture is one synthetic NYSE trading day (Wed 2026-11-18) of 1-minute
bars whose close is a constant 100.00, so every reference is known. Fills are
then priced with PLANTED slippage per symbol, so each bucket's verdict is
known in advance:

* BIG (large cap, model 0.5 + 5 = 5.5 bps): real fills cost 20 bps -> the
  model is too cheap.
* MID (mid cap, model 1.5 + 5 = 6.5 bps): real fills cost 6.5 bps +/- 1 ->
  within noise.
* SML (small cap, model 4 + 5 = 9 bps): real fills cost 0 bps -> the model
  is too expensive.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from data.robinhood_orders import OrderFill
from execution.cost_model import TieredCostModel
from scripts import paper_cost_calibration as cli
from validation import paper_cost_calibration as pcc

ET = ZoneInfo("America/New_York")
DAY = (2026, 11, 18)
REF = 100.0
CAPS = {
    "BIG": pcc.MarketCapInfo(50e9, "file"),
    "MID": pcc.MarketCapInfo(5e9, "file"),
    "SML": pcc.MarketCapInfo(1e9, "file"),
}
DRAWS = 2000


def _et(h: int, m: int, s: int = 0) -> datetime:
    return datetime(*DAY, h, m, s, tzinfo=ET).astimezone(timezone.utc)


def _bars(start=(4, 0), end=(20, 0), close: float = REF) -> pd.DataFrame:
    """1-minute bars, naive ET timestamps labelled by bar start (FMP shape)."""
    idx = pd.date_range(
        datetime(*DAY, *start), datetime(*DAY, *end), freq="1min", inclusive="left"
    )
    return pd.DataFrame(
        {"Open": close, "High": close, "Low": close, "Close": close, "Volume": 100.0}, index=idx
    )


def _fill(symbol, side, cost_bps, ts, qty=10.0, oid=None, ref=REF):
    """A fill whose realized slippage vs ``ref`` is exactly ``cost_bps``."""
    sign = 1.0 if side == "buy" else -1.0
    price = ref * (1.0 + sign * cost_bps / 1e4)
    return OrderFill(
        symbol=symbol, side=side, quantity=qty, price=price, timestamp=ts,
        order_id=oid or f"{symbol}-{side}-{ts.isoformat()}-{cost_bps}",
    )


def _planted_fills():
    fills = []
    for i in range(15):
        t = _et(10, 0 + i, 30)  # 10:00:30 .. 10:14:30 ET, regular session
        noise = 1.0 if i % 2 else -1.0
        fills.append(_fill("BIG", "buy", 20.0 + noise, t, oid=f"big{i}"))
        fills.append(_fill("MID", "sell", 6.5 + noise, t, oid=f"mid{i}"))
        fills.append(_fill("SML", "buy", 0.0 + noise, t, oid=f"sml{i}"))
    return fills


def _report(fills, **kw):
    kw.setdefault("bars", {s: _bars() for s in ("BIG", "MID", "SML")})
    kw.setdefault("market_caps", CAPS)
    kw.setdefault("n_draws", DRAWS)
    return pcc.build_report(fills, **kw)


def _bucket(report, dimension, bucket):
    return next(b for b in report.buckets if b.dimension == dimension and b.bucket == bucket)


# --------------------------------------------------------------------------- #
# Reference resolution
# --------------------------------------------------------------------------- #

class TestReference:
    def test_last_completed_bar_close_is_the_reference(self):
        bars = _bars()
        bars.loc[datetime(*DAY, 10, 14), "Close"] = 101.0  # bar 10:14-10:15
        bars.loc[datetime(*DAY, 10, 15), "Close"] = 999.0  # bar containing the fill
        end = pcc._bars_to_utc_end(bars, interval_s=60, bars_tz="America/New_York", bar_label="start")
        ref, reason = pcc.resolve_reference(_et(10, 15, 30), bars_end_utc=end, quotes_utc=None)
        assert reason is None
        assert ref.kind == "last_trade_bar_close"
        assert ref.price == 101.0
        assert ref.age_s == pytest.approx(30.0)
        assert ref.ts == _et(10, 15)

    def test_no_peek_future_bars_never_change_the_reference(self):
        fill_ts = _et(11, 0, 10)
        base = _bars()
        mutated = base.copy()
        mutated.loc[mutated.index >= datetime(*DAY, 11, 0), "Close"] = 12345.0
        kw = dict(interval_s=60, bars_tz="America/New_York", bar_label="start")
        a, _ = pcc.resolve_reference(fill_ts, bars_end_utc=pcc._bars_to_utc_end(base, **kw), quotes_utc=None)
        b, _ = pcc.resolve_reference(fill_ts, bars_end_utc=pcc._bars_to_utc_end(mutated, **kw), quotes_utc=None)
        assert a == b

    def test_bar_label_end(self):
        bars = _bars()
        end = pcc._bars_to_utc_end(bars, interval_s=60, bars_tz="America/New_York", bar_label="end")
        ref, _ = pcc.resolve_reference(_et(10, 15, 30), bars_end_utc=end, quotes_utc=None)
        assert ref.ts == _et(10, 15)  # the 10:15-labelled bar ends at 10:15 itself

    def test_stale_bar_is_unmeasured(self):
        end = pcc._bars_to_utc_end(_bars(end=(10, 0)), interval_s=60,
                                   bars_tz="America/New_York", bar_label="start")
        ref, reason = pcc.resolve_reference(_et(11, 0), bars_end_utc=end, quotes_utc=None,
                                            max_reference_age_s=300)
        assert ref is None and "before the fill (max 300s)" in reason

    def test_quote_mid_preferred_over_bars(self):
        quotes = pd.DataFrame({"bid": [99.9], "ask": [100.1]},
                              index=pd.DatetimeIndex([pd.Timestamp(_et(10, 15, 20))]))
        end = pcc._bars_to_utc_end(_bars(close=50.0), interval_s=60,
                                   bars_tz="America/New_York", bar_label="start")
        ref, _ = pcc.resolve_reference(_et(10, 15, 30), bars_end_utc=end, quotes_utc=quotes)
        assert ref.kind == "mid" and ref.price == pytest.approx(100.0)
        assert ref.half_spread_bps == pytest.approx(10.0)

    def test_quote_after_fill_is_ignored(self):
        quotes = pd.DataFrame({"bid": [99.9], "ask": [100.1]},
                              index=pd.DatetimeIndex([pd.Timestamp(_et(10, 16))]))
        end = pcc._bars_to_utc_end(_bars(), interval_s=60, bars_tz="America/New_York", bar_label="start")
        ref, _ = pcc.resolve_reference(_et(10, 15, 30), bars_end_utc=end, quotes_utc=quotes)
        assert ref.kind == "last_trade_bar_close"


# --------------------------------------------------------------------------- #
# Per-fill measurement
# --------------------------------------------------------------------------- #

class TestPerFill:
    def test_sign_convention_positive_is_cost(self):
        t = _et(10, 30, 30)
        rep = _report([
            _fill("BIG", "buy", 12.0, t, oid="b"),    # bought above ref: cost
            _fill("BIG", "sell", -7.0, t, oid="s"),   # sold ABOVE ref: a gain
        ])
        by = {f.order_id: f for f in rep.measured}
        assert by["b"].realized_bps == pytest.approx(12.0)
        assert by["s"].realized_bps == pytest.approx(-7.0)

    def test_model_figures_match_tiered_cost_model(self):
        fill = _fill("MID", "sell", 3.0, _et(13, 0, 30), qty=40)
        f = _report([fill]).measured[0]
        costs = TieredCostModel().calculate_cost("sell", 40, REF, "market", 5e9)
        notional = 40 * REF
        assert f.tier == "mid_cap"
        assert f.model_spread_bps == pytest.approx(costs["spread"] / notional * 1e4)
        assert f.model_slippage_bps == pytest.approx(5.0)
        assert f.model_fees_bps == pytest.approx((costs["sec_fee"] + costs["taf"]) / notional * 1e4)
        assert f.model_total_bps == pytest.approx(costs["total_bps"])
        assert f.model_implicit_bps == pytest.approx(1.5 + 5.0)
        assert f.gap_bps == pytest.approx(3.0 - 6.5)

    def test_limit_order_type_has_no_slippage(self):
        f = _report([_fill("BIG", "buy", 1.0, _et(10, 0, 30))], order_type="limit").measured[0]
        assert f.model_slippage_bps == 0.0
        assert f.model_implicit_bps == pytest.approx(0.5)

    def test_unknown_cap_uses_paper_fallback_tier(self):
        f = _report([_fill("ZZZ", "buy", 1.0, _et(10, 0, 30))],
                    bars={"ZZZ": _bars()}, market_caps={}).measured[0]
        assert f.tier == TieredCostModel.UNKNOWN_MARKET_CAP_TIER
        assert f.market_cap_source == "unknown"

    def test_extended_without_quote_has_no_model_figure(self):
        f = _report([_fill("BIG", "buy", 15.0, _et(17, 0, 30))]).measured[0]
        assert f.session == "extended"
        assert f.model_spread_bps == 0.0 and f.model_slippage_bps == 0.0  # spread_paid
        assert f.model_implicit_bps is None and f.gap_bps is None
        assert "not archived" in f.model_note

    def test_extended_with_quote_compares_to_half_spread(self):
        q = pd.DataFrame({"bid": [99.8], "ask": [100.2]},
                         index=pd.DatetimeIndex([pd.Timestamp(_et(17, 0, 20))]))
        f = _report([_fill("BIG", "buy", 25.0, _et(17, 0, 30))], quotes={"BIG": q}).measured[0]
        assert f.reference.kind == "mid"
        assert f.model_implicit_bps == pytest.approx(20.0)
        assert f.gap_bps == pytest.approx(5.0)

    def test_overnight_session_is_other(self):
        bars = {"BIG": _bars(start=(20, 0), end=(23, 0))}
        f = _report([_fill("BIG", "buy", 3.0, _et(21, 0, 30))], bars=bars).measured[0]
        assert f.session == "other" and f.model_implicit_bps is None


class TestUnmeasured:
    def test_every_unmeasured_case_is_listed_and_excluded(self):
        fills = [
            _fill("BIG", "buy", 5.0, _et(10, 0, 30), oid="ok"),
            _fill("NOBARS", "buy", 5.0, _et(10, 0, 30), oid="nobars"),
            _fill("BIG", "buy", 5.0, _et(3, 0), oid="before-first-bar"),
            _fill("STALE", "buy", 5.0, _et(15, 0), oid="stale"),
            _fill("BIG", "buy", 1000.0, _et(10, 5, 30), oid="implausible"),
        ]
        rep = _report(fills, bars={"BIG": _bars(), "STALE": _bars(end=(10, 0))})
        assert [f.order_id for f in rep.measured] == ["ok"]
        reasons = {u.order_id: u.reason for u in rep.unmeasured}
        assert "no intraday bars" in reasons["nobars"]
        assert "no intraday bar ended at or before" in reasons["before-first-bar"]
        assert "before the fill (max 300s)" in reasons["stale"]
        assert "data problem" in reasons["implausible"]
        assert _bucket(rep, "all", "all fills").n == 1

    def test_all_unmeasured_still_renders(self):
        rep = _report([_fill("NOBARS", "buy", 5.0, _et(10, 0, 30))], bars={})
        md = pcc.render_markdown(rep)
        assert rep.measured == [] and len(rep.unmeasured) == 1
        assert "NOBARS" in md and "no intraday bars" in md
        assert "| all | all fills | 0 |" in md

    def test_bad_fill_is_dead_lettered_not_raised(self):
        bad = OrderFill(symbol="BIG", side="short", quantity=1, price=100,
                        timestamp=_et(10, 0, 30), order_id="bad")
        rep = _report([bad, _fill("BIG", "buy", 1.0, _et(10, 0, 30), oid="ok")])
        assert [u.order_id for u in rep.unmeasured] == ["bad"]
        assert len(rep.measured) == 1


# --------------------------------------------------------------------------- #
# Aggregation and verdicts
# --------------------------------------------------------------------------- #

class TestAggregation:
    def test_planted_verdicts_by_tier(self):
        rep = _report(_planted_fills())
        assert _bucket(rep, "tier", "large_cap").verdict == pcc.VERDICT_TOO_CHEAP
        assert _bucket(rep, "tier", "mid_cap").verdict == pcc.VERDICT_NOISE
        assert _bucket(rep, "tier", "small_cap").verdict == pcc.VERDICT_TOO_EXPENSIVE

    def test_bucket_statistics(self):
        b = _bucket(_report(_planted_fills()), "tier", "large_cap")
        realized = np.array([20.0 + (1.0 if i % 2 else -1.0) for i in range(15)])
        assert b.n == 15 and b.n_compared == 15
        assert b.realized_median == pytest.approx(np.median(realized))
        assert b.realized_q25 == pytest.approx(np.percentile(realized, 25))
        assert b.realized_q75 == pytest.approx(np.percentile(realized, 75))
        assert b.realized_mean == pytest.approx(realized.mean())
        assert b.realized_ci[0] < b.realized_mean < b.realized_ci[1]
        assert b.model_median == pytest.approx(5.5)
        assert b.gap_mean == pytest.approx(realized.mean() - 5.5)

    def test_every_dimension_is_present(self):
        rep = _report(_planted_fills())
        dims = {b.dimension for b in rep.buckets}
        assert dims == {"all", "tier", "side", "session", "order size"}
        # 10 sh x ~$100 straddles the $1k edge; the size buckets partition the fills.
        sizes = [b for b in rep.buckets if b.dimension == "order size"]
        assert sum(b.n for b in sizes) == 45
        assert all(f.size_bucket == pcc.size_bucket(f.notional) for f in rep.measured)
        assert _bucket(rep, "session", "regular").n == 45

    def test_small_bucket_is_too_few_fills(self):
        rep = _report(_planted_fills()[:9])  # 3 per symbol
        b = _bucket(rep, "tier", "large_cap")
        assert b.verdict == pcc.VERDICT_TOO_FEW and b.n_compared == 3
        assert "too few fills (n=3)" in pcc.render_markdown(rep)

    def test_bucket_without_model_figure(self):
        fills = [_fill("BIG", "buy", 5.0, _et(17, i, 30), oid=f"x{i}") for i in range(12)]
        b = _bucket(_report(fills), "session", "extended")
        assert b.n == 12 and b.n_compared == 0 and b.verdict == pcc.VERDICT_NO_MODEL

    def test_bootstrap_is_seeded_and_honest(self):
        x = [1.0, 2.0, 3.0, 4.0]
        assert pcc.bootstrap_mean_ci(x, n_draws=500, seed=7) == pcc.bootstrap_mean_ci(x, n_draws=500, seed=7)
        assert pcc.bootstrap_mean_ci([1.0]) is None
        assert pcc.bootstrap_mean_ci([]) is None

    def test_size_bucket_edges(self):
        assert pcc.size_bucket(999.99) == "<$1k"
        assert pcc.size_bucket(1_000) == "$1k-$10k"
        assert pcc.size_bucket(10_000) == "$10k-$100k"
        assert pcc.size_bucket(250_000) == ">=$100k"

    def test_session_classifier(self):
        assert pcc.classify_session(_et(10, 0)) == "regular"
        assert pcc.classify_session(_et(5, 0)) == "extended"
        assert pcc.classify_session(_et(18, 0)) == "extended"
        assert pcc.classify_session(_et(22, 0)) == "other"
        thanksgiving = datetime(2026, 11, 26, 11, 0, tzinfo=ET)
        assert pcc.classify_session(thanksgiving) == "other"


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def _write_fixture(tmp_path: Path, fills) -> dict:
    fills_json = tmp_path / "fills.json"
    fills_json.write_text(json.dumps([f.to_dict() for f in fills]), encoding="utf-8")
    bars_dir = tmp_path / "bars"
    bars_dir.mkdir()
    for sym in ("BIG", "MID", "SML"):
        df = _bars()
        out = pd.DataFrame({
            "date": df.index.strftime("%Y-%m-%d %H:%M:%S"),
            "open": df["Open"], "high": df["High"], "low": df["Low"],
            "close": df["Close"], "volume": df["Volume"],
        })
        out.to_csv(bars_dir / f"{sym}.csv", index=False)
    caps = tmp_path / "caps.csv"
    caps.write_text("symbol,market_cap\nBIG,50000000000\nMID,5000000000\nSML,1000000000\n", encoding="utf-8")
    return {"fills": fills_json, "bars": bars_dir, "caps": caps}


class TestCli:
    def test_help(self, capsys):
        with pytest.raises(SystemExit) as exc:
            cli.main(["--help"])
        assert exc.value.code == 0
        assert "Read-only" in capsys.readouterr().out

    def test_requires_a_reference_source(self, capsys):
        with pytest.raises(SystemExit):
            cli.main(["--fills-json", "x.json"])
        assert "no reference source" in capsys.readouterr().err

    def test_offline_fixture_to_file(self, tmp_path):
        fx = _write_fixture(tmp_path, _planted_fills()
                            + [_fill("NOBARS", "buy", 5.0, _et(10, 0, 30), oid="nob")])
        out = tmp_path / "report" / "calibration.md"
        rc = cli.main(["--fills-json", str(fx["fills"]), "--bars-dir", str(fx["bars"]),
                       "--market-caps", str(fx["caps"]), "--draws", str(DRAWS), "--out", str(out)])
        assert rc == 0
        md = out.read_text(encoding="utf-8")
        assert "| tier | large_cap | 15 |" in md and pcc.VERDICT_TOO_CHEAP in md
        assert pcc.VERDICT_TOO_EXPENSIVE in md and pcc.VERDICT_NOISE in md
        assert "## Unmeasured fills (excluded)" in md and "NOBARS" in md
        assert "last_trade_bar_close x45" in md

    def test_stdout_and_symbol_filter(self, tmp_path, capsys):
        fx = _write_fixture(tmp_path, _planted_fills())
        rc = cli.main(["--fills-json", str(fx["fills"]), "--bars-dir", str(fx["bars"]),
                       "--symbol", "big", "--draws", "200"])
        assert rc == 0
        md = capsys.readouterr().out
        assert "| all | all fills | 15 |" in md
        assert "MID" not in md.split("## Measured fills")[1]
        assert "every cap unknown" in md

    def test_bad_input_file_exits_2(self, tmp_path, capsys):
        bad = tmp_path / "bad.json"
        bad.write_text("{}", encoding="utf-8")
        assert cli.main(["--fills-json", str(bad), "--bars-dir", str(tmp_path)]) == 2
        assert "expected a JSON list" in capsys.readouterr().err

    def test_reads_store_read_only_and_never_writes(self, tmp_path, monkeypatch, capsys):
        from data.broker_fills_store import BrokerFillsStore

        db = tmp_path / "fills.db"
        url = f"sqlite:///{db}"
        BrokerFillsStore(url).record_fills(_planted_fills())  # the test's own DB
        before = hashlib.sha256(db.read_bytes()).hexdigest()

        opened = []
        real_init = BrokerFillsStore.__init__

        def spy_init(self, db_url=None, *, readonly=False):
            opened.append(readonly)
            real_init(self, db_url, readonly=readonly)

        def no_writes(*_a, **_k):
            raise AssertionError("the calibration report must never write the store")

        monkeypatch.setattr(BrokerFillsStore, "__init__", spy_init)
        monkeypatch.setattr(BrokerFillsStore, "record_fills", no_writes)
        monkeypatch.setattr(BrokerFillsStore, "record_instrument_symbols", no_writes)

        fx = _write_fixture(tmp_path, [])
        rc = cli.main(["--db-url", url, "--bars-dir", str(fx["bars"]),
                       "--market-caps", str(fx["caps"]), "--draws", "200"])
        assert rc == 0
        assert opened == [True]
        assert hashlib.sha256(db.read_bytes()).hexdigest() == before
        assert "| all | all fills | 45 |" in capsys.readouterr().out

    def test_json_out_writes_strict_json_of_the_report(self, tmp_path, capsys):
        fx = _write_fixture(tmp_path, _planted_fills()
                            + [_fill("NOBARS", "buy", 5.0, _et(10, 0, 30), oid="nob")])
        jout = tmp_path / "diagnostics" / "paper_cost_calibration.json"
        rc = cli.main(["--fills-json", str(fx["fills"]), "--bars-dir", str(fx["bars"]),
                       "--market-caps", str(fx["caps"]), "--draws", "200", "--json-out", str(jout)])
        assert rc == 0
        out = capsys.readouterr()
        assert "| all | all fills | 45 |" in out.out  # the markdown still goes to stdout

        def _reject(c):
            raise ValueError(f"non-strict JSON constant {c}")

        data = json.loads(jout.read_text(encoding="utf-8"), parse_constant=_reject)
        assert data["n_measured"] == 45 and data["n_unmeasured"] == 1
        assert datetime.fromisoformat(data["generated_at"]).tzinfo is not None
        allb = next(b for b in data["buckets"] if b["dimension"] == "all")
        assert allb["bucket"] == "all fills" and allb["n"] == 45 and isinstance(allb["verdict"], str)
        assert isinstance(allb["realized_ci"], list) and len(allb["realized_ci"]) == 2
        big = next(b for b in data["buckets"] if b["dimension"] == "tier" and b["bucket"] == "large_cap")
        assert big["verdict"] == pcc.VERDICT_TOO_CHEAP
        m0 = data["measured"][0]
        assert {"order_id", "realized_bps", "model_total_bps", "gap_bps", "reference"} <= set(m0)
        assert datetime.fromisoformat(m0["filled_at"]).tzinfo is not None
        assert data["unmeasured"][0]["symbol"] == "NOBARS" and data["unmeasured"][0]["reason"]
        assert data["params"]["interval_label"] == "1min"
        assert not (jout.parent / (jout.name + ".tmp")).exists()

    def test_json_out_unwritable_exits_2(self, tmp_path, capsys):
        fx = _write_fixture(tmp_path, _planted_fills())
        blocker = tmp_path / "file"
        blocker.write_text("x", encoding="utf-8")
        rc = cli.main(["--fills-json", str(fx["fills"]), "--bars-dir", str(fx["bars"]), "--draws", "200",
                       "--json-out", str(blocker / "sub" / "out.json")])
        assert rc == 2 and "could not write --json-out" in capsys.readouterr().err

    def test_report_to_dict_nan_is_null(self):
        b = pcc.BucketStats(dimension="all", bucket="all fills", n=1, realized_median=float("nan"),
                            realized_q25=None, realized_q75=None, realized_mean=np.float64("nan"),
                            realized_ci=(1.0, float("inf")), model_median=None, n_compared=0,
                            gap_mean=None, gap_ci=None, verdict=pcc.VERDICT_TOO_FEW)
        d = pcc.report_to_dict(pcc.CalibrationReport(measured=[], unmeasured=[], buckets=[b], params={"k": 1}),
                               generated_at=datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc))
        json.dumps(d, allow_nan=False)
        assert d["generated_at"] == "2026-11-26T12:00:00+00:00"
        assert d["buckets"][0]["realized_median"] is None and d["buckets"][0]["realized_mean"] is None
        assert d["buckets"][0]["realized_ci"] == [1.0, None]
        assert (d["n_measured"], d["n_unmeasured"], d["params"]) == (0, 0, {"k": 1})

    def test_cli_imports_no_writer(self):
        """The CLI and core module never reference a store write method."""
        for path in ("scripts/paper_cost_calibration.py", "validation/paper_cost_calibration.py"):
            src = Path(path).read_text(encoding="utf-8")
            for forbidden in ("record_fills(", "record_instrument_symbols(", "apply_fill(",
                              "transactions_store", "paper_account_store"):
                assert forbidden not in src, (path, forbidden)


# --------------------------------------------------------------------------- #
# FMP fetch: extended-hours bars for extended-hours fills
# --------------------------------------------------------------------------- #

def _fmp_rows(df: pd.DataFrame) -> list:
    """An FMP ``/historical-chart`` payload (newest first) for ``df``."""
    return [
        {"date": ts.strftime("%Y-%m-%d %H:%M:%S"), "open": r.Open, "high": r.High,
         "low": r.Low, "close": r.Close, "volume": r.Volume}
        for ts, r in df.iloc[::-1].iterrows()
    ]


class _FakeFmpIntraday:
    """FMP double: regular-hours bars unless ``extended`` is passed, as live."""

    def __init__(self, extended_available: bool = True):
        self.calls: list = []
        self.extended_available = extended_available

    def __call__(self, symbol, interval, from_date=None, to_date=None, **kwargs):
        self.calls.append({"symbol": symbol, "interval": interval, **kwargs})
        if kwargs.get("extended") and self.extended_available:
            return _fmp_rows(_bars())
        return _fmp_rows(_bars(start=(9, 30), end=(16, 0)))


class TestFetchExtendedHours:
    def test_extended_fill_is_measured_and_request_carries_extended(self, monkeypatch):
        from data import fmp_client

        fake = _FakeFmpIntraday()
        monkeypatch.setattr(fmp_client, "intraday", fake)
        fill = _fill("BIG", "buy", 12.0, _et(8, 0, 30), oid="pre1")  # pre-market
        bars = cli.fetch_bars_fmp([fill], "1min")
        assert fake.calls and fake.calls[0]["extended"] is True
        rep = pcc.build_report([fill], bars=bars, market_caps=CAPS, n_draws=200)
        assert len(rep.measured) == 1 and not rep.unmeasured
        m = rep.measured[0]
        assert m.session == "extended"
        assert m.realized_bps == pytest.approx(12.0)

    def test_extended_fill_with_no_extended_bars_stays_unmeasured(self, monkeypatch):
        from data import fmp_client

        monkeypatch.setattr(fmp_client, "intraday", _FakeFmpIntraday(extended_available=False))
        fill = _fill("BIG", "buy", 12.0, _et(8, 0, 30), oid="pre2")
        bars = cli.fetch_bars_fmp([fill], "1min")
        rep = pcc.build_report([fill], bars=bars, market_caps=CAPS, n_draws=200)
        assert not rep.measured and len(rep.unmeasured) == 1
        assert "no intraday bar ended at or before the fill" in rep.unmeasured[0].reason

    def test_regular_only_day_is_requested_and_priced_exactly_as_before(self, monkeypatch):
        from data import fmp_client

        fake = _FakeFmpIntraday()
        monkeypatch.setattr(fmp_client, "intraday", fake)
        fills = _planted_fills()
        fetched = cli.fetch_bars_fmp(fills, "1min")
        assert fake.calls and all("extended" not in c for c in fake.calls)
        local = {s: _bars(start=(9, 30), end=(16, 0)) for s in ("BIG", "MID", "SML")}
        a = pcc.build_report(fills, bars=fetched, market_caps=CAPS, n_draws=200)
        b = pcc.build_report(fills, bars=local, market_caps=CAPS, n_draws=200)
        key = lambda r: [(m.order_id, m.reference.price, m.realized_bps) for m in r.measured]  # noqa: E731
        assert key(a) == key(b) and len(a.measured) == 45

    def test_mixed_day_requests_extended_and_regular_fill_unchanged(self, monkeypatch):
        from data import fmp_client

        fake = _FakeFmpIntraday()
        monkeypatch.setattr(fmp_client, "intraday", fake)
        reg = _fill("BIG", "buy", 5.0, _et(10, 0, 30), oid="reg")
        pre = _fill("BIG", "sell", 7.0, _et(7, 30, 30), oid="pre")
        bars = cli.fetch_bars_fmp([reg, pre], "1min")
        assert len(fake.calls) == 1 and fake.calls[0]["extended"] is True
        rep = pcc.build_report([reg, pre], bars=bars, market_caps=CAPS, n_draws=200)
        by = {m.order_id: m for m in rep.measured}
        assert set(by) == {"reg", "pre"}
        assert by["reg"].reference.price == REF and by["reg"].realized_bps == pytest.approx(5.0)
