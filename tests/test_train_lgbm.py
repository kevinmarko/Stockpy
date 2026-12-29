"""
Tests for scripts/train_lgbm.py and ml/registry_io.py
=====================================================
Fully offline: uses a small synthetic/injected data engine (no network) and a
temp registry + model path so nothing touches the tracked ml/registry.yaml or
writes into the real ml/models/ directory.

Coverage
--------
- Happy path: training on a small synthetic panel produces a persisted model
  file AND a registry row with real (non-null) metrics.
- Gate exactness: the persisted `deployable` flag matches the
  (cpcv_dsr > 0.95 AND pbo < 0.5) gate exactly.
- registry_io.compute_deployable truth table (including None-metric honesty).
- Empty panel: no crash, no artifact written, metrics null, deployable=false.
- Runtime load: a freshly-trained model is picked up by
  LGBMCrossSectionalRanker.load_latest() and yields non-neutral scores.
"""

from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml

from scripts import train_lgbm
from ml import registry_io

_REPO_ROOT = Path(__file__).resolve().parent.parent
_TICKERS = ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF"]

# xdist_group pins every test in this module to the same worker under
# `--dist loadgroup` (CI/Makefile) -- without it, the default `--dist load`
# distribution can split these tests across workers, silently rebuilding the
# module-scoped `trained_model_fixture`/`tmp_registry_module` fixtures per
# worker and eating the whole consolidation win below.
pytestmark = pytest.mark.xdist_group("train_lgbm")


# ──────────────────────────────────────────────────────────────────────────────
# Fixtures
# ──────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def tmp_registry(tmp_path) -> Path:
    """A writable copy of the real registry.yaml in a temp dir."""
    src = _REPO_ROOT / "ml" / "registry.yaml"
    dst = tmp_path / "registry.yaml"
    shutil.copyfile(src, dst)
    return dst


@pytest.fixture
def skip_cpcv(monkeypatch):
    """Replace the CPCV fold loop with its honest "no paths" result.

    For tests that only check where run_training() saves the model and
    writes the registry. CPCV is ~15s per call and irrelevant to those
    checks; real CPCV output is still covered by ``trained_model_fixture``.
    """
    monkeypatch.setattr(
        train_lgbm,
        "compute_cpcv_metrics",
        lambda panel: {"dsr": None, "pbo": None, "mean_oos_sharpe": None, "mean_oos_max_dd": None},
    )


class _DistinctEngine:
    """Offline engine: distinct random-walk price series per ticker."""

    def __init__(self, n_days: int = 400, seed: int = 3):
        self.n_days = n_days
        self.seed = seed

    def fetch_technical_raw(self, tickers):
        out = {}
        dates = pd.date_range(end=datetime.now(), periods=self.n_days, freq="B")
        for i, sym in enumerate(tickers):
            rng = np.random.RandomState(self.seed + i * 97)
            rets = rng.normal(rng.normal(0.0005, 0.0004), 0.012, self.n_days)
            closes = 100.0 * np.exp(np.cumsum(rets))
            out[sym] = pd.DataFrame(
                {
                    "Open": closes, "High": closes * 1.01,
                    "Low": closes * 0.99, "Close": closes,
                    "Volume": [1_000_000] * self.n_days,
                },
                index=dates,
            )
        return out


class _EmptyEngine:
    """Offline engine that returns no bars — exercises the empty-panel path."""

    def fetch_technical_raw(self, tickers):
        return {}


# ──────────────────────────────────────────────────────────────────────────────
# registry_io unit tests
# ──────────────────────────────────────────────────────────────────────────────


def test_compute_deployable_truth_table():
    assert registry_io.compute_deployable(0.99, 0.10) is True   # both pass
    assert registry_io.compute_deployable(0.90, 0.10) is False  # DSR fails
    assert registry_io.compute_deployable(0.99, 0.60) is False  # PBO fails
    assert registry_io.compute_deployable(0.951, 0.499) is True # just inside
    assert registry_io.compute_deployable(0.95, 0.49) is False  # DSR not strictly >
    assert registry_io.compute_deployable(0.99, 0.5) is False   # PBO not strictly <
    # Honesty: a None metric can never deploy.
    assert registry_io.compute_deployable(None, 0.10) is False
    assert registry_io.compute_deployable(0.99, None) is False
    assert registry_io.compute_deployable(None, None) is False


def test_update_model_metrics_writes_and_derives_gate(tmp_registry):
    entry = registry_io.update_model_metrics(
        "lgbm_ranker",
        trained_date="2026-07-05",
        cpcv_dsr=0.98,
        pbo=0.20,
        n_train=123,
        path=tmp_registry,
    )
    assert entry["deployable"] is True
    # Round-trip: re-load and confirm persisted.
    data = yaml.safe_load(tmp_registry.read_text())
    row = data["models"]["lgbm_ranker"]
    assert row["trained_date"] == "2026-07-05"
    assert row["cpcv_dsr"] == 0.98
    assert row["pbo"] == 0.20
    assert row["n_train"] == 123
    assert row["deployable"] is True
    # Other models untouched.
    assert data["models"]["meta_labeler_timeseries_momentum"]["deployable"] is False


def test_update_model_metrics_provenance_round_trip(tmp_registry):
    """Optional provenance survives the YAML round-trip, the banner header is
    preserved, and provenance never influences the deployable gate."""
    entry = registry_io.update_model_metrics(
        "lgbm_ranker",
        trained_date="2026-07-06",
        cpcv_dsr=0.10,   # deliberately failing → not deployable despite rich provenance
        pbo=0.10,
        n_train=260,
        path=tmp_registry,
        hyperparameters={"num_leaves": 31},
        train_window={"start": "2020-01-01", "end": "2026-01-01", "n_dates": 260},
        features=["a", "b"],
        artifact_file="lgbm_20260706.pkl",
    )
    # Provenance did NOT rescue a failing gate.
    assert entry["deployable"] is False

    # Re-load through the public API and confirm every field survived.
    data = registry_io.load_registry(tmp_registry)
    row = data["models"]["lgbm_ranker"]
    assert row["hyperparameters"] == {"num_leaves": 31}
    assert row["train_window"] == {"start": "2020-01-01", "end": "2026-01-01", "n_dates": 260}
    assert row["features"] == ["a", "b"]
    assert row["artifact_file"] == "lgbm_20260706.pkl"
    assert row["deployable"] is False

    # The banner header comment block is re-emitted verbatim on write.
    text = tmp_registry.read_text()
    assert text.startswith("# InvestYo ML Model Registry")
    assert "# artifact_file:" in text
    assert "# hyperparameters:" in text
    assert "# train_window:" in text
    assert "# features:" in text


