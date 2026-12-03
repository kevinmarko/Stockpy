"""
tests/test_production_steps_portfolio_gross_cap.py
==================================================
Step 4d archived ETF volatility transmission to ``legacy/``. Before that, the
live portfolio gross cap (``settings.MAX_PORTFOLIO_GROSS``) sat in the SAME
``try`` block as the ETF covariance build inside ``StrategyEvalStep.run()``,
so any failure in the ETF code (an ImportError once the module moved, say)
was logged as "non-critical" and the gross cap was silently skipped.

This file proves the cap no longer depends on the ETF code:

* ``TestGrossCapBindsWithEtfModulesUnimportable`` runs the extracted
  ``_apply_portfolio_gross_cap`` helper on a fixture whose gross exceeds
  ``MAX_PORTFOLIO_GROSS`` with ``risk.etf_transmission`` and
  ``data.etf_holdings`` blocked via ``sys.modules[...] = None``.
* ``TestRunCallSite`` is an AST guard on ``StrategyEvalStep.run()``: the
  helper is called from a ``try`` that contains nothing else, and ``run()``
  references none of the archived ETF names.
* ``TestEtfColumnsTrimmedFromSchema`` shows the four ETF schema columns and
  their NaN pre-fill are gone (step 4f) and ``DashboardSchema`` still
  validates a dashboard that never had them.

``StrategyEvalStep.run()`` itself isn't invoked end to end (it imports
``main_orchestrator`` and its whole engine chain), matching the other
production-steps wiring tests.
"""
from __future__ import annotations

import ast
import inspect
import math
import sys
import textwrap
from unittest.mock import MagicMock

import pandas as pd
import pytest

import pipeline.production_steps as ps_mod
from config import COLUMN_SCHEMA, DashboardSchema
from settings import settings

_ETF_MODULES = ("risk.etf_transmission", "data.etf_holdings")
_ETF_COLUMNS = (
    "ETF_Ownership_Pct",
    "ETF_Comovement_R2",
    "ETF_Primary_Wrapper",
    "ETF_Transmission_Multiplier",
)


@pytest.fixture
def etf_modules_unimportable(monkeypatch):
    for name in _ETF_MODULES:
        monkeypatch.setitem(sys.modules, name, None)
    yield


@pytest.fixture
def quiet_telemetry(monkeypatch):
    # The module's telemetry proxy lazily imports main_orchestrator on first
    # use; a mock keeps this test light and lets us assert on the log call.
    tele = MagicMock()
    monkeypatch.setattr(ps_mod, "telemetry", tele)
    return tele


def _dashboard(kellys):
    syms = [f"S{i}" for i in range(len(kellys))]
    return pd.DataFrame({
        "Symbol": syms,
        "Kelly Target": kellys,
        "Sizing_Was_Capped": ["No"] * len(syms),
        "Sizing_Binding_Constraint": [None] * len(syms),
    })


class TestGrossCapBindsWithEtfModulesUnimportable:
    def test_etf_modules_really_are_blocked(self, etf_modules_unimportable):
        for name in _ETF_MODULES:
            with pytest.raises(ImportError):
                __import__(name)

    def test_cap_binds_when_gross_exceeds_max(
        self, etf_modules_unimportable, quiet_telemetry, monkeypatch,
    ):
        monkeypatch.setattr(settings, "MAX_PORTFOLIO_GROSS", 2.0)
        kellys = [0.9, 0.8, 0.6, 0.4, 0.3, 0.0]  # gross 3.0 > 2.0
        df = _dashboard(kellys)

        ps_mod._apply_portfolio_gross_cap(df)

        assert df["Kelly Target"].abs().sum() == pytest.approx(2.0, rel=1e-9)
        # Uniform scaling: relative sizing between names is unchanged.
        scale = 2.0 / 3.0
        for before, after in zip(kellys, df["Kelly Target"]):
            assert after == pytest.approx(before * scale, rel=1e-9)
        # Guardrail telemetry is overridden only for names that moved.
        assert list(df["Sizing_Binding_Constraint"]) == ["portfolio_gross"] * 5 + [None]
        assert list(df["Sizing_Was_Capped"]) == ["Yes"] * 5 + ["No"]
        quiet_telemetry.info.assert_called_once()

    def test_nan_weight_does_not_loosen_the_cap(
        self, etf_modules_unimportable, quiet_telemetry, monkeypatch,
    ):
        monkeypatch.setattr(settings, "MAX_PORTFOLIO_GROSS", 2.0)
        df = _dashboard([0.9, float("nan"), 0.8, 0.7])  # finite gross 2.4

        ps_mod._apply_portfolio_gross_cap(df)

        finite = [w for w in df["Kelly Target"] if not math.isnan(w)]
        assert sum(abs(w) for w in finite) == pytest.approx(2.0, rel=1e-9)

    def test_under_cap_is_left_untouched(
        self, etf_modules_unimportable, quiet_telemetry, monkeypatch,
    ):
        monkeypatch.setattr(settings, "MAX_PORTFOLIO_GROSS", 2.0)
        df = _dashboard([0.2, 0.1, 0.05])
        before = df.copy()

        ps_mod._apply_portfolio_gross_cap(df)

        pd.testing.assert_frame_equal(df, before)
        quiet_telemetry.info.assert_not_called()


