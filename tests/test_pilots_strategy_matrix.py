"""
tests/test_pilots_strategy_matrix.py
====================================
Tests for ``pilots/strategy_matrix.py`` — the pure, dependency-light reader that
assembles the signal-module weight/enablement matrix for ``GET /strategy/matrix``.

Covers: the SIGNAL_WEIGHTS ∪ snapshot-score_components module union and per-row
``source`` provenance; graceful degradation on a missing / corrupt snapshot;
PARITY of the duplicated ``_resolve_effective_weights`` / ``_MAX_WEIGHT`` against
the real ``signals.aggregator`` originals (tests are NOT AST-guarded, so importing
``signals`` here is fine); per-module ``version_hash``/``last_modified`` (backlog
item #13a's inline sha256+mtime fingerprint, deliberately independent of
``shared.strategy_registry``); and a dependency-light ALLOWLIST guard over
every ``pilots/*.py`` module except ``_DEPENDENCY_LIGHT_EXEMPT`` (each promises a
narrow, specific import surface —
see the guard test's own docstring for why ``import signals`` on the API import
path is the trap the guard exists for).
"""

from __future__ import annotations

import ast
import json
import pathlib

import pytest

from settings import settings
from pilots import strategy_matrix as sm


# ---------------------------------------------------------------------------
# Module union + provenance
# ---------------------------------------------------------------------------


def _write_snapshot(tmp_path, *, regime="RISK ON", signals):
    snap = {
        "timestamp": "2026-07-17T00:00:00+00:00",
        "market_regime": regime,
        "signals": signals,
    }
    p = tmp_path / "state_snapshot.json"
    p.write_text(json.dumps(snap), encoding="utf-8")
    return str(p)


def test_module_in_weights_and_snapshot_is_both(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "SIGNAL_WEIGHTS", {"macd_momentum": 20.0}, raising=False)
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [], raising=False)
    monkeypatch.setattr(settings, "REGIME_SIGNAL_WEIGHTS", {}, raising=False)
    path = _write_snapshot(
        tmp_path,
        signals=[{"symbol": "AAA", "score_components": {"macd_momentum": 2.0}}],
    )
    out = sm.strategy_matrix(snapshot_path=path)
    row = next(m for m in out["modules"] if m["name"] == "macd_momentum")
    assert row["source"] == "both"
    assert row["weight"] == 20.0
    assert row["effective_weight"] == 20.0  # no regime overrides -> effective == configured
    assert row["effective_weight_regime"] is None
    assert row["contributed_last_run"] is True
    assert row["symbols_scored"] == 1


def test_module_in_snapshot_only_is_snapshot_source_with_null_weight(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "SIGNAL_WEIGHTS", {}, raising=False)
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [], raising=False)
    monkeypatch.setattr(settings, "REGIME_SIGNAL_WEIGHTS", {}, raising=False)
    path = _write_snapshot(
        tmp_path,
        signals=[{"symbol": "AAA", "score_components": {"orphan_module": 1.0}}],
    )
    out = sm.strategy_matrix(snapshot_path=path)
    row = next(m for m in out["modules"] if m["name"] == "orphan_module")
    assert row["source"] == "snapshot"
    assert row["weight"] is None  # never a fabricated 0.0 (CONSTRAINT #4)
    assert row["contributed_last_run"] is True


def test_module_in_weights_only_never_scored(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "SIGNAL_WEIGHTS", {"typoed_key": 5.0}, raising=False)
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [], raising=False)
    monkeypatch.setattr(settings, "REGIME_SIGNAL_WEIGHTS", {}, raising=False)
    path = _write_snapshot(
        tmp_path,
        signals=[{"symbol": "AAA", "score_components": {"other": 1.0}}],
    )
    out = sm.strategy_matrix(snapshot_path=path)
    row = next(m for m in out["modules"] if m["name"] == "typoed_key")
    assert row["source"] == "weights"
    assert row["contributed_last_run"] is False
    assert row["symbols_scored"] == 0


def test_disabled_reported_and_enabled_flag(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "SIGNAL_WEIGHTS", {"a": 1.0, "b": 2.0}, raising=False)
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", ["b"], raising=False)
    monkeypatch.setattr(settings, "REGIME_SIGNAL_WEIGHTS", {}, raising=False)
    path = _write_snapshot(tmp_path, signals=[])
    out = sm.strategy_matrix(snapshot_path=path)
    assert out["disabled"] == ["b"]
    by = {m["name"]: m for m in out["modules"]}
    assert by["a"]["enabled"] is True
    assert by["b"]["enabled"] is False


def test_pinned_zero_flag(tmp_path, monkeypatch):
    monkeypatch.setattr(
        settings, "SIGNAL_WEIGHTS", {"regime_multiplier": 0.0, "macd_momentum": 10.0}, raising=False
    )
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [], raising=False)
    path = _write_snapshot(tmp_path, signals=[])
    out = sm.strategy_matrix(snapshot_path=path)
    by = {m["name"]: m for m in out["modules"]}
    assert by["regime_multiplier"]["pinned_zero"] is True
    assert by["macd_momentum"]["pinned_zero"] is False


# ---------------------------------------------------------------------------
# Version registry (backlog item #13a) — version_hash / last_modified
# ---------------------------------------------------------------------------


def test_version_hash_and_last_modified_for_real_file(tmp_path, monkeypatch):
    """A module whose ``<signals_dir>/<name>.py`` file exists gets a stable
    12-hex-char sha256 prefix + an ISO-8601 UTC last_modified string."""
    monkeypatch.setattr(settings, "SIGNAL_WEIGHTS", {"real_module": 10.0}, raising=False)
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [], raising=False)
    monkeypatch.setattr(settings, "REGIME_SIGNAL_WEIGHTS", {}, raising=False)
    signals_dir = tmp_path / "signals"
    signals_dir.mkdir()
    (signals_dir / "real_module.py").write_text("VALUE = 1\n", encoding="utf-8")

    out = sm.strategy_matrix(signals_dir=signals_dir)
    row = next(m for m in out["modules"] if m["name"] == "real_module")

    import hashlib

    expected_hash = hashlib.sha256(b"VALUE = 1\n").hexdigest()[:12]
    assert row["version_hash"] == expected_hash
    assert len(row["version_hash"]) == 12
    assert row["last_modified"] is not None
    # Parses as a real ISO-8601 timestamp (never raises).
    from datetime import datetime

    datetime.fromisoformat(row["last_modified"])