def test_update_model_metrics_null_is_not_deployable(tmp_registry):
    entry = registry_io.update_model_metrics(
        "lgbm_ranker", trained_date=None, cpcv_dsr=None, pbo=None,
        n_train=None, path=tmp_registry,
    )
    assert entry["deployable"] is False
    data = yaml.safe_load(tmp_registry.read_text())
    assert data["models"]["lgbm_ranker"]["cpcv_dsr"] is None
    assert data["models"]["lgbm_ranker"]["deployable"] is False


def test_update_unknown_key_raises(tmp_registry):
    with pytest.raises(KeyError):
        registry_io.update_model_metrics("does_not_exist", path=tmp_registry)


def test_update_model_metrics_cpcv_oos_fields_round_trip(tmp_registry):
    """cpcv_mean_oos_sharpe / cpcv_mean_oos_max_dd persist verbatim into the
    written YAML — the new provenance fields this PR adds."""
    entry = registry_io.update_model_metrics(
        "lgbm_ranker",
        trained_date="2026-08-03",
        cpcv_dsr=0.98,
        pbo=0.20,
        n_train=123,
        path=tmp_registry,
        cpcv_mean_oos_sharpe=1.23,
        cpcv_mean_oos_max_dd=-0.08,
    )
    assert entry["cpcv_mean_oos_sharpe"] == pytest.approx(1.23)
    assert entry["cpcv_mean_oos_max_dd"] == pytest.approx(-0.08)

    data = yaml.safe_load(tmp_registry.read_text())
    row = data["models"]["lgbm_ranker"]
    assert row["cpcv_mean_oos_sharpe"] == pytest.approx(1.23)
    assert row["cpcv_mean_oos_max_dd"] == pytest.approx(-0.08)


def test_update_model_metrics_cpcv_oos_fields_default_none(tmp_registry):
    """Omitting the two new kwargs stores None (backward-compatible default)."""
    entry = registry_io.update_model_metrics(
        "lgbm_ranker",
        trained_date="2026-08-03",
        cpcv_dsr=0.98,
        pbo=0.20,
        n_train=123,
        path=tmp_registry,
    )
    assert entry["cpcv_mean_oos_sharpe"] is None
    assert entry["cpcv_mean_oos_max_dd"] is None


def test_update_model_metrics_cpcv_oos_fields_never_spoof_deployable(tmp_registry):
    """Anti-spoofing guard (mirrors the existing provenance round-trip test):
    a high cpcv_mean_oos_sharpe / a shallow cpcv_mean_oos_max_dd -- values
    that would look 'good' -- must NOT rescue a failing DSR/PBO gate. The
    deployable flag is derived from cpcv_dsr/pbo alone, exactly as before
    this PR."""
    entry = registry_io.update_model_metrics(
        "lgbm_ranker",
        trained_date="2026-08-03",
        cpcv_dsr=0.10,   # fails the >0.95 gate
        pbo=0.60,        # fails the <0.5 gate
        n_train=123,
        path=tmp_registry,
        cpcv_mean_oos_sharpe=5.0,     # deliberately "great looking"
        cpcv_mean_oos_max_dd=-0.001,  # deliberately "great looking"
    )
    assert entry["deployable"] is False
    assert entry["deployable"] == registry_io.compute_deployable(0.10, 0.60)

    # Conversely: a genuinely passing gate stays deployable regardless of what
    # the two new fields are set to (including deliberately "bad-looking"
    # values) -- proves the gate is never coupled to these fields either way.
    entry2 = registry_io.update_model_metrics(
        "lgbm_ranker",
        trained_date="2026-08-03",
        cpcv_dsr=0.99,
        pbo=0.10,
        n_train=123,
        path=tmp_registry,
        cpcv_mean_oos_sharpe=-3.0,
        cpcv_mean_oos_max_dd=-0.90,
    )
    assert entry2["deployable"] is True
    assert entry2["deployable"] == registry_io.compute_deployable(0.99, 0.10)


# ──────────────────────────────────────────────────────────────────────────────
# Training-job end-to-end tests
# ──────────────────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def tmp_registry_module(tmp_path_factory) -> Path:
    """Module-scoped -- instantiates before the function-scoped autouse
    GDELT/FMP throttle resets in conftest.py; safe here because this fixture
    does not touch either. A writable copy of the real registry.yaml, shared
    by ``trained_model_fixture`` below."""
    tmp_path = tmp_path_factory.mktemp("tmp_registry_module")
    src = _REPO_ROOT / "ml" / "registry.yaml"
    dst = tmp_path / "registry.yaml"
    shutil.copyfile(src, dst)
    return dst


@pytest.fixture(scope="module")
def trained_model_fixture(tmp_path_factory, tmp_registry_module):
    """Module-scoped -- see tmp_registry_module's note above; same rationale.

    Runs ONE run_training() call against the shared _DistinctEngine() panel,
    consumed by the three tests below that each assert on a different
    property of the result -- avoids each one paying for its own full
    training run."""
    tmp_path = tmp_path_factory.mktemp("trained_model")
    save_path = tmp_path / "lgbm_latest.pkl"
    summary = train_lgbm.run_training(
        _TICKERS,
        data_engine=_DistinctEngine(),
        save_path=save_path,
        registry_path=tmp_registry_module,
        historical_store=False,
    )
    return {
        "summary": summary,
        "save_path": save_path,
        "registry_path": tmp_registry_module,
    }