class TestRunCallSite:
    def _run_tree(self):
        return ast.parse(textwrap.dedent(inspect.getsource(ps_mod.StrategyEvalStep.run)))

    def test_cap_helper_is_called_from_its_own_try(self):
        tries = [
            node for node in ast.walk(self._run_tree())
            if isinstance(node, ast.Try)
            and any(
                isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                and n.func.id == "_apply_portfolio_gross_cap"
                for n in ast.walk(node)
            )
        ]
        assert len(tries) == 1
        # The try body is exactly the one call: nothing optional can fail
        # before it and skip the cap.
        assert len(tries[0].body) == 1
        call = tries[0].body[0].value
        assert isinstance(call, ast.Call) and call.func.id == "_apply_portfolio_gross_cap"

    def test_cap_call_is_not_nested_under_any_conditional(self):
        tree = self._run_tree()
        for node in ast.walk(tree):
            if isinstance(node, ast.If):
                for inner in ast.walk(node):
                    if isinstance(inner, ast.Call) and getattr(inner.func, "id", None) == "_apply_portfolio_gross_cap":
                        pytest.fail("gross cap must run unconditionally")

    def test_run_references_no_archived_etf_code(self):
        src = inspect.getsource(ps_mod.StrategyEvalStep.run)
        for name in (
            "_build_etf_transmission_cov_matrix",
            "_apply_etf_transmission",
            "risk.etf_transmission",
            "data.etf_holdings",
            "etf_transmission_multiplier=",
        ):
            assert name not in src
        assert not hasattr(ps_mod, "_build_etf_transmission_cov_matrix")

    def test_helper_passes_no_covariance_matrix(self):
        src = inspect.getsource(ps_mod._apply_portfolio_gross_cap)
        assert "cov_matrix=None" in src
        assert "etf" not in src.lower().split('"""')[-1]  # code body, not the docstring


class TestEtfColumnsTrimmedFromSchema:
    """Step 4f removed the four ETF columns from ``config.COLUMN_SCHEMA`` and
    the NaN pre-fill that kept Pandera happy. Both halves must go together:
    a dashboard built from the trimmed schema (no ETF columns at all) must
    validate, and the pipeline must no longer write them."""

    def _full_dashboard(self):
        row = {}
        for col in COLUMN_SCHEMA:
            key = col["key"]
            if key == "Symbol":
                row[key] = "AAA"
            elif col["format"] in ("currency", "currency_large", "percent", "number"):
                row[key] = float("nan")
            else:
                row[key] = None
        return pd.DataFrame([row])

    def test_schema_has_no_etf_columns(self):
        keys = {col["key"] for col in COLUMN_SCHEMA}
        assert not keys & set(_ETF_COLUMNS)

    def test_dashboard_without_etf_columns_validates(self):
        df = self._full_dashboard()
        assert not set(_ETF_COLUMNS) & set(df.columns)
        DashboardSchema.validate(df)

    def test_prefill_helper_is_gone(self):
        assert not hasattr(ps_mod, "_prefill_etf_transmission_columns")
        assert not hasattr(ps_mod, "_ETF_TRANSMISSION_COLUMNS")