def test_version_hash_changes_when_file_content_changes(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "SIGNAL_WEIGHTS", {"m": 1.0}, raising=False)
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [], raising=False)
    monkeypatch.setattr(settings, "REGIME_SIGNAL_WEIGHTS", {}, raising=False)
    signals_dir = tmp_path / "signals"
    signals_dir.mkdir()
    f = signals_dir / "m.py"
    f.write_text("VALUE = 1\n", encoding="utf-8")
    row_before = next(mod for mod in sm.strategy_matrix(signals_dir=signals_dir)["modules"] if mod["name"] == "m")
    hash_before = row_before["version_hash"]

    f.write_text("VALUE = 2\n", encoding="utf-8")
    row_after = next(mod for mod in sm.strategy_matrix(signals_dir=signals_dir)["modules"] if mod["name"] == "m")
    hash_after = row_after["version_hash"]

    assert hash_before != hash_after



def test_version_hash_none_when_no_corresponding_file(tmp_path, monkeypatch):
    """A snapshot-only orphan name (or a typo'd SIGNAL_WEIGHTS key) with no
    ``signals/<name>.py`` on disk gets ``None``, never a fabricated hash
    (CONSTRAINT #4)."""
    monkeypatch.setattr(settings, "SIGNAL_WEIGHTS", {"typoed_key": 5.0}, raising=False)
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [], raising=False)
    monkeypatch.setattr(settings, "REGIME_SIGNAL_WEIGHTS", {}, raising=False)
    signals_dir = tmp_path / "signals"
    signals_dir.mkdir()  # empty — no files at all

    out = sm.strategy_matrix(signals_dir=signals_dir)
    row = next(m for m in out["modules"] if m["name"] == "typoed_key")
    assert row["version_hash"] is None
    assert row["last_modified"] is None


def test_default_signals_dir_resolves_to_real_repo_signals_directory():
    """With no override, fingerprints are read from the real ``signals/``
    directory — a real registered module (``macd_momentum.py``, confirmed on
    disk) resolves to a real, non-None fingerprint."""
    out = sm.strategy_matrix()
    row = next((m for m in out["modules"] if m["name"] == "macd_momentum"), None)
    assert row is not None
    assert row["version_hash"] is not None
    assert len(row["version_hash"]) == 12
    assert row["last_modified"] is not None


# ---------------------------------------------------------------------------
# Degradation (CONSTRAINT #6)
# ---------------------------------------------------------------------------


def test_missing_snapshot_degrades_to_weights_only_with_reason(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "SIGNAL_WEIGHTS", {"a": 1.0}, raising=False)
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [], raising=False)
    out = sm.strategy_matrix(snapshot_path=str(tmp_path / "does_not_exist.json"))
    assert out["reason"] is not None
    assert out["as_of"] is None
    row = next(m for m in out["modules"] if m["name"] == "a")
    assert row["source"] == "weights"
    assert row["symbols_scored"] is None  # None, never a fabricated 0


def test_corrupt_snapshot_never_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "SIGNAL_WEIGHTS", {"a": 1.0}, raising=False)
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [], raising=False)
    p = tmp_path / "state_snapshot.json"
    p.write_text("{not valid json", encoding="utf-8")
    out = sm.strategy_matrix(snapshot_path=str(p))  # must not raise
    assert out["reason"] is not None


def test_effective_weight_null_when_overrides_active_but_regime_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "SIGNAL_WEIGHTS", {"a": 10.0}, raising=False)
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [], raising=False)
    monkeypatch.setattr(
        settings, "REGIME_SIGNAL_WEIGHTS", {"RECESSION": {"a": 0.0}}, raising=False
    )
    path = _write_snapshot(tmp_path, regime="UNKNOWN", signals=[])
    out = sm.strategy_matrix(snapshot_path=path)
    row = next(m for m in out["modules"] if m["name"] == "a")
    assert out["regime_overrides_active"] is True
    assert row["effective_weight"] is None  # can't resolve honestly -> None, not a guess
    assert row["effective_weight_regime"] is None


def test_effective_weight_resolved_when_overrides_active_and_regime_known(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "SIGNAL_WEIGHTS", {"a": 10.0, "b": 20.0}, raising=False)
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [], raising=False)
    monkeypatch.setattr(
        settings, "REGIME_SIGNAL_WEIGHTS", {"RECESSION": {"a": 0.0}}, raising=False
    )
    path = _write_snapshot(tmp_path, regime="RECESSION", signals=[])
    out = sm.strategy_matrix(snapshot_path=path)
    by = {m["name"]: m for m in out["modules"]}
    assert by["a"]["effective_weight"] == 0.0
    assert by["a"]["effective_weight_regime"] == "RECESSION"
    assert by["b"]["effective_weight"] == 20.0  # unlisted -> inherits flat weight


# ---------------------------------------------------------------------------
# Meta-label confidence distribution (_meta_label_distribution / the
# "meta_label" field on strategy_matrix()'s return)
# ---------------------------------------------------------------------------


def _meta_label_signals(values):
    """Build a signals[] list, one entry per value. `None` means the key is
    OMITTED entirely (the "never computed" case, distinct from a coerce-to-
    None non-numeric value)."""
    out = []
    for i, v in enumerate(values):
        sig = {"symbol": f"SYM{i}"}
        if v is not None:
            sig["meta_label_composite"] = v
        out.append(sig)
    return out