def test_training_produces_model_and_real_metrics(trained_model_fixture):
    summary = trained_model_fixture["summary"]
    save_path = trained_model_fixture["save_path"]
    registry_path = trained_model_fixture["registry_path"]

    # Model artifact exists.
    assert save_path.exists(), "model pickle was not written"
    assert summary["model_path"] == str(save_path)
    assert summary["n_train"] > 0

    # Real (non-null) metrics.
    assert summary["dsr"] is not None
    assert summary["pbo"] is not None
    assert 0.0 <= summary["pbo"] <= 1.0

    # Registry row got the real metrics.
    data = yaml.safe_load(registry_path.read_text())
    row = data["models"]["lgbm_ranker"]
    assert row["trained_date"] is not None
    assert row["cpcv_dsr"] is not None
    assert row["pbo"] is not None
    assert row["n_train"] == summary["n_train"]
    # The real CPCV out-of-sample Sharpe flows all the way through
    # compute_cpcv_metrics -> update_model_metrics -> the YAML row
    # (previously silently discarded before reaching the registry).
    assert row["cpcv_mean_oos_sharpe"] is not None
    # Max drawdown is an honest null (2026-11-18): this path's long-short
    # series is a forward-return RANK spread, not a return, so a compounded
    # drawdown of it measures nothing (it used to be a rank spread x an
    # invented 0.02). Sharpe/DSR/PBO are scale-invariant and still real.
    assert row["cpcv_mean_oos_max_dd"] is None
    assert row["cpcv_mean_oos_sharpe"] == pytest.approx(summary["mean_oos_sharpe"])


def test_default_save_path_is_dated_not_mutable_latest(tmp_path, tmp_registry, monkeypatch, skip_cpcv):
    """run_training(save_path=None) must NOT force a mutable *_latest.pkl name.

    Regression test: train_lgbm.py used to default save_path to a hardcoded
    ml/models/lgbm_latest.pkl, which meant every retraining overwrote the same
    binary and registry.artifact_file could never name a unique artifact. The
    fix removes that hardcoded default so None flows through to
    LGBMCrossSectionalRanker.save(None), which auto-dates to
    lgbm_<YYYYMMDD>.pkl. This test stubs .save() (never touching the real
    ml/models/ directory) and asserts (a) it is invoked with path=None when the
    caller supplies no save_path, and (b) run_training's returned model_path /
    registry artifact_file reflect whatever path .save() actually returns.

    ``confirm_shared_write=True`` here is required by run_training()'s static,
    argument-based shared-state guard (save_path=None trips it regardless of
    whether .save() happens to be mocked at runtime) -- this test's mocked
    .save() means no real shared directory is ever touched despite the flag,
    so this is a deliberate, safe opt-in specifically to exercise the
    save_path=None parameter-passing contract, not evidence the guard should
    be weakened for this case.
    """
    fake_dated_path = tmp_path / "lgbm_20260706.pkl"
    received_args = {}

    def _fake_save(self, path=None):
        received_args["path"] = path
        fake_dated_path.write_bytes(b"fake-pickle")
        return fake_dated_path

    monkeypatch.setattr(train_lgbm.LGBMCrossSectionalRanker, "save", _fake_save)

    summary = train_lgbm.run_training(
        _TICKERS,
        data_engine=_DistinctEngine(),
        save_path=None,
        registry_path=tmp_registry,
        historical_store=False,
        confirm_shared_write=True,
    )

    assert received_args["path"] is None, (
        "run_training must pass path=None through to ranker.save() by default "
        "so it self-dates, instead of forcing a mutable *_latest.pkl name"
    )
    assert summary["model_path"] == str(fake_dated_path)

    data = yaml.safe_load(tmp_registry.read_text())
    row = data["models"]["lgbm_ranker"]
    assert row["artifact_file"] == "lgbm_20260706.pkl"
    assert "latest" not in row["artifact_file"]


class TestSharedStateGuard:
    """Regression coverage for the `confirm_shared_write` guard added after a
    real incident: an ad hoc `run_training()` call with no path overrides
    silently wrote synthetic-run metrics into the MACHINE-GLOBAL
    `ml/registry.yaml` (shared by every git worktree on this machine) and left
    a bogus model pickle shadowing the real production artifact -- caught and
    reverted by hand (see docs/VALIDATION_STRATEGY_FIX_LOG.md's 2026-08-22
    lgbm_ranker entry). The guard must raise BEFORE any network/training work
    starts, and must never fire when the caller has supplied both explicit
    paths.
    """

    def test_both_paths_none_raises_before_any_work(self, monkeypatch):
        # A canary on the data engine construction path: if it's ever
        # reached, the guard fired too late (after starting real work) or
        # not at all.
        def _boom(*a, **k):
            raise AssertionError("run_training must raise before touching a data engine")

        monkeypatch.setattr(train_lgbm, "_SyntheticDataEngine", _boom)
        with pytest.raises(ValueError, match="confirm_shared_write"):
            train_lgbm.run_training(_TICKERS, offline=True)

    def test_save_path_none_alone_raises(self, tmp_registry):
        with pytest.raises(ValueError, match="confirm_shared_write"):
            train_lgbm.run_training(
                _TICKERS,
                data_engine=_DistinctEngine(),
                save_path=None,
                registry_path=tmp_registry,
                historical_store=False,
            )

    def test_registry_path_none_alone_raises(self, tmp_path):
        with pytest.raises(ValueError, match="confirm_shared_write"):
            train_lgbm.run_training(
                _TICKERS,
                data_engine=_DistinctEngine(),
                save_path=tmp_path / "lgbm_latest.pkl",
                registry_path=None,
                historical_store=False,
            )

    def test_both_paths_explicit_never_requires_the_flag(self, tmp_path, tmp_registry, skip_cpcv):
        # No confirm_shared_write passed at all -- must not raise, since both
        # paths are explicit and isolated (tmp_path-based).
        summary = train_lgbm.run_training(
            _TICKERS,
            data_engine=_DistinctEngine(),
            save_path=tmp_path / "lgbm_latest.pkl",
            registry_path=tmp_registry,
            historical_store=False,
        )
        assert summary["deployable"] in (True, False)  # ran to completion

    def test_confirm_shared_write_true_bypasses_the_guard_even_with_no_paths(
        self, monkeypatch, skip_cpcv
    ):
        """Proves the escape hatch itself genuinely lets a caller through
        (exercised for real by scripts/train_lgbm.py's own main() /
        scripts/retrain_models.py) -- with the real save/registry-write calls
        MOCKED OUT ENTIRELY, so this test cannot touch real shared state
        regardless of how settings.LOCAL_DATA_ROOT / ml/registry_io.py's own
        path-resolution internals behave (an earlier version of this test
        tried to redirect every path via monkeypatching instead of mocking
        the calls, and genuinely leaked a write into the real machine-global
        registry anyway via a resolution path this test didn't fully trace --
        see git history / the incident this whole guard exists to prevent.
        Mocking the calls sidesteps that risk entirely rather than trying to
        out-guess every internal path-resolution branch).
        """
        calls: dict = {}

        def _fake_save(self, path=None):
            calls["save_path"] = path
            return Path("/fake/lgbm_fake.pkl")

        def _fake_update_model_metrics(*args, **kwargs):
            calls["registry_path"] = kwargs.get("path")
            return {"deployable": False}

        monkeypatch.setattr(train_lgbm.LGBMCrossSectionalRanker, "save", _fake_save)
        monkeypatch.setattr(train_lgbm, "update_model_metrics", _fake_update_model_metrics)

        summary = train_lgbm.run_training(
            _TICKERS,
            data_engine=_DistinctEngine(),
            historical_store=False,
            confirm_shared_write=True,
        )
        assert isinstance(summary, dict)
        assert "deployable" in summary
        # Confirms the guard did NOT block: the (mocked) save/registry calls
        # actually ran, with path=None -- exactly what a real, unmocked
        # caller's save_path=None/registry_path=None would resolve against.
        assert "save_path" in calls and calls["save_path"] is None
        assert "registry_path" in calls and calls["registry_path"] is None