# ---------------------------------------------------------------------------
# cap_escalation_per_name_trigger: the gross pass keeps a per-name binding.
# ---------------------------------------------------------------------------
class TestGrossPassKeepsPerNameBinding:
    def _run(self, quiet_telemetry, monkeypatch, bindings, kellys):
        monkeypatch.setattr(settings, "MAX_PORTFOLIO_GROSS", 1.0)
        df = pd.DataFrame({
            "Symbol": [f"S{i}" for i in range(len(kellys))],
            "Kelly Target": kellys,
            "Sizing_Was_Capped": ["No"] * len(kellys),
            "Sizing_Binding_Constraint": bindings,
        })
        ps_mod._apply_portfolio_gross_cap(df)
        return df

    def test_per_name_and_escalation_bindings_survive_and_others_become_gross(
        self, quiet_telemetry, monkeypatch,
    ):
        nan = float("nan")
        bindings = [
            "max_position_weight", "escalation", "kelly_cap", "vol_target_leverage",
            "", nan, "cold_start_kelly_cap", None, "max_position_weight",
        ]
        kellys = [0.5, 0.5, 0.5, 0.5, 0.5, 0.5, 0.5, 0.5, 0.0]  # gross 4.0 > 1.0
        df = self._run(quiet_telemetry, monkeypatch, bindings, kellys)

        got = list(df["Sizing_Binding_Constraint"])
        assert got[:4] == ["max_position_weight", "escalation", "kelly_cap", "vol_target_leverage"]
        assert got[4:8] == ["portfolio_gross"] * 4
        # A 0-weight row is untouched: neither flag nor binding changes.
        assert got[8] == "max_position_weight"
        assert list(df["Sizing_Was_Capped"]) == ["Yes"] * 8 + ["No"]


    def test_suffixed_escalation_bindings_are_never_relabelled_gross(
        self, quiet_telemetry, monkeypatch,
    ):
        bindings = [
            "escalation:max_position_weight", "escalation:kelly_cap",
            "escalation:vol_target_leverage", "escalation",
        ]
        df = self._run(quiet_telemetry, monkeypatch, bindings, [0.5] * 4)
        assert list(df["Sizing_Binding_Constraint"]) == bindings
        assert list(df["Sizing_Was_Capped"]) == ["Yes"] * 4


class TestGrossOnlyCappingNeverEscalates:
    """End to end through a real in-memory CapAuditStore: size_position, then
    the cycle-wide gross pass, then the audit row, then the next streak read."""

    def _cycle(self, store, quiet_telemetry, *, pre_weight, raw_weight, max_w):
        from sizing.position_sizer import size_position

        history = store.get_consecutive_capped_cycles("ESC")
        out = size_position(
            pre_weight, regime_multiplier=1.0, meta_label_composite=1.0,
            max_position_weight=max_w, raw_weight=raw_weight,
            recent_cap_events=history,
            escalation_threshold=5, escalation_factor=0.5,
        )
        df = pd.DataFrame({
            "Symbol": ["ESC"],
            "Kelly Target": [out.final_weight],
            "Sizing_Was_Capped": ["Yes" if out.was_capped else "No"],
            "Sizing_Binding_Constraint": [out.binding_constraint],
        })
        ps_mod._apply_portfolio_gross_cap(df)  # MAX_PORTFOLIO_GROSS patched below the weight
        row = df.iloc[0]
        store.record_cap_events([{
            "symbol": "ESC", "raw_weight": raw_weight,
            "final_weight": float(row["Kelly Target"]),
            "binding_constraint": row["Sizing_Binding_Constraint"] or None,
            "was_capped": str(row["Sizing_Was_Capped"]).lower() == "yes",
        }])
        return out

    def test_six_gross_only_cycles_do_not_escalate_the_seventh(self, quiet_telemetry, monkeypatch):
        from sizing.cap_audit_store import CapAuditStore

        monkeypatch.setattr(settings, "MAX_PORTFOLIO_GROSS", 0.01)  # always binds
        store = CapAuditStore(db_url="sqlite:///:memory:")
        for _ in range(6):
            out = self._cycle(store, quiet_telemetry, pre_weight=0.10, raw_weight=0.10, max_w=0.20)
            assert out.escalation_applied is False
        out = self._cycle(store, quiet_telemetry, pre_weight=0.10, raw_weight=0.10, max_w=0.20)
        assert out.escalation_applied is False
        assert out.final_weight == pytest.approx(0.10, rel=1e-9)

    def test_five_per_name_cap_cycles_still_escalate_even_with_gross_binding(
        self, quiet_telemetry, monkeypatch,
    ):
        from sizing.cap_audit_store import CapAuditStore

        monkeypatch.setattr(settings, "MAX_PORTFOLIO_GROSS", 0.01)
        store = CapAuditStore(db_url="sqlite:///:memory:")
        for _ in range(5):
            out = self._cycle(store, quiet_telemetry, pre_weight=0.20, raw_weight=0.90, max_w=0.20)
            assert out.was_capped is True
            assert out.escalation_applied is False
        out = self._cycle(store, quiet_telemetry, pre_weight=0.20, raw_weight=0.90, max_w=0.20)
        assert out.escalation_applied is True