def test_all_unity_distribution(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "SIGNAL_WEIGHTS", {}, raising=False)
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [], raising=False)
    path = _write_snapshot(tmp_path, signals=_meta_label_signals([1.0] * 5))
    ml = sm.strategy_matrix(snapshot_path=path)["meta_label"]
    assert ml["count"] == 5
    assert ml["missing"] == 0
    assert ml["n_gated"] == 0
    assert ml["all_unity"] is True
    assert ml["min"] == pytest.approx(1.0)
    assert ml["max"] == pytest.approx(1.0)
    assert ml["reason"] is None
    # All 5 land in the top bin ([0.95, 1.0]); every other bin is empty.
    assert ml["bins"][-1]["count"] == 5
    assert sum(b["count"] for b in ml["bins"][:-1]) == 0
    assert sum(b["count"] for b in ml["bins"]) == ml["count"]


def test_mixed_distribution_with_genuine_hard_gate(tmp_path, monkeypatch):
    """Regression test for the fixed `or 1.0` bug: a real 0.0 (a MetaLabeler
    hard-gate) must be COUNTED by n_gated, not silently rewritten away."""
    monkeypatch.setattr(settings, "SIGNAL_WEIGHTS", {}, raising=False)
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [], raising=False)
    path = _write_snapshot(
        tmp_path, signals=_meta_label_signals([1.0, 1.0, 0.0, 0.5])
    )
    ml = sm.strategy_matrix(snapshot_path=path)["meta_label"]
    assert ml["count"] == 4
    assert ml["n_gated"] == 1
    assert ml["all_unity"] is False
    assert ml["min"] == pytest.approx(0.0)
    assert ml["max"] == pytest.approx(1.0)


def test_missing_and_non_numeric_values_counted_as_missing_not_fabricated(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "SIGNAL_WEIGHTS", {}, raising=False)
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [], raising=False)
    signals = _meta_label_signals([1.0, None])  # None -> key omitted entirely
    signals.append({"symbol": "SYM_NAN", "meta_label_composite": float("nan")})
    signals.append({"symbol": "SYM_INF", "meta_label_composite": float("inf")})
    signals.append({"symbol": "SYM_STR", "meta_label_composite": "not-a-number"})
    path = _write_snapshot(tmp_path, signals=signals)
    ml = sm.strategy_matrix(snapshot_path=path)["meta_label"]
    assert ml["count"] == 1  # only the real 1.0
    assert ml["missing"] == 4  # omitted key + NaN + inf + non-numeric
    assert ml["reason"] is None  # values is non-empty -> no "empty" reason


def test_empty_snapshot_gives_honest_reason_not_a_fabricated_chart(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "SIGNAL_WEIGHTS", {}, raising=False)
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [], raising=False)
    path = _write_snapshot(tmp_path, signals=[])
    ml = sm.strategy_matrix(snapshot_path=path)["meta_label"]
    assert ml["count"] == 0
    assert ml["all_unity"] is False  # never true on an empty set
    assert ml["min"] is None
    assert ml["max"] is None
    assert ml["reason"] is not None
    assert sum(b["count"] for b in ml["bins"]) == 0


def test_no_snapshot_at_all_gives_meta_label_with_reason(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "SIGNAL_WEIGHTS", {}, raising=False)
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [], raising=False)
    out = sm.strategy_matrix(snapshot_path=str(tmp_path / "does_not_exist.json"))
    assert out["meta_label"]["count"] == 0
    assert out["meta_label"]["reason"] is not None


def test_min_confidence_sourced_from_settings_not_a_literal(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "SIGNAL_WEIGHTS", {}, raising=False)
    monkeypatch.setattr(settings, "DISABLED_SIGNAL_MODULES", [], raising=False)
    monkeypatch.setattr(settings, "META_LABEL_MIN_CONFIDENCE", 0.55, raising=False)
    path = _write_snapshot(tmp_path, signals=[])
    ml = sm.strategy_matrix(snapshot_path=path)["meta_label"]
    assert ml["min_confidence"] == pytest.approx(0.55)


# ---------------------------------------------------------------------------
# Parity with the real signals.aggregator (duplicated to stay off the API import path)
# ---------------------------------------------------------------------------


def test_max_weight_matches_aggregator():
    from signals.aggregator import MAX_SANE_SIGNAL_WEIGHT

    assert sm._MAX_WEIGHT == MAX_SANE_SIGNAL_WEIGHT


@pytest.mark.parametrize(
    "regime, overrides",
    [
        ("RISK ON", {}),  # empty overrides -> defaults
        ("RECESSION", {"RECESSION": {"a": 0.0, "b": 99.0}}),  # exact match
        ("RISK ON", {"_default": {"a": 5.0}}),  # _default catch-all
        ("RISK ON", {"RECESSION": {"a": 0.0}}),  # no match, no _default -> defaults
        ("CREDIT EVENT", {"_default": {"b": 1.0}, "CREDIT EVENT": {"a": 2.0}}),  # exact wins
        ("RISK ON", {"RISK ON": {"a": 7.0}}),  # partial merge (b inherits)
    ],
)
def test_resolve_effective_weights_matches_aggregator(regime, overrides):
    from signals.aggregator import resolve_regime_weights

    defaults = {"a": 10.0, "b": 20.0, "c": 30.0}
    assert sm._resolve_effective_weights(regime, overrides, defaults) == resolve_regime_weights(
        regime, overrides, defaults
    )


# ---------------------------------------------------------------------------
# Dependency-light allowlist guard (stronger than the AST denylist)
# ---------------------------------------------------------------------------


def _import_roots(source: str) -> set:
    roots = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            roots.add(node.module.split(".")[0])
    return roots


_PILOTS_DIR = pathlib.Path(__file__).resolve().parent.parent / "pilots"