class TestSyntheticDataNeverWritesSharedState:
    """Audit w137 (2026-11-30): a synthetic-data training run must never
    write into the shared model dir/registry, even with
    ``confirm_shared_write=True`` (CLAUDE.md's synthetic-data gate)."""

    def test_offline_with_confirm_and_no_paths_refuses_before_any_work(self, monkeypatch):
        def _boom(*a, **k):
            raise AssertionError("must refuse before building a data engine")

        monkeypatch.setattr(train_lgbm, "_SyntheticDataEngine", _boom)
        with pytest.raises(ValueError, match="SYNTHETIC"):
            train_lgbm.run_training(_TICKERS, offline=True, confirm_shared_write=True)

    def test_offline_with_only_save_path_refuses(self, tmp_path):
        with pytest.raises(ValueError, match="SYNTHETIC"):
            train_lgbm.run_training(
                _TICKERS, offline=True, save_path=tmp_path / "m.pkl",
                confirm_shared_write=True,
            )

    def test_injected_mock_engine_with_confirm_refuses(self, monkeypatch):
        from data_engine import MockDataEngine

        monkeypatch.setattr(train_lgbm, "build_training_panel",
                            lambda *a, **k: pytest.fail("trained on synthetic data"))
        with pytest.raises(ValueError, match="SYNTHETIC"):
            train_lgbm.run_training(
                _TICKERS, data_engine=MockDataEngine(), confirm_shared_write=True,
            )

    def test_live_engine_fallback_to_synthetic_refuses(self, monkeypatch):
        def _unavailable(*a, **k):
            raise RuntimeError("no live engine")

        # FMP PR 4: the live engine is the FMP bar store adapter.
        monkeypatch.setattr(train_lgbm, "_StoreBarsDataEngine", _unavailable)
        monkeypatch.setattr(train_lgbm, "build_training_panel",
                            lambda *a, **k: pytest.fail("trained on synthetic data"))
        with pytest.raises(ValueError, match="SYNTHETIC"):
            train_lgbm.run_training(_TICKERS, confirm_shared_write=True)

    def test_offline_with_isolated_paths_still_runs(self, tmp_path, tmp_registry, skip_cpcv):
        summary = train_lgbm.run_training(
            _TICKERS, offline=True, save_path=tmp_path / "lgbm.pkl",
            registry_path=tmp_registry,
        )
        assert summary["deployable"] in (True, False)


def test_deployable_flag_matches_gate_exactly(trained_model_fixture):
    summary = trained_model_fixture["summary"]
    registry_path = trained_model_fixture["registry_path"]
    expected = registry_io.compute_deployable(summary["dsr"], summary["pbo"])
    assert summary["deployable"] == expected

    data = yaml.safe_load(registry_path.read_text())
    assert data["models"]["lgbm_ranker"]["deployable"] == expected


def test_empty_panel_no_crash_and_not_deployable(tmp_path, tmp_registry):
    save_path = tmp_path / "lgbm_latest.pkl"
    summary = train_lgbm.run_training(
        _TICKERS,
        data_engine=_EmptyEngine(),
        save_path=save_path,
        registry_path=tmp_registry,
        historical_store=False,
    )
    # No artifact written, honest null metrics, not deployable.
    assert not save_path.exists()
    assert summary["model_path"] is None
    assert summary["n_train"] == 0
    assert summary["dsr"] is None
    assert summary["pbo"] is None
    assert summary["deployable"] is False

    data = yaml.safe_load(tmp_registry.read_text())
    row = data["models"]["lgbm_ranker"]
    assert row["deployable"] is False
    assert row["cpcv_dsr"] is None


def test_trained_model_is_loadable_and_non_neutral(trained_model_fixture):
    """A freshly trained+saved model round-trips through LGBMCrossSectionalRanker.load
    and produces non-neutral (not all 0.5) cross-sectional ranks."""
    from ml.lgbm_ranker import LGBMCrossSectionalRanker
    from ml.feature_engineering import build_pit_feature_matrix

    save_path = trained_model_fixture["save_path"]
    ranker = LGBMCrossSectionalRanker.load(save_path)
    assert ranker._model is not None

    udf = pd.DataFrame(
        {
            "ROC_12M": [0.2, -0.1, 0.05], "ROC_6M": [0.1, -0.05, 0.02],
            "GARCH_Vol": [0.2, 0.3, 0.25], "RSI": [60, 40, 50],
            "RSI_2": [80, 20, 50],
        },
        index=["AAA", "BBB", "CCC"],
    )
    feat = build_pit_feature_matrix(udf, macro_vix=18.0)
    scores = ranker.predict_score(feat)
    assert len(scores) == 3
    assert scores.notna().all()
    # Not all neutral 0.5 — the model is actually discriminating.
    assert (scores - 0.5).abs().max() > 1e-6