class TestEscalationLatchEndToEnd:
    """Operator 2026-12-03: a name stays halved while its own per-name ceiling
    would still bind before the halving, and is released on the first cycle it
    would not. size_position -> gross pass -> real in-memory CapAuditStore."""

    def _cycle(self, store, *, pre_weight, raw_weight, max_w=0.20):
        return TestGrossOnlyCappingNeverEscalates()._cycle(
            store, None, pre_weight=pre_weight, raw_weight=raw_weight, max_w=max_w,
        )

    def test_latch_holds_while_the_per_name_cap_keeps_binding(self, quiet_telemetry, monkeypatch):
        from sizing.cap_audit_store import CapAuditStore

        monkeypatch.setattr(settings, "MAX_PORTFOLIO_GROSS", 1000.0)  # gross never binds
        store = CapAuditStore(db_url="sqlite:///:memory:")
        outs = [self._cycle(store, pre_weight=0.20, raw_weight=0.90) for _ in range(10)]
        for out in outs[:5]:
            assert out.escalation_applied is False
            assert out.was_capped is True
            assert out.final_weight == pytest.approx(0.20, rel=1e-9)
        for out in outs[5:]:  # cycles 6..10: no sawtooth
            assert out.escalation_applied is True
            assert out.binding_constraint == "escalation:max_position_weight"
            assert out.final_weight == pytest.approx(0.10, rel=1e-9)

    def test_latch_releases_after_the_ceiling_stops_binding(self, quiet_telemetry, monkeypatch):
        from sizing.cap_audit_store import CapAuditStore

        monkeypatch.setattr(settings, "MAX_PORTFOLIO_GROSS", 1000.0)
        store = CapAuditStore(db_url="sqlite:///:memory:")
        outs = []
        for cycle in range(1, 11):
            if cycle < 8:
                outs.append(self._cycle(store, pre_weight=0.20, raw_weight=0.90))
            else:  # from cycle 8 the pre-escalation weight no longer hits its ceiling
                outs.append(self._cycle(store, pre_weight=0.10, raw_weight=0.10))
        assert [o.escalation_applied for o in outs] == [False] * 5 + [True] * 3 + [False] * 2
        assert outs[5].binding_constraint == "escalation:max_position_weight"
        assert outs[6].binding_constraint == "escalation:max_position_weight"
        assert outs[7].binding_constraint == "escalation"  # cycle 8: plain, not capped
        assert outs[7].was_capped is False
        assert outs[7].final_weight == pytest.approx(0.05, rel=1e-9)
        assert outs[8].final_weight == pytest.approx(0.10, rel=1e-9)  # cycle 9: released
        assert outs[9].final_weight == pytest.approx(0.10, rel=1e-9)

    def test_latch_survives_a_binding_gross_pass(self, quiet_telemetry, monkeypatch):
        """The gross pass marks the row capped and must keep the suffixed label."""
        from sizing.cap_audit_store import CapAuditStore

        monkeypatch.setattr(settings, "MAX_PORTFOLIO_GROSS", 0.01)  # always binds
        store = CapAuditStore(db_url="sqlite:///:memory:")
        outs = [self._cycle(store, pre_weight=0.20, raw_weight=0.90) for _ in range(9)]
        assert [o.escalation_applied for o in outs] == [False] * 5 + [True] * 4
        assert store.get_consecutive_capped_cycles("ESC").consecutive_capped_cycles == 9