# Deliberately excluded from the dependency-light guard: each of these modules
# has its own documented, try/except-wrapped LAZY import of a genuinely heavy
# engine, by design (dead-letter resilience -- "missing/broken dependency
# degrades gracefully instead of breaking import of this module", per each
# file's own docstring), not an accidental gap:
#   - attribution.py    -> research_engine (lazy)
#   - brinson.py        -> evaluation_engine (lazy) -- explicitly to avoid
#                           pulling in report_viewer.py -> streamlit
#   - calibration.py    -> evaluation_engine, transactions_store,
#                           shared.decision_log, pandas, data.historical_store
#   - models.py         -> shared.help_content, ml.registry_io, yaml
#   - observability.py  -> evaluation_engine, gui.*, forecasting.forecast_tracker,
#                           db_config, market_data_latency (heaviest — ~10
#                           distinct guarded lazy imports)
#   - simulation.py     -> evaluation_engine, data.historical_store, pandas
#                           (also imports pilots.observability at top)
#   - retrospective_composer.py -> evaluation_engine, transactions_store,
#                           data.paper_account_store, data.historical_store,
#                           pandas, datetime, pilots.retrospective_narrative
#                           -- same category as calibration.py above (its
#                           entire purpose is composing a per-trade
#                           evaluation, which needs the real evaluation
#                           engine and the real transactions store), all
#                           lazily imported inside function bodies except the
#                           sibling pilots.retrospective_narrative module
_DEPENDENCY_LIGHT_EXEMPT = {
    "attribution", "brinson", "calibration", "models", "observability", "simulation",
    "retrospective_composer",
}

_ALL_PILOTS_MODULES = sorted(
    p.stem for p in _PILOTS_DIR.glob("*.py")
    if p.stem != "__init__" and p.stem not in _DEPENDENCY_LIGHT_EXEMPT
)