# ──────────────────────────────────────────────────────────────────────────────
# settings.LGBM_RANKER_NATIVE_MULTIINDEX_CV_ENABLED -- t1 threading through
# compute_cpcv_metrics() (PR #648 / #650's remaining scope)
# ──────────────────────────────────────────────────────────────────────────────
#
# These tests stub run_cpcv_evaluation / LGBMCrossSectionalRanker.train to
# capture *what compute_cpcv_metrics passes*, rather than running the full
# real CPCV + LightGBM fit -- fast, deterministic, and isolates exactly the
# threading contract the task requires:
#   * flag on  -> run_cpcv_evaluation gets a real (non-None) t1, and the
#                 MultiIndex panel is handed through un-flattened;
#   * flag off -> run_cpcv_evaluation gets a flattened, date-indexed X
#                 carrying the "_ticker" column AND the date-level label end
#                 as t1 (audit w011, 2026-11-30: it used to get t1=None, so
#                 the 21-day labels were never purged);
#   * flag on  -> the fold-level strategy_fn's inner ranker.train() call
#                 receives a non-None t1 and use_native_multiindex_cv=True;
#   * flag off -> the inner ranker.train() call receives the date-level t1
#                 and use_native_multiindex_cv=False.


def _make_multiindex_training_panel(
    n_dates: int = 10, n_tickers: int = 6, seed: int = 0
) -> "train_lgbm.TrainingPanel":
    """Small synthetic (date, ticker) TrainingPanel with a real forward-window t1."""
    from ml.feature_engineering import FEATURE_COLUMNS

    rng = np.random.default_rng(seed)
    dates = pd.date_range("2022-01-03", periods=n_dates, freq="B")
    tickers = [f"T{i}" for i in range(n_tickers)]

    rows, y_rows, t1_rows = [], [], []
    for i, dt in enumerate(dates):
        idx = pd.MultiIndex.from_tuples([(dt, t) for t in tickers], names=["date", "ticker"])
        feat = pd.DataFrame(
            rng.normal(0, 1, size=(n_tickers, len(FEATURE_COLUMNS))),
            index=idx, columns=FEATURE_COLUMNS,
        )
        rows.append(feat)
        y_rows.append(pd.Series(rng.uniform(0, 1, n_tickers), index=idx))
        # Real forward-window end time, not a synthesized "next row".
        end_dt = dates[min(i + 3, n_dates - 1)]
        t1_rows.append(pd.Series([end_dt] * n_tickers, index=idx))

    X = pd.concat(rows)
    y = pd.concat(y_rows)
    t1 = pd.concat(t1_rows)
    return train_lgbm.TrainingPanel(X=X, y=y, t1=t1, n_dates=n_dates)


class TestNativeMultiIndexT1Threading:
    def test_flag_on_passes_real_t1_to_run_cpcv_evaluation(self, monkeypatch):
        panel = _make_multiindex_training_panel()
        monkeypatch.setattr(
            "settings.settings.LGBM_RANKER_NATIVE_MULTIINDEX_CV_ENABLED", True
        )
        captured = {}

        def _fake_run_cpcv_evaluation(*, strategy_fn, X, y, t1, n_splits, n_test_splits, **_kw):
            captured["X"], captured["y"], captured["t1"] = X, y, t1
            return {"paths": []}

        monkeypatch.setattr(train_lgbm, "run_cpcv_evaluation", _fake_run_cpcv_evaluation)
        result = train_lgbm.compute_cpcv_metrics(panel)

        assert result == {
            "dsr": None, "pbo": None, "mean_oos_sharpe": None, "mean_oos_max_dd": None,
        }  # empty "paths" -> honest null, unrelated to what we're asserting below
        assert captured["t1"] is not None
        assert isinstance(captured["t1"], pd.Series)
        assert isinstance(captured["X"].index, pd.MultiIndex)
        assert "_ticker" not in captured["X"].columns
        # t1 is exactly panel.t1, realigned/sorted to X's (date, ticker) index
        # -- not a synthesized default.
        pd.testing.assert_series_equal(
            captured["t1"].sort_index(), panel.t1.sort_index(), check_names=False,
        )

    def test_flag_off_passes_date_level_t1_to_run_cpcv_evaluation(self, monkeypatch):
        """Audit w011: the default flatten path used to hand CPCV t1=None,
        so the splitter synthesized a "next row" end and the forward-return
        labels were never purged. It now gets each date's real label end."""
        panel = _make_multiindex_training_panel()
        monkeypatch.setattr(
            "settings.settings.LGBM_RANKER_NATIVE_MULTIINDEX_CV_ENABLED", False
        )
        captured = {}

        def _fake_run_cpcv_evaluation(*, strategy_fn, X, y, t1, n_splits, n_test_splits, **_kw):
            captured["X"], captured["t1"] = X, t1
            return {"paths": []}

        monkeypatch.setattr(train_lgbm, "run_cpcv_evaluation", _fake_run_cpcv_evaluation)
        train_lgbm.compute_cpcv_metrics(panel)

        # Flatten path -- date-only index, "_ticker" column present.
        assert not isinstance(captured["X"].index, pd.MultiIndex)
        assert "_ticker" in captured["X"].columns
        t1 = captured["t1"]
        assert t1 is not None, "flatten path must purge on the real label end"
        assert len(t1) == len(captured["X"])
        assert (t1.index == captured["X"].index).all()
        expected = panel.t1.groupby(level=0).max()
        for date, end in zip(t1.index, t1.to_numpy()):
            assert pd.Timestamp(end) == expected.loc[date]

    def test_flag_on_threads_t1_into_inner_ranker_train_call(self, monkeypatch):
        """The fold-level strategy_fn's inner ranker.train() call receives a
        non-None t1 and use_native_multiindex_cv=True when the flag is on."""
        panel = _make_multiindex_training_panel()
        monkeypatch.setattr(
            "settings.settings.LGBM_RANKER_NATIVE_MULTIINDEX_CV_ENABLED", True
        )
        captured = {}

        def _fake_run_cpcv_evaluation(*, strategy_fn, X, y, t1, n_splits, n_test_splits, **_kw):
            captured["fn"], captured["X"], captured["y"] = strategy_fn, X, y
            return {"paths": []}

        monkeypatch.setattr(train_lgbm, "run_cpcv_evaluation", _fake_run_cpcv_evaluation)
        train_lgbm.compute_cpcv_metrics(panel)

        X_for_cv, y_for_cv = captured["X"], captured["y"]
        split = len(X_for_cv) // 2
        X_tr, y_tr = X_for_cv.iloc[:split], y_for_cv.iloc[:split]
        X_te, y_te = X_for_cv.iloc[split:], y_for_cv.iloc[split:]

        train_calls = []

        def _spy_train(self, X, y, t1=None, use_native_multiindex_cv=None):
            train_calls.append({"t1": t1, "use_native_multiindex_cv": use_native_multiindex_cv})
            self._model = None  # skip real LightGBM fit -- only the call shape matters here
            return self

        monkeypatch.setattr(train_lgbm.LGBMCrossSectionalRanker, "train", _spy_train)
        captured["fn"](X_tr, y_tr, X_te, y_te)

        assert train_calls, "strategy_fn never invoked ranker.train()"
        for call in train_calls:
            assert call["t1"] is not None
            assert call["use_native_multiindex_cv"] is True

    def test_flag_off_inner_ranker_train_call_gets_date_level_t1(self, monkeypatch):
        """Flag off: the inner ranker.train() call purges its early-stopping
        sub-CV on the same date-level label end (audit w011; it used to get
        no t1 at all) and stays on the flatten path."""
        panel = _make_multiindex_training_panel()
        monkeypatch.setattr(
            "settings.settings.LGBM_RANKER_NATIVE_MULTIINDEX_CV_ENABLED", False
        )
        captured = {}

        def _fake_run_cpcv_evaluation(*, strategy_fn, X, y, t1, n_splits, n_test_splits, **_kw):
            captured["fn"], captured["X"], captured["y"] = strategy_fn, X, y
            return {"paths": []}

        monkeypatch.setattr(train_lgbm, "run_cpcv_evaluation", _fake_run_cpcv_evaluation)
        train_lgbm.compute_cpcv_metrics(panel)

        X_for_cv, y_for_cv = captured["X"], captured["y"]
        split = len(X_for_cv) // 2
        X_tr, y_tr = X_for_cv.iloc[:split], y_for_cv.iloc[:split]
        X_te, y_te = X_for_cv.iloc[split:], y_for_cv.iloc[split:]

        train_calls = []

        def _spy_train(self, X, y, t1=None, use_native_multiindex_cv=None):
            train_calls.append({"t1": t1, "use_native_multiindex_cv": use_native_multiindex_cv})
            self._model = None
            return self

        monkeypatch.setattr(train_lgbm.LGBMCrossSectionalRanker, "train", _spy_train)
        captured["fn"](X_tr, y_tr, X_te, y_te)

        assert train_calls, "strategy_fn never invoked ranker.train()"
        expected = panel.t1.groupby(level=0).max()
        for call in train_calls:
            assert call["use_native_multiindex_cv"] is False
            t1_tr = call["t1"]
            assert t1_tr is not None
            assert isinstance(t1_tr.index, pd.MultiIndex)
            assert t1_tr.notna().all()
            for (date, _ticker), end in t1_tr.items():
                assert pd.Timestamp(end) == expected.loc[date]


def _flat_cpcv_split_inputs(monkeypatch, panel, native: bool):
    """Capture exactly what compute_cpcv_metrics hands run_cpcv_evaluation."""
    monkeypatch.setattr(
        "settings.settings.LGBM_RANKER_NATIVE_MULTIINDEX_CV_ENABLED", native
    )
    captured = {}

    def _fake(*, strategy_fn, X, y, t1, n_splits, n_test_splits, **_kw):
        captured.update(X=X, y=y, t1=t1, n_splits=n_splits, n_test_splits=n_test_splits)
        return {"paths": []}

    monkeypatch.setattr(train_lgbm, "run_cpcv_evaluation", _fake)
    train_lgbm.compute_cpcv_metrics(panel)
    return captured


def _overlapping_label_panel(n_dates: int = 36, n_tickers: int = 4):
    """Dates every 5 business days, labels ending 21 business days later --
    the real lgbm_ranker geometry (each label spans ~4 later sampled dates)."""
    from ml.feature_engineering import FEATURE_COLUMNS

    rng = np.random.default_rng(11)
    dates = pd.bdate_range("2021-01-04", periods=n_dates * 5)[::5]
    tickers = [f"T{i}" for i in range(n_tickers)]
    idx = pd.MultiIndex.from_product([dates, tickers], names=["date", "ticker"])
    X = pd.DataFrame(rng.normal(size=(len(idx), len(FEATURE_COLUMNS))),
                     index=idx, columns=FEATURE_COLUMNS)
    y = pd.Series(rng.uniform(size=len(idx)), index=idx)
    t1 = pd.Series(idx.get_level_values(0) + pd.offsets.BDay(21), index=idx)
    return train_lgbm.TrainingPanel(X=X, y=y, t1=t1, n_dates=n_dates,
                                    horizon_days=21, step_days=5)


class TestRegistryCpcvPurgesOverlappingLabels:
    """Audit w011 regression: with the CPCV inputs compute_cpcv_metrics
    builds, the REAL CombinatorialPurgedCV must leave no training row whose
    21-day label window overlaps a test block. On the old flatten path
    (t1=None) the ~4 sampled dates before every test block survived."""

    @staticmethod
    def _leaks(X, t1, n_splits, n_test_splits):
        from validation.purged_cv import CombinatorialPurgedCV

        cv = CombinatorialPurgedCV(n_splits=n_splits, n_test_splits=n_test_splits)
        times = (X.index.get_level_values(0) if isinstance(X.index, pd.MultiIndex)
                 else X.index).to_numpy()
        # What the label of every row really spans (independent of what CPCV
        # was handed): [date, date + 21 business days].
        true_end = (pd.DatetimeIndex(times) + pd.offsets.BDay(21)).to_numpy()
        leaks = 0
        for train_idx, test_idx, _ in cv.split(X, None, t1):
            te_start, te_end = times[test_idx], true_end[test_idx]
            for tr in train_idx:
                # A training row leaks when its label window overlaps any test
                # row's label window (either direction).
                if ((times[tr] <= te_end) & (te_start <= true_end[tr])).any():
                    leaks += 1
        return leaks

    @pytest.mark.parametrize("native", [False, True])
    def test_no_training_label_overlaps_a_test_block(self, monkeypatch, native):
        panel = _overlapping_label_panel()
        kw = _flat_cpcv_split_inputs(monkeypatch, panel, native)
        assert kw["t1"] is not None
        assert self._leaks(kw["X"], kw["t1"], kw["n_splits"], kw["n_test_splits"]) == 0

    def test_old_none_t1_on_the_flat_index_did_leak(self, monkeypatch):
        """Pins the failure mode the fix removes: the same flattened panel
        split with t1=None (the pre-fix default) keeps overlapping rows."""
        panel = _overlapping_label_panel()
        kw = _flat_cpcv_split_inputs(monkeypatch, panel, native=False)
        assert self._leaks(kw["X"], None, kw["n_splits"], kw["n_test_splits"]) > 0