@pytest.mark.parametrize("module_name", _ALL_PILOTS_MODULES)
def test_pilots_read_helpers_stay_dependency_light(module_name):
    """api/pilots_api.py imports pilots read helpers (``pilots.portfolio``,
    ``pilots.paper_broker``, ``pilots.settings_meta``, ...). The AST guard on pilots_api.py walks THAT file
    only, first-segment-only and NON-transitively — so ``import signals`` here
    would pass the guard while pulling ~700 modules and every signal module's
    own future imports onto the API import path (the trap the guard's
    ``desktop`` entry exists for). This is an ALLOWLIST (stronger than a
    denylist): each module's docstring promises a specific, narrow import
    surface.

    **Auto-discovered, not hand-maintained (2026-08)**: ``module_name`` is every
    ``pilots/*.py`` file (via ``_ALL_PILOTS_MODULES``, a glob over ``pilots/``)
    EXCEPT the ``_DEPENDENCY_LIGHT_EXEMPT`` set above — modules with their own
    documented, guarded lazy heavy-engine imports by design. A prior version of
    this test hardcoded a 21-module allowlist that silently stopped covering
    new ``pilots/*.py`` files as they were added — a guard that "passes"
    because it never looks at the new file is a false negative, not a real
    check. Auto-discovery closes that: any new ``pilots/*.py`` module is
    checked automatically unless explicitly added to the exemption set above
    with a documented reason.

    ``pilots`` and ``validation`` are additionally allowed roots (beyond pure
    stdlib + ``settings``) for ``pilots.strategy_health`` specifically — it
    reuses ``pilots.catalog``/``pilots.performance`` (both independently
    confirmed dependency-light by their own docstrings) and
    ``validation.thresholds`` (a pure-constants module with zero imports of its
    own — confirmed by inspection, not just its docstring). Deliberately NOT
    ``validation.harness`` — that module's top-level imports (``yfinance``,
    ``universe_engine``, ``execution.cost_model``, ...) are far heavier, which
    is why ``pilots/strategy_health.py`` PORTS its tiny JSONL history-read
    logic locally instead of importing it (see that module's docstring).
    """
    path = pathlib.Path(__file__).resolve().parent.parent / "pilots" / f"{module_name}.py"
    roots = _import_roots(path.read_text(encoding="utf-8"))
    # numeric_utils: the shared finite-number coercion helpers (safe_float /
    # finite_or_none / finite_or_nan), a stdlib-only leaf (math + typing), so
    # importing it keeps a read helper exactly as light as its own copy did.
    allowed = {"__future__", "json", "logging", "math", "pathlib", "typing", "settings", "numeric_utils"}
    if module_name == "strategy_matrix":
        # Backlog item #13a's inline sha256+mtime version fingerprint —
        # stdlib only, deliberately NOT shared.strategy_registry (see this
        # module's docstring for the ~700-module import trap that avoids).
        allowed = allowed | {"hashlib", "datetime"}
    if module_name == "strategy_health":
        allowed = allowed | {"pilots", "validation"}
    if module_name == "symbols":
        # shared.advice_label: the stdlib-only wording rule for a BUY with no
        # measured edge, so every surface words a call the same way.
        allowed = allowed | {"shared"}
    if module_name == "advice_scorecard":
        # Stdlib-only at import (copy/threading/time/datetime back its TTL cache).
        # The store (SQLAlchemy + db_config), pandas and the scoring rules are
        # function-local imports, loaded on the first scorecard request.
        allowed = allowed | {"copy", "threading", "time", "datetime", "data", "shared", "sqlalchemy", "pandas"}
    if module_name == "cycle_steps":
        # file_age_seconds of cycle_steps.json (stdlib ``time`` only).
        allowed = allowed | {"time"}
    if module_name == "discovery":
        # pilots.discovery composes pilots.scan_config_store.ScanConfigStore
        # (itself independently confirmed dependency-light below) for the
        # scan_configs section of its payload.
        allowed = allowed | {"pilots"}
    if module_name == "retrospective_insights":
        # pilots.retrospective_insights composes
        # pilots.retrospective_composer.compose_retrospectives_batch (the
        # heavy, separately-exempted composer above) via a lazy,
        # function-body import ONLY when the caller doesn't already supply
        # `composed_records` -- this module's own top-level imports stay
        # stdlib (logging, typing) + pilots.retrospective_narrative's pure
        # formatting helpers.
        allowed = allowed | {"pilots"}
    if module_name == "retrospective_narrative":
        # pilots.retrospective_narrative is a pure, deterministic (non-LLM)
        # sentence builder -- `re` backs its defense-in-depth
        # None/NaN/null-token regex cleanup pass, its only non-stdlib-base
        # import.
        allowed = allowed | {"re"}
    if module_name == "scan_config_store":
        # threading backs the module-level path-keyed config cache (a fresh
        # ScanConfigStore is constructed per request by every real caller,
        # so the cache lives at module scope, guarded by a lock, rather than
        # on the instance).
        allowed = allowed | {"datetime", "copy", "threading"}
    if module_name == "commands":
        # pilots.commands expands the committed manifest's path tokens
        # (<REPO_ROOT>/output, <OUTPUT_DIR>, ~) via cli_introspect.path_tokens.
        # Importing it loads the cli_introspect package (__init__, schema,
        # introspect, path_tokens): argparse/dataclasses/copy/ntpath/posixpath
        # only, never capture.py's subprocess harness or a target script.
        # Enforced mechanically, not by inspection:
        # test_cli_introspect_package_stays_stdlib_only below.
        allowed = allowed | {"cli_introspect"}
    if module_name == "watchlist_writer":
        # Stdlib-only append helper for watchlist.txt (no settings, no engines):
        # os (lock/rewrite paths; the WATCHLIST env guard reads settings),
        # re (strict ticker-shape validation), dataclasses (result container),
        # datetime (audit-comment timestamp).
        # shutil/tempfile back the atomic rewrite on removal; threading the
        # in-process write lock; fcntl/contextlib/time the cross-process flock
        # sidecar and its timeout (all stdlib).
        allowed = allowed | {
            "os", "re", "dataclasses", "datetime", "shutil", "tempfile", "threading",
            "contextlib", "fcntl", "time",
        }
    if module_name == "discovery_watchlist_sync":
        # The discovery auto-watch: stdlib file handling, pilots.discovery /
        # pilots.watchlist_writer, and shared.market_hours (stdlib-only calendar).
        # Recommendations, holdings and rating drops are passed in by the daemon
        # step, so no store or engine is imported here.
        allowed = allowed | {"os", "tempfile", "threading", "dataclasses", "datetime", "pilots", "shared"}
    if module_name == "retrospective_narrative":
        # Retrospective Learning Loop (WP-F): datetime for parsing the ISO
        # entry_ts/exit_ts strings a composed retrospective record carries
        # -- this module has no heavier dependency (it renders a plain
        # template string from an already-composed dict; no engine/store
        # imports at all, lazy or otherwise).
        allowed = allowed | {"datetime"}
    if module_name == "validation_trend":
        # pilots.validation_trend reuses scripts.snapshot_diff's rotated-
        # snapshot reader (list_rotated_snapshots/load_snapshot) — confirmed
        # dependency-light by inspection (that module's own top-level imports
        # are argparse/json/logging/dataclasses/datetime/pathlib/typing only,
        # zero heavy engines) — rather than duplicating its filename-parsing
        # regex logic a second time. datetime is used for a best-effort
        # chronological sort of the regime-transition points. `validation` is
        # allowed for validation.validation_history_store (SQLAlchemy +
        # db_config + settings + stdlib only — confirmed dependency-light by
        # inspection) read inside lazy, function-local imports (same pattern
        # as pilots.sector_selection's data.sector_correlation_store read,
        # below) — deliberately NOT validation.harness, whose top-level
        # imports (yfinance, universe_engine, ...) are far heavier; `validation`
        # has no __init__.py, so importing this one submodule does not
        # transitively pull the package's other, heavier submodules.
        allowed = allowed | {"scripts", "datetime", "validation"}
    if module_name == "sector_selection":
        # pilots.sector_selection reads data.sector_correlation_store
        # (SQLAlchemy + db_config only -- confirmed dependency-light by
        # inspection, imports none of the AST-forbidden heavy engines and
        # not `signals`) inside its own lazy, function-local import. `data`
        # is allowed here specifically for that one narrow store read -- also
        # covers the module's second lazy read, data.historical_store
        # .HistoricalStore(readonly=True).get_sector_snapshots(), which
        # bulk-attaches each row's FMP sector P/E / 1-day-change snapshot.
        # `datetime` computes that second read's `as_of=date.today()` cutoff.
        allowed = allowed | {"data", "datetime"}
    if module_name == "reports":
        # pilots.reports (GET /reports, GET /reports/{name}) needs datetime
        # for the manifest's mtime/generated_at ISO timestamps -- everything
        # else (json for validation-summary parsing, math for the recursive
        # NaN/Infinity sanitizer, pathlib for the glob-based catalog) is
        # already in the base allowlist.
        allowed = allowed | {"datetime"}
    if module_name == "news_catalyst":
        # pilots.news_catalyst reads data.historical_store.HistoricalStore
        # (readonly=True).count_finbert_scores() -- confirmed dependency-light
        # by inspection, same as pilots.sector_selection's `data` allowance
        # above -- for archived_score_count/headline_volume_7d. `datetime` is
        # used only for the 7-day `since` cutoff; it never imports
        # `signals.news_catalyst` -- the current-cycle universe distribution
        # is read from the already-persisted `news_sentiment` field in
        # output/state_snapshot.json instead of a live signal computation.
        allowed = allowed | {"data", "datetime"}
    if module_name == "paper_broker":
        # pilots.paper_broker's execute_paper_order composes
        # pilots.paper_broker_options_order.execute_paper_order (a lazy,
        # function-local import) -- itself independently confirmed
        # dependency-light by inspection: it imports only
        # pilots.order_sizing (math+typing only) and pilots.price_provider
        # (data+logging+typing only, no heavy engine), plus
        # data.paper_account_store already covered by the `data` allowance
        # below. `pilots` is allowed here for that one narrow composition,
        # matching pilots.discovery's identical precedent above.
        allowed = allowed | {"data", "pilots", "datetime", "execution"}
    if module_name == "paper_portfolio":
        # pilots.paper_portfolio (the Paper Broker portfolio workbench) reads,
        # all in lazy function-local imports: data.paper_account_store
        # (readonly) and data.historical_store (readonly, stored bars only);
        # execution.paper_entry_rules for the ATR-stop constants and the
        # sector normalizer (stdlib + execution.agentic_preflight, no engine);
        # scripts.feature_freeze_status for the track-record count and the
        # stored-fundamentals sector read (the same tool GET /readiness
        # uses). datetime is stdlib.
        # `pilots` for pilots.paper_sessions (the extended-hours session tags).
        allowed = allowed | {"data", "execution", "scripts", "datetime", "pilots"}
    if module_name == "paper_book_risk":
        # GET /pilots/paper-broker/risk: the least-squares fit and the
        # correlations need numpy/pandas, imported inside the functions (like
        # pilots.attribution, whose clustering it reuses). The rest is also
        # lazy: data.paper_account_store (readonly), data.historical_store,
        # execution.paper_entry_rules (sector normalizer), scripts.
        # feature_freeze_status (stored sectors), shared.market_hours.
        allowed = allowed | {"data", "datetime", "execution", "numpy", "pandas", "pilots", "scripts", "shared"}
    if module_name == "paper_corporate_actions_view":
        # GET /pilots/paper-broker/corporate-actions: lazy, function-local imports
        # only -- pilots.paper_broker._read_store (shared read-only store),
        # sqlalchemy.inspect (the has_table check) and the corporate-action models
        # + session_scope from data.paper_account_store (read-only engine).
        allowed = allowed | {"data", "pilots", "sqlalchemy"}
    if module_name == "today_changes":
        # GET /today/changes: every project import is lazy, inside a source
        # function, so one failing source never blanks the others --
        # pilots.paper_corporate_actions_view / pilots.paper_broker / pilots.rule_study_lab
        # (read helpers), data.paper_account_store (PaperOrder model + session_scope for
        # the one read-only partial-fills query), sqlalchemy (func/inspect),
        # shared.agentic_approvals (the last agentic cycle + burn-in review view).
        # datetime backs the since window; the snapshot is read with stdlib json/pathlib.
        allowed = allowed | {"data", "datetime", "pilots", "shared", "sqlalchemy"}
    if module_name == "paper_sessions":
        # pilots.paper_sessions (extended-hours session tags + GET
        # /pilots/paper-broker/session): lazy data.paper_account_store
        # (readonly engine), shared.market_hours (offline calendar), settings
        # and sqlalchemy core (bulk IN reads); copy/threading/time back the TTL
        # cache, zoneinfo the ET clock.
        allowed = allowed | {"copy", "data", "datetime", "shared", "sqlalchemy", "threading", "time", "zoneinfo"}
    if module_name == "paper_equity_order":
        # pilots.paper_equity_order (the equity-only Quick Trade order path,
        # split off the options desk in 2026-09) imports exactly the three
        # narrow modules pilots.paper_broker's options-order composition
        # already relies on: data.paper_account_store, pilots.order_sizing
        # (math+typing only) and pilots.price_provider (data+logging+typing
        # only), plus stdlib uuid for order ids. No heavy engine.
        allowed = allowed | {"data", "pilots", "uuid"}
    if module_name == "live_trade_proposals":
        # pilots.live_trade_proposals mirrors pilots.paper_broker's exact
        # pattern (settings + a dependency-light store module), except its
        # store, execution.live_trade_proposals_store, lives under
        # `execution/` rather than `data/` -- so the extra allowed import
        # root here is `execution`, not `data`.
        allowed = allowed | {"execution"}
    if module_name == "paper_outcomes":
        # pilots.paper_outcomes reads paper_closed_trades / paper_positions /
        # paper_entry_snapshots / validation_runs through db_config's READ-ONLY
        # engine (sqlalchemy text() queries -- no store class, no engine) and
        # classifies strategy ids via execution.forward_test_ids (a stdlib-only
        # leaf, imported lazily). statistics/datetime/zoneinfo are stdlib.
        # sizing: the lazy, try/except-wrapped sizing.kelly_pace import that adds
        # the Kelly sample pace (``kelly_pace``) to the payload (backlog F5); it
        # is not imported at module load, so the API import path stays light.
        allowed = allowed | {"sqlalchemy", "db_config", "execution", "datetime", "statistics", "zoneinfo",
                             "sizing"}
    if module_name == "experiments":
        # GET /strategy/experiments (+ /detail), contract C-5: composes existing
        # read helpers -- pilots.paper_outcomes / readiness (cached_readiness) /
        # forward_tests / rule_studies / rule_study_lab / paper_sessions -- and
        # reads both paper ledgers read-only: data.paper_account_store (main,
        # shared read-only engine), execution.paper_lab_ledger.open_lab_store
        # (lab), execution.rule_studies (registry, shadow-id check), with
        # strategy_id-filtered sqlalchemy text() queries. Every project import
        # is lazy, inside a function; datetime the timestamps.
        allowed = allowed | {"data", "datetime", "execution", "pilots", "sqlalchemy"}
    if module_name == "lab_scoreboard":
        # GET /strategy/lab-scoreboard: re-composes pilots.experiments / pilots.rule_studies
        # (lazy, function-local) and reads the stdlib-only execution.lab_registry; datetime
        # the timestamps. O1 and A1 come from their own status functions (execution.*);
        # shared.market_hours the ET session date.
        # data.eod_bar_store (lazy, inside a function, mode=ro) is the price checks.
        allowed = allowed | {"data", "datetime", "execution", "pilots", "shared"}
    if module_name == "lab_backtest_results":
        # The scoreboard's finished lab backtests and the F1/F2 rows: stdlib plus lazy,
        # function-local execution.lab_eligibility. No store, no engine.
        allowed = allowed | {"execution", "pathlib"}
    if module_name == "lab_paper_read_results":
        # The scoreboard's saved paper reads: stdlib plus lazy, function-local imports of the two nightly
        # readers (scripts.lab_paper_read / scripts.paper_study_reads) for their file paths and date rules.
        allowed = allowed | {"datetime", "pathlib", "scripts"}
    if module_name == "testing_health":
        # GET /system/testing-health: stdlib re (the last_status / summary / batch-review
        # formats), time (file mtimes) and datetime (timestamps); `pilots` for the lazy,
        # function-local pilots.readiness.cached_readiness and pilots.cycle_steps.last_cycle.
        # No store, no engine, no sqlalchemy, no subprocess.
        allowed = allowed | {"datetime", "pilots", "re", "time"}
    if module_name == "prompt_registry":
        allowed = allowed | {"prompt_registry"}
    if module_name == "catalog":
        allowed = allowed | {"dataclasses"}
    if module_name == "feature_flags":
        allowed = allowed | {"settings_keysets"}
    if module_name == "forecast_skill":
        # lazy forecasting.forecast_tracker.ForecastTracker -- NOT the
        # AST-forbidden forecasting_engine.
        allowed = allowed | {"forecasting"}
    if module_name == "forecasts":
        # Forecasting rebuild F6a reader: lazy forecasting.forecast_tracker
        # (NOT the AST-forbidden forecasting_engine) + stdlib re/datetime.
        allowed = allowed | {"forecasting", "re", "datetime"}
    if module_name == "price_provider":
        # stdlib datetime/time/threading back the frozen-quote cutoff and its
        # per-symbol fallback cache (2026-11-20); `shared` is the lazy,
        # function-local shared.market_hours read (stdlib + zoneinfo at top,
        # holidays lazily -- dependency-light by inspection).
        allowed = allowed | {"data", "datetime", "time", "threading", "shared"}
    if module_name == "realized":
        allowed = allowed | {"data", "pilots"}
    if module_name == "trade_history":
        # Reuses pilots.realized's null-shaping helpers (_summary_to_json /
        # _trade_to_json) rather than re-deriving the same NaN->null rules
        # twice, and reads data.broker_fills_store (SQLAlchemy + db_config +
        # a lazy data.robinhood_orders import only -- confirmed
        # dependency-light by inspection, same convention as
        # data.sector_correlation_store above) inside its own lazy,
        # function-local imports. Deliberately never imports
        # transactions_store -- see data/broker_fills_store.py's module
        # docstring for why that isolation is structural (position-sizing
        # safety), not incidental.
        allowed = allowed | {"data", "pilots"}
    if module_name == "rlhf_review_queue":
        # lazy rlhf_calibration_store -- same lightweight db_config/settings/
        # stdlib-only store api/pilots_api.py's own comment already calls out.
        allowed = allowed | {"rlhf_calibration_store"}
    if module_name == "rolling_beta":
        allowed = allowed | {"data", "pandas"}
    if module_name == "run_status":
        allowed = allowed | {"datetime", "os", "re"}
    if module_name == "scoring":
        # threading: load_snapshot's lock-guarded parsed-snapshot cache.
        allowed = allowed | {"datetime", "pilots", "scripts", "threading"}
    if module_name == "readiness":
        # GET /readiness: every project import is lazy, inside a function --
        # data.paper_account_store (read-only store), sqlalchemy.inspect (the
        # paper_closed_trades table check), and scripts.feature_freeze_status /
        # scripts.track_record_status (stdlib at module scope; neither calls
        # scripts._bootstrap.bootstrap() outside __main__). Deliberately NOT
        # track_record_status.build_status (evaluation_engine + a writable
        # TransactionsStore).
        # copy/threading/time: the 60 s lock-guarded TTL cache (cached_readiness).
        allowed = allowed | {"copy", "data", "datetime", "scripts", "sqlalchemy", "threading", "time"}
    if module_name == "dynamic_weights":
        # execution.module_sleeve_study (lazy, function-local): the one M1
        # blinding helper (operator answer 5, 2026-11-27) that hides each
        # module's paper excess in the served block until M1's read freezes.
        # numpy at its import, no engine; never loaded at module import.
        allowed = allowed | {"execution"}
    if module_name == "m1_blind":
        # execution.module_sleeve_study (lazy, function-local): M1's one
        # blinding helper, applied to the trade retrospective and the Strategy
        # Report Card (batch review 11). numpy at its import, no engine.
        # collections: collections.abc (Callable, Mapping) for the type hints.
        allowed = allowed | {"collections", "execution"}
    if module_name == "var_es":
        # GET /risk/var-es: every project import is lazy, inside a function --
        # data.historical_store.HistoricalStore(readonly=True) (account
        # snapshot + stored bars, offline provider: no network top-up),
        # validation.var_es (numpy/pandas/scipy math shared with the MCP
        # tool, no project imports) and pandas. copy/threading/time back the
        # in-process TTL cache.
        allowed = allowed | {"copy", "data", "datetime", "pandas", "threading", "time", "validation"}
    if module_name == "rule_studies":
        # GET /strategy/rule-studies: every project import is lazy, inside a
        # function -- execution.rule_studies (stdlib + settings registry),
        # execution.rule_study_read (numpy/pandas report core moved out of
        # scripts/rule_study_report.py; no bootstrap, no engine) and
        # data.rule_shadow_store (read-only engine). It only reads the frozen
        # read file, never writes it. copy/threading/time back the TTL cache;
        # datetime the timestamps.
        # zoneinfo: the 00:00 ET start fallback before execution.rule_studies.study_starts_at exists.
        # inspect/pandas/sqlalchemy (lazy, read_study_legs / count_legs_before_start):
        # the read_frame pushdown signature probe, concatenating the per-study
        # frames (warnings: quiet pandas' all-NA concat deprecation), and one COUNT
        # on rule_shadow_legs -- the same libraries
        # data.rule_shadow_store already loads.
        # shared (lazy, sample_eta): shared.study_sample_eta, stdlib-only ETA math.
        allowed = allowed | {"copy", "data", "datetime", "execution", "threading", "time", "zoneinfo",
                             "inspect", "pandas", "sqlalchemy", "warnings", "shared"}
    if module_name == "rule_study_lab":
        # GET /strategy/rule-studies/{id}/detail + /promotions: every project
        # import is lazy, inside a function -- execution.rule_studies (registry),
        # data.rule_shadow_store (readonly engine), data.rule_study_promotion_store
        # (read only, never creates the table), settings, and `pilots` for
        # pilots.rule_studies' cached read_state. re parses the study doc's
        # amendments; datetime the timestamps.
        # pandas: the legs_from_start fallback before execution.rule_study_read has it.
        # copy/threading/time back the per-study detail TTL cache.
        allowed = allowed | {"copy", "data", "datetime", "execution", "pandas", "pilots", "re",
                             "threading", "time"}
    if module_name == "entry_decisions":
        # GET /strategy/entry-decisions: lazy data.entry_decision_store
        # (read-only engine), execution.entry_decision_read (numpy/pandas report
        # core moved out of scripts/entry_decision_report.py; stored SPY bars via
        # a read-only HistoricalStore, no network), execution.entry_decision_stats
        # and pandas; `pilots` for pilots.rule_studies' JSON sanitizer.
        # copy/threading/time back the TTL cache.
        allowed = allowed | {"copy", "data", "datetime", "execution", "pandas", "pilots", "threading", "time"}
    if module_name == "pit_validation":
        # GET /validation/pit-coverage + /validation/pit-audit: lazy
        # data.historical_store.HistoricalStore(readonly=True) and
        # validation.pit_fundamentals (pandas + stdlib only at module scope).
        allowed = allowed | {"data", "datetime", "validation"}
    if module_name == "agentic_holdings":
        # GET /agentic/holdings: lazy execution.agentic_holdings (stdlib-only
        # at module scope by design; the daemon imports it every cycle).
        allowed = allowed | {"datetime", "execution"}
    if module_name == "settings_meta":
        allowed = allowed | {"importlib", "runtime_flags", "settings_keysets", "threading"}
    if module_name == "symbols":
        allowed = allowed | {"data", "datetime", "pilots"}
    if module_name == "performance":
        # Referenced by pilots.strategy_health's docstring as "already
        # confirmed dependency-light" but never had its own override block --
        # auto-discovery now actually checks it. datetime only, plus
        # validation.pbo_basis (a stdlib-only leaf) for the headline's
        # pbo_basis label.
        allowed = allowed | {"datetime", "validation"}
    if module_name == "strategy_report_card":
        # `execution` only for execution.forward_test_ids (stdlib-only leaf):
        # a forward-test sleeve's trades count toward its Pilot.
        allowed = allowed | {"pilots", "validation", "data", "datetime", "execution"}
    if module_name == "forward_tests":
        # GET /strategy/forward-tests: data.paper_account_store (read-only,
        # no quote fetch), execution.forward_test_ids (stdlib-only leaf) and
        # pilots.catalog, all imported lazily.
        allowed = allowed | {"pilots", "data", "execution"}
    if module_name == "digest_models":
        # Pure dataclass contract (DigestPayload/DigestItem) for the Weekly
        # Digest -- stdlib only.
        allowed = allowed | {"dataclasses", "datetime"}
    if module_name == "sector_gap":
        # Diagnostic "underrepresented sector" composition for the Weekly
        # Digest's Sector Gap tag: data.paper_account_store (current paper
        # holdings), data.historical_store (durable-store-only sector reads,
        # bounded by this module's own wall-clock budget -- see its
        # docstring), data.portfolio_sync (tracked universe). time/collections
        # back the bounded-lookup budget and the sector-count aggregation.
        allowed = allowed | {"data", "time", "collections"}
    if module_name == "weekly_digest":
        # Composes pilots.radar_ranking's Top-N (reused, not recomputed) with
        # pilots.sector_gap's diagnostic and data.symbol_view_store's
        # view-tracking log; pilots.scoring.load_snapshot for the same
        # persisted-state read every sibling pilots/*.py read helper uses.
        allowed = allowed | {"pilots", "data"}
    assert roots <= allowed, f"pilots/{module_name}.py imports outside the allowlist: {roots - allowed}"




def test_numeric_utils_stays_a_stdlib_only_leaf():
    """The base allowlist above admits ``numeric_utils`` only because it is a
    stdlib-only leaf; if it ever imports more, that allowance is a hole."""
    src = (_PILOTS_DIR.parent / "numeric_utils.py").read_text(encoding="utf-8")
    assert _import_roots(src) <= {"__future__", "math", "typing"}


def test_cli_introspect_package_stays_stdlib_only():
    """Backs the ``cli_introspect`` allowance for pilots/commands.py above:
    everything ``import cli_introspect.path_tokens`` loads (the package
    __init__ and the modules it imports) must stay stdlib-only, or the Pilots
    API would pick up a heavy import through the command reader."""
    import sys

    pkg = pathlib.Path(__file__).resolve().parent.parent / "cli_introspect"
    stdlib = set(sys.stdlib_module_names) | {"__future__"}
    for name in ("__init__", "schema", "introspect", "path_tokens"):
        roots = _import_roots((pkg / f"{name}.py").read_text(encoding="utf-8"))
        assert roots <= stdlib, f"cli_introspect/{name}.py imports non-stdlib roots: {roots - stdlib}"