class TestRegistryCpcvDeclaresReturnHorizon:
    """The ML-registry CPCV (feeds ``ml/registry.yaml``'s ``deployable``)
    annualized 21-day long-short returns as if each were one day (Sharpe
    overstated ~sqrt(21) = 4.6x) and counted overlapping observations as
    independent. It now passes the panel's own label geometry."""

    def _capture(self, monkeypatch, panel):
        captured = {}

        def _fake(**kwargs):
            captured.update(kwargs)
            return {"paths": []}

        monkeypatch.setattr(train_lgbm, "run_cpcv_evaluation", _fake)
        train_lgbm.compute_cpcv_metrics(panel)
        return captured

    def test_panel_geometry_reaches_run_cpcv_evaluation(self, monkeypatch):
        panel = _make_multiindex_training_panel()
        panel.horizon_days, panel.step_days = 21, 5
        kw = self._capture(monkeypatch, panel)
        assert kw["return_horizon_days"] == 21
        assert kw["sampling_step_days"] == 5
        # run_cpcv_evaluation leaves annualization to the caller: 252/21 = 12.
        assert kw["freq"] == pytest.approx(12.0)

    def test_undeclared_panel_passes_none(self, monkeypatch):
        kw = self._capture(monkeypatch, _make_multiindex_training_panel())
        assert kw["return_horizon_days"] is None
        assert kw["sampling_step_days"] is None
        assert kw["freq"] == 252

    def test_build_training_panel_records_step_including_fallback(self, monkeypatch):
        calls = []

        def _fake_shared(start, end, tickers, *, data_engine, horizon_days, step_days,
                         historical_store):
            calls.append(step_days)
            panel = _make_multiindex_training_panel(n_dates=4 if step_days > 1 else 20)
            X = panel.X.assign(ROC_12M=0.1)
            return X, panel.y, panel.t1, None

        monkeypatch.setattr(train_lgbm, "_shared_build_training_panel", _fake_shared)
        out = train_lgbm.build_training_panel(None, ["T0"], horizon_days=21, step_days=5,
                                              min_dates=12, historical_store=False)
        # 4 dates at step 5 < min_dates -> full-density retry at step 1.
        assert calls == [5, 1]
        assert (out.horizon_days, out.step_days) == (21, 1)


class TestLongShortReturnsMultiIndexDateGrouping:
    """_long_short_returns must group by the MultiIndex's "date" level, not
    the raw (date, ticker) tuples, when handed a still-MultiIndex slice
    (the native-CV path) -- otherwise every group collapses to size 1 and
    every date is silently skipped (< 2 rows per group)."""

    def test_multiindex_slice_groups_by_date_level(self):
        from ml.feature_engineering import FEATURE_COLUMNS

        n_dates, n_tickers = 4, 6
        dates = pd.date_range("2022-02-01", periods=n_dates, freq="B")
        tickers = [f"T{i}" for i in range(n_tickers)]
        idx = pd.MultiIndex.from_product([dates, tickers], names=["date", "ticker"])
        feat_cols = list(FEATURE_COLUMNS)[:2]
        X_slice = pd.DataFrame(
            np.random.default_rng(1).normal(size=(len(idx), len(feat_cols))),
            index=idx, columns=feat_cols,
        )
        y_slice = pd.Series(
            np.random.default_rng(2).uniform(size=len(idx)), index=idx,
        )

        class _StubRanker:
            def predict(self, X):
                return np.arange(len(X), dtype=float)

        result = train_lgbm._long_short_returns(_StubRanker(), X_slice, y_slice, feat_cols)

        # One return per date -- proves grouping collapsed to n_dates groups,
        # not n_dates * n_tickers groups of size 1 (which would yield an
        # empty Series since every group would be skipped as len(grp) < 2).
        assert len(result) == n_dates
        assert not result.empty

    def test_flat_index_slice_still_groups_by_date(self):
        """Regression guard: the pre-existing flat-index behavior (used by
        both the flag-off path here and scripts/refresh_validations.py's
        _build_lgbm_ranker_adapter) is unaffected."""
        from ml.feature_engineering import FEATURE_COLUMNS

        n_dates, n_tickers = 4, 6
        dates = pd.date_range("2022-02-01", periods=n_dates, freq="B")
        flat_dates = np.repeat(dates.values, n_tickers)
        feat_cols = list(FEATURE_COLUMNS)[:2]
        X_slice = pd.DataFrame(
            np.random.default_rng(3).normal(size=(len(flat_dates), len(feat_cols))),
            index=pd.Index(flat_dates), columns=feat_cols,
        )
        y_slice = pd.Series(
            np.random.default_rng(4).uniform(size=len(flat_dates)), index=X_slice.index,
        )

        class _StubRanker:
            def predict(self, X):
                return np.arange(len(X), dtype=float)

        result = train_lgbm._long_short_returns(_StubRanker(), X_slice, y_slice, feat_cols)
        assert len(result) == n_dates
        assert not result.empty


class TestLongShortReturnsSinglePredict:
    """_long_short_returns predicts the whole slice in ONE call (it used to
    call ranker.predict once per date, twice per candidate per CPCV fold) and
    gets the same spreads as scoring date by date."""

    def test_one_predict_call_same_spreads_as_per_date(self):
        rng = np.random.default_rng(7)
        dates = pd.date_range("2023-01-02", periods=30, freq="B")
        tickers = [f"T{i}" for i in range(9)]
        flat_index = pd.DatetimeIndex(np.repeat(dates, len(tickers)))
        feat_cols = ["f0", "f1"]
        X_slice = pd.DataFrame(rng.normal(size=(len(flat_index), 2)), index=flat_index, columns=feat_cols)
        X_slice.iloc[::5, 0] = np.nan
        y_slice = pd.Series(rng.uniform(size=len(flat_index)), index=flat_index)

        class _RowRanker:
            calls = 0

            def predict(self, X):
                type(self).calls += 1
                v = X[feat_cols].fillna(0.0).to_numpy()
                return v[:, 0] * 0.7 - v[:, 1] * 0.3

        got = train_lgbm._long_short_returns(_RowRanker(), X_slice, y_slice, feat_cols)
        assert _RowRanker.calls == 1

        # Reference: the old per-date scoring.
        ref_vals, ref_idx = [], []
        ranker = _RowRanker()
        df = X_slice.copy()
        df["_date"] = X_slice.index
        df["_y"] = y_slice.to_numpy()
        for dt, grp in df.groupby("_date", sort=True):
            grp = grp.assign(_pred=ranker.predict(grp[feat_cols])).sort_values("_pred")
            half = max(1, len(grp) // 2)
            ref_vals.append(float(grp["_y"].iloc[-half:].mean() - grp["_y"].iloc[:half].mean()))
            ref_idx.append(dt)
        pd.testing.assert_series_equal(got, pd.Series(ref_vals, index=pd.Index(ref_idx)))


# ──────────────────────────────────────────────────────────────────────────────
# Champion/challenger check (ml/model_promotion.py) wired into run_training
# ──────────────────────────────────────────────────────────────────────────────


class TestChampionChallenger:
    """A retrain replaces the live model only when it is not clearly worse.

    The champion is a deployable ``lgbm_ranker`` row (DSR 0.99, PBO 0.10)
    whose pickle sits in the same models dir the run saves into.
    """

    _CHAMPION_FILE = "lgbm_20260101.pkl"

    @pytest.fixture
    def champion(self, tmp_path, tmp_registry):
        models_dir = tmp_path / "models"
        models_dir.mkdir()
        (models_dir / self._CHAMPION_FILE).write_bytes(b"champion-pickle")
        registry_io.update_model_metrics(
            "lgbm_ranker", trained_date="2026-01-01", cpcv_dsr=0.99, pbo=0.10,
            n_train=100, path=tmp_registry, artifact_file=self._CHAMPION_FILE,
        )
        return {
            "models_dir": models_dir,
            "registry": tmp_registry,
            "save_path": models_dir / "lgbm_20261229.pkl",
            "registry_bytes": tmp_registry.read_bytes(),
        }

    @staticmethod
    def _cpcv(monkeypatch, dsr, pbo):
        monkeypatch.setattr(
            train_lgbm, "compute_cpcv_metrics",
            lambda panel: {"dsr": dsr, "pbo": pbo, "mean_oos_sharpe": 0.1, "mean_oos_max_dd": None},
        )

    @staticmethod
    def _log(models_dir):
        import json
        from ml.model_promotion import PROMOTION_LOG_NAME

        return [json.loads(l) for l in (models_dir / PROMOTION_LOG_NAME).read_text().splitlines()]

    def test_worse_challenger_is_kept_out_of_the_live_dir(self, champion, monkeypatch):
        self._cpcv(monkeypatch, 0.40, 0.90)
        summary = train_lgbm.run_training(
            _TICKERS, offline=True, save_path=champion["save_path"],
            registry_path=champion["registry"],
        )
        models_dir = champion["models_dir"]
        challenger = models_dir / "challengers" / "lgbm_20261229.pkl"
        assert summary["promoted"] is False
        assert summary["promotion"]["reason"] == "only_champion_deployable"
        assert summary["model_path"] == str(challenger)
        assert challenger.is_file()
        assert not champion["save_path"].exists()
        # The live pickle and the registry row are byte-identical.
        assert (models_dir / self._CHAMPION_FILE).read_bytes() == b"champion-pickle"
        assert champion["registry"].read_bytes() == champion["registry_bytes"]
        log = self._log(models_dir)
        assert len(log) == 1 and log[0]["promote"] is False
        assert log[0]["saved_to"] == str(challenger)

    def test_better_challenger_is_promoted(self, champion, monkeypatch):
        self._cpcv(monkeypatch, 0.995, 0.05)
        summary = train_lgbm.run_training(
            _TICKERS, offline=True, save_path=champion["save_path"],
            registry_path=champion["registry"],
        )
        assert summary["promoted"] is True
        assert champion["save_path"].is_file()
        row = yaml.safe_load(champion["registry"].read_text())["models"]["lgbm_ranker"]
        assert row["artifact_file"] == "lgbm_20261229.pkl"
        assert row["cpcv_dsr"] == 0.995 and row["deployable"] is True
        assert self._log(champion["models_dir"])[0]["promote"] is True

    def test_force_promote_overrides_the_check(self, champion, monkeypatch):
        self._cpcv(monkeypatch, 0.40, 0.90)
        summary = train_lgbm.run_training(
            _TICKERS, offline=True, save_path=champion["save_path"],
            registry_path=champion["registry"], force_promote=True,
        )
        assert summary["promoted"] is True
        assert summary["promotion"]["reason"] == "forced"
        assert champion["save_path"].is_file()
        row = yaml.safe_load(champion["registry"].read_text())["models"]["lgbm_ranker"]
        assert row["artifact_file"] == "lgbm_20261229.pkl"

    def test_unmeasured_challenger_never_replaces_a_measured_champion(self, champion, skip_cpcv):
        summary = train_lgbm.run_training(
            _TICKERS, offline=True, save_path=champion["save_path"],
            registry_path=champion["registry"],
        )
        assert summary["promoted"] is False
        assert summary["promotion"]["reason"] == "challenger_unmeasured"
        assert champion["registry"].read_bytes() == champion["registry_bytes"]

    def test_empty_panel_leaves_a_measured_champion_untouched(self, champion):
        summary = train_lgbm.run_training(
            _TICKERS, data_engine=_EmptyEngine(), save_path=champion["save_path"],
            registry_path=champion["registry"], historical_store=False,
        )
        assert summary["model_path"] is None and summary["promoted"] is False
        assert not champion["save_path"].exists()
        assert not (champion["models_dir"] / "challengers").exists()
        # Before the check, this run nulled the row while the old pickle stayed live.
        assert champion["registry"].read_bytes() == champion["registry_bytes"]
        log = self._log(champion["models_dir"])
        assert log[0]["reason"] == "challenger_unmeasured" and log[0]["saved_to"] is None

    def test_check_switched_off_restores_old_behavior(self, champion, monkeypatch):
        from settings import settings

        monkeypatch.setattr(settings, "ML_CHAMPION_CHALLENGER_ENABLED", False)
        self._cpcv(monkeypatch, 0.40, 0.90)
        summary = train_lgbm.run_training(
            _TICKERS, offline=True, save_path=champion["save_path"],
            registry_path=champion["registry"],
        )
        assert summary["promoted"] is True
        assert summary["promotion"]["reason"] == "check_disabled"
        assert champion["save_path"].is_file()
